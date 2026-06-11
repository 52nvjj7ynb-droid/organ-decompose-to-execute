#!/usr/bin/env python3
"""
Decompose-to-Execute (D2E) Organ — extracted decision logic from discovery-engine.

The pure sizing decider for the D2E intake trigger. The full D2E engine
(``app/services/decompose_to_execute.py``) plans a directive into a DAG of
sub-tasks, lands it behind a human gate, and materialises the plan into work
items + a synthesis node. Almost all of that is SPINE: it calls the Planner
model, reads/writes ``LocalCronWorkItem`` rows, and reaches into the
work-dependency primitive. The one thing that is a pure DECISION — "is this
directive big enough that we should decompose it, or run it whole?" — is this
organ.

``maybe_intercept_intake`` runs exactly two pure checks before any model call
or DB write:

  1. a **loop-guard** — a directive that is itself a D2E-generated sub-task is
     NEVER re-decomposed (``_is_d2e_subtask``); and
  2. the **sizing heuristic** (``should_decompose``) — three independent
     signals, ANY one TRUE → decompose, erring deliberately toward decompose.

This organ folds both into one ``decide(state, context)``. The signals that the
source reads from env vars (size thresholds) become CONTEXT knobs; the one
signal the source reads from the DB (the persona's historical p50 wall-clock)
becomes an injected STATE fact — the spine measures it and hands the organ the
number, keeping the organ pure.

"Reasoner proposes, engine disposes." Here the proposer is RULES-BASED: it
measures the directive's length, scans for coordination keywords, and reads the
injected p50 — and REPORTS what it measures, never guessing. The verdict is a
deterministic ``==``/``>`` over measured atoms.

Contract:
  INPUT state: {
    "directive": str,                  # the work directive text (required)
    "is_d2e_subtask": bool|null,       # loop-guard: this directive is itself a
                                       #   D2E-generated sub-task → never
                                       #   decompose. Default False.
    "historical_p50_seconds": num|null,# persona's recent p50 wall-clock
                                       #   (seconds); the spine's DB read, lifted
                                       #   to a state fact. Absent → signal 3 off.
    "historical_sample_size": int|null # completed-item sample behind the p50;
                                       #   the p50 signal is only trusted once
                                       #   this reaches p50_min_sample.
  }

  CONTEXT (all optional; tuning knobs, NOT ports — defaults shown):
    {
      "char_threshold": 800,        # directive length above which → decompose
      "p50_seconds_threshold": 600, # historical p50 (s) above which → decompose
      "p50_min_sample": 5           # min sample before the p50 signal is trusted
    }

  OUTPUT: {
    "output": {
      "decompose": bool,   # the verdict
      "reason": str,       # human-readable why
      "signals": {         # the measured atoms behind the verdict
        "char_count": int, "char_threshold": int,
        "has_keyword": bool,
        "p50_seconds": num|null, "p50_sample": int, "p50_threshold": int,
        "is_d2e_subtask": bool
      }
    },
    "rationale": "...",
    "self_metric": {"confidence": float, "signals": {...}}
  }

The organ is pure:
  - Takes the directive + injected measurements via JSON (no env, no DB, no model)
  - No side effects; returns only computed advice
  - Never raises on bad input (fail-open: any error → decompose=False with
    reason ``error_fail_open``, so a broken heuristic can never block intake)
"""

from __future__ import annotations

import json
import os
import sys
from typing import Optional


# --- Tuning defaults (CONTEXT knobs, not ports) --------------------------------
# Mirror the source's env-var defaults (D2E_SIZE_CHAR_THRESHOLD etc.). In the
# organ these arrive via ``context`` so a caller can tune them without an env.
CHAR_THRESHOLD_DEFAULT = 800
P50_SECONDS_THRESHOLD_DEFAULT = 600
P50_MIN_SAMPLE_DEFAULT = 5

# Keywords whose presence in a directive nudges toward decomposition — copied
# verbatim from app/services/decompose_to_execute.py::DECOMPOSITION_KEYWORDS so
# the organ's keyword signal stays byte-identical to the live engine's.
DECOMPOSITION_KEYWORDS = (
    "and then", "step 1", "step one", "phase 1", "phase one",
    "multiple", "each of", "for each", "across", "end-to-end",
    "first,", "second,", "third,", "finally,", "as well as",
    "in addition", "also implement", "also add", "then ",
    "subtasks", "sub-tasks", "break down", "decompose",
)


def _has_decomposition_keyword(directive: str) -> bool:
    """True iff a coordination keyword is present — pure substring scan."""
    low = (directive or "").lower()
    return any(kw in low for kw in DECOMPOSITION_KEYWORDS)


def _int_knob(context: dict, name: str, default: int) -> int:
    """Read an int tuning knob from context, falling back to the default.

    Defensive: a missing key, a non-numeric value, or a negative number all
    yield the default (a tuning knob can never make the organ raise)."""
    raw = context.get(name, default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 0 else default


def decide(state: dict, context: dict | None = None) -> dict:
    """Decide decompose-vs-run-whole for one incoming directive.

    Args:
        state: {"directive", "is_d2e_subtask"?, "historical_p50_seconds"?,
                "historical_sample_size"?}
        context: {"char_threshold"?, "p50_seconds_threshold"?,
                  "p50_min_sample"?} — tuning knobs, all optional.

    Returns:
        {"output": {"decompose": bool, "reason": str, "signals": {...}},
         "rationale": "...",
         "self_metric": {"confidence": float, "signals": {...}}}

    Decision (mirrors maybe_intercept_intake + should_decompose):
      0. loop-guard — ``is_d2e_subtask`` True → decompose=False;
      1. char-count > char_threshold → decompose;
      2. a decomposition keyword present → decompose;
      3. injected p50 > p50_seconds_threshold once sample ≥ p50_min_sample
         → decompose;
      else → run whole. ANY one positive signal is enough (a false-decompose
      wastes ~$0.10 of planning; a false-monolith burns ~40 min and dies at the
      worker's 30-min cap). Fail-open on any error.
    """
    context = context or {}
    try:
        if not isinstance(state, dict):
            state = {}

        directive = state.get("directive")
        directive = directive if isinstance(directive, str) else ""
        is_subtask = bool(state.get("is_d2e_subtask"))

        p50_raw = state.get("historical_p50_seconds")
        try:
            p50_seconds: Optional[float] = (
                float(p50_raw) if p50_raw is not None else None
            )
        except (TypeError, ValueError):
            p50_seconds = None

        try:
            p50_sample = int(state.get("historical_sample_size") or 0)
        except (TypeError, ValueError):
            p50_sample = 0
        if p50_sample < 0:
            p50_sample = 0

        char_threshold = _int_knob(context, "char_threshold", CHAR_THRESHOLD_DEFAULT)
        p50_threshold = _int_knob(
            context, "p50_seconds_threshold", P50_SECONDS_THRESHOLD_DEFAULT
        )
        min_sample = _int_knob(context, "p50_min_sample", P50_MIN_SAMPLE_DEFAULT)

        char_count = len(directive)
        has_keyword = _has_decomposition_keyword(directive)

        signals = {
            "char_count": char_count,
            "char_threshold": char_threshold,
            "has_keyword": has_keyword,
            "p50_seconds": p50_seconds,
            "p50_sample": p50_sample,
            "p50_threshold": p50_threshold,
            "is_d2e_subtask": is_subtask,
        }

        # --- the verdict ---------------------------------------------------
        if not directive.strip():
            decompose, reason = False, "empty directive"
        elif is_subtask:
            # Loop-guard wins over every sizing signal — a D2E-generated
            # sub-task must never be re-decomposed (matches maybe_intercept_intake).
            decompose, reason = False, "loop_guard_d2e_subtask"
        elif char_count > char_threshold:
            decompose, reason = True, f"directive length {char_count} > {char_threshold}"
        elif has_keyword:
            decompose, reason = True, "decomposition keyword present"
        elif (
            p50_seconds is not None
            and p50_sample >= min_sample
            and p50_seconds > p50_threshold
        ):
            decompose, reason = (
                True,
                f"historical p50 {p50_seconds:.0f}s > {p50_threshold}s "
                f"(n={p50_sample})",
            )
        else:
            decompose, reason = False, "below all decomposition thresholds"

        # --- self_metric: data completeness --------------------------------
        # char + keyword are always measurable when a directive is present;
        # the p50 signal is the one that is often absent. Confidence reflects
        # how many of the three sizing signals had usable data.
        if not directive.strip():
            confidence = 0.0
        else:
            measurable = 2 + (1 if p50_seconds is not None else 0)
            confidence = round(measurable / 3.0, 3)

        rationale = (
            f"{'DECOMPOSE' if decompose else 'RUN WHOLE'}: {reason}. "
            f"Measured directive length {char_count} (threshold {char_threshold}), "
            f"keyword={'yes' if has_keyword else 'no'}, "
            f"p50={'%.0fs' % p50_seconds if p50_seconds is not None else 'n/a'} "
            f"(sample {p50_sample}, threshold {p50_threshold}s), "
            f"sub-task={'yes' if is_subtask else 'no'}. "
            "Rules-based proposer measured only what was supplied; absent signals "
            "are reported, never guessed. Erring toward decompose by design."
        )

        return {
            "output": {
                "decompose": decompose,
                "reason": reason,
                "signals": signals,
            },
            "rationale": rationale,
            "self_metric": {
                "confidence": confidence,
                "signals": {
                    "decompose": decompose,
                    "positive_signal": reason if decompose else None,
                    "has_p50": p50_seconds is not None,
                },
            },
        }

    except Exception as e:  # fail-open: never raise on bad input
        return {
            "output": {
                "decompose": False,
                "reason": "error_fail_open",
                "signals": {},
            },
            "rationale": f"Decision logic error (fail-open): {e}",
            "self_metric": {"confidence": 0.0, "signals": {}},
        }


def main() -> int:
    path = os.environ.get("ORGAN_INPUT")
    raw = open(path).read() if path else sys.stdin.read()
    try:
        payload = json.loads(raw)
        state = payload["state"]
    except Exception as e:
        print(json.dumps({"error": f"invalid input: {e}"}), file=sys.stderr)
        return 1
    print(json.dumps(decide(state, payload.get("context")), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
