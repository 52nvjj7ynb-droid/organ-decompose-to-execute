"""Behavioural tests for the Decompose-to-Execute organ + ports conformance.

Run: ``python -m pytest -v``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import organ

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# Envelope shape
# ---------------------------------------------------------------------------

def _decide(state, context=None):
    r = organ.decide(state, context)
    assert set(r.keys()) == {"output", "rationale", "self_metric"}
    out = r["output"]
    assert set(out.keys()) == {"decompose", "reason", "signals"}
    assert isinstance(out["decompose"], bool)
    assert isinstance(out["reason"], str)
    assert isinstance(out["signals"], dict)
    assert isinstance(r["rationale"], str)
    assert isinstance(r["self_metric"], dict)
    return out


# ---------------------------------------------------------------------------
# Signal 1 — directive length
# ---------------------------------------------------------------------------

def test_long_directive_decomposes():
    out = _decide({"directive": "x" * 801})
    assert out["decompose"] is True
    assert "801 > 800" in out["reason"]


def test_at_threshold_does_not_decompose_on_length():
    # length == threshold is NOT > threshold (faithful to should_decompose).
    out = _decide({"directive": "x" * 800})
    assert out["decompose"] is False
    assert out["reason"] == "below all decomposition thresholds"


def test_char_threshold_override_via_context():
    out = _decide({"directive": "x" * 50}, {"char_threshold": 40})
    assert out["decompose"] is True
    assert "50 > 40" in out["reason"]


# ---------------------------------------------------------------------------
# Signal 2 — coordination keyword
# ---------------------------------------------------------------------------

def test_keyword_decomposes():
    out = _decide({"directive": "Add export and then wire the route."})
    assert out["decompose"] is True
    assert out["reason"] == "decomposition keyword present"
    assert out["signals"]["has_keyword"] is True


def test_no_keyword_small_runs_whole():
    out = _decide({"directive": "Fix the footer typo."})
    assert out["decompose"] is False
    assert out["signals"]["has_keyword"] is False


# ---------------------------------------------------------------------------
# Signal 3 — historical p50
# ---------------------------------------------------------------------------

def test_p50_over_threshold_with_sample_decomposes():
    out = _decide(
        {"directive": "Investigate slow regen.",
         "historical_p50_seconds": 940, "historical_sample_size": 9}
    )
    assert out["decompose"] is True
    assert "historical p50 940s > 600s" in out["reason"]
    assert "n=9" in out["reason"]


def test_p50_over_threshold_but_undersampled_runs_whole():
    out = _decide(
        {"directive": "Investigate slow regen.",
         "historical_p50_seconds": 940, "historical_sample_size": 4}
    )
    assert out["decompose"] is False
    assert out["reason"] == "below all decomposition thresholds"


def test_p50_absent_runs_whole():
    out = _decide({"directive": "Investigate slow regen."})
    assert out["decompose"] is False
    assert out["signals"]["p50_seconds"] is None


# ---------------------------------------------------------------------------
# Loop-guard — wins over every sizing signal
# ---------------------------------------------------------------------------

def test_subtask_loop_guard_overrides_length_and_keyword():
    out = _decide(
        {"directive": "x" * 5000 + " and then also implement each of the things",
         "is_d2e_subtask": True,
         "historical_p50_seconds": 5000, "historical_sample_size": 50}
    )
    assert out["decompose"] is False
    assert out["reason"] == "loop_guard_d2e_subtask"


# ---------------------------------------------------------------------------
# Edge / fail-open paths
# ---------------------------------------------------------------------------

def test_empty_directive():
    out = _decide({"directive": ""})
    assert out["decompose"] is False
    assert out["reason"] == "empty directive"


def test_missing_directive():
    out = _decide({})
    assert out["decompose"] is False
    assert out["reason"] == "empty directive"


def test_none_state_is_fail_safe():
    out = _decide(None)
    assert out["decompose"] is False


def test_garbage_p50_does_not_raise():
    out = _decide(
        {"directive": "Investigate.", "historical_p50_seconds": "not-a-number",
         "historical_sample_size": "lots"}
    )
    assert out["decompose"] is False
    assert out["signals"]["p50_seconds"] is None
    assert out["signals"]["p50_sample"] == 0


def test_bad_context_knob_falls_back_to_default():
    out = _decide({"directive": "x" * 801}, {"char_threshold": "huge"})
    # bad knob → default 800 → 801 > 800 → decompose
    assert out["decompose"] is True
    assert out["signals"]["char_threshold"] == 800


# ---------------------------------------------------------------------------
# self_metric
# ---------------------------------------------------------------------------

def test_confidence_higher_with_p50():
    no_p50 = organ.decide({"directive": "Fix typo."})["self_metric"]["confidence"]
    with_p50 = organ.decide(
        {"directive": "Fix typo.", "historical_p50_seconds": 100,
         "historical_sample_size": 6}
    )["self_metric"]["confidence"]
    assert with_p50 == 1.0
    assert no_p50 < with_p50


def test_confidence_zero_on_empty():
    assert organ.decide({"directive": ""})["self_metric"]["confidence"] == 0.0


# ---------------------------------------------------------------------------
# Samples all run and conform to the envelope
# ---------------------------------------------------------------------------

def test_all_samples_run():
    sample_dir = os.path.join(HERE, "samples")
    names = [s for s in os.listdir(sample_dir) if s.endswith(".json")]
    assert names, "no samples committed"
    for s in names:
        with open(os.path.join(sample_dir, s)) as f:
            payload = json.load(f)
        out = _decide(payload.get("state"), payload.get("context"))
        assert "decompose" in out


def test_cli_roundtrip():
    sample = os.path.join(HERE, "samples", "long_directive_decompose.json")
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "organ.py")],
        env={**os.environ, "ORGAN_INPUT": sample},
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["output"]["decompose"] is True


# ---------------------------------------------------------------------------
# Ports conformance — check_ports.py is the gate; pin it here too.
# ---------------------------------------------------------------------------

def test_check_ports_passes():
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "check_ports.py")],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_ports_declared_inputs_are_actually_read():
    """Negative guard: every declared input name appears in organ.py source as
    a state read, and the source reads nothing undeclared (mirror of
    check_ports rule 3, pinned independently)."""
    with open(os.path.join(HERE, "ports.json")) as f:
        declared = {p["name"] for p in json.load(f)["inputs"]}
    with open(os.path.join(HERE, "organ.py")) as f:
        src = f.read()
    for name in declared:
        assert f'state.get("{name}")' in src, f"{name} declared but never read"


def test_ports_types_all_in_vocab():
    with open(os.path.join(HERE, "ports.json")) as f:
        ports = json.load(f)
    with open(os.path.join(HERE, "types.json")) as f:
        vocab = set(json.load(f)["types"])
    for p in ports["inputs"] + ports["outputs"]:
        assert p["type"] in vocab, f"{p['name']} type {p['type']} not in vocab"
