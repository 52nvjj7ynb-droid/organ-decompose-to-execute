# organ-decompose-to-execute

Pure **sizing decider** for the Decompose-to-Execute (D2E) intake trigger,
extracted from `discovery-engine`'s `app/services/decompose_to_execute.py`.

D2E takes a work directive too big for one `claude -p` run and PLANs it into a
DAG of sub-tasks behind a human gate. Almost all of that engine is **spine** —
it calls the Planner model, reads/writes `LocalCronWorkItem` rows, and reaches
into the work-dependency primitive. The one **pure decision** is: *given an
incoming directive, should we decompose it, or run it whole?* That is this
organ.

## decide(state, context)

```python
decide(
  state = {
    "directive": str,                   # required
    "is_d2e_subtask": bool|null,        # loop-guard — never re-decompose a sub-task
    "historical_p50_seconds": num|null, # the spine's DB read, injected as a fact
    "historical_sample_size": int|null
  },
  context = {                            # tuning knobs (NOT ports), all optional
    "char_threshold": 800,
    "p50_seconds_threshold": 600,
    "p50_min_sample": 5
  }
) -> {
  "output": {"decompose": bool, "reason": str, "signals": {...}},
  "rationale": str,
  "self_metric": {"confidence": float, "signals": {...}}
}
```

### Decision (mirrors `maybe_intercept_intake` + `should_decompose`)

0. **loop-guard** — `is_d2e_subtask` True → `decompose=False`
   (`loop_guard_d2e_subtask`); wins over every sizing signal.
1. **length** — directive char-count > `char_threshold` → decompose.
2. **keyword** — a coordination keyword present (`and then`, `for each`,
   `phase 1`, …) → decompose.
3. **history** — injected p50 wall-clock > `p50_seconds_threshold` once the
   sample reaches `p50_min_sample` → decompose.

ANY one positive signal is enough — the asymmetry is deliberate: a
false-decompose wastes ~$0.10 of planning, a false-monolith burns ~40 min and
dies at the worker's 30-min cap. Fail-open: any error → `decompose=False`,
reason `error_fail_open`, so a broken heuristic can never block intake.

The organ is pure — no env, no DB, no model call. The env thresholds the source
reads (`D2E_SIZE_*`) become **context** knobs; the DB read the source performs
(the persona's historical p50) becomes an injected **state** fact.

## Ports (connection standard)

`ports.json` declares the typed inputs/outputs; every type maps to the
orchestrator's canonical `types.json` vocabulary. The orchestrator ref
(`Data-Flow-Advisory/orchestrator@feat/drift-gate/types.json`) returned **404 at
build time (2026-06-11)**, so `types.json` here vendors the JSON-primitive
subset the ports use — reconcile against the canonical vocabulary when the ref
is reachable. `check_ports.py` (wired into CI) asserts:

1. `ports.json` parses with the `{inputs:[{name,type,required}],
   outputs:[{name,type}]}` shape;
2. every port type exists in the `types.json` vocabulary;
3. `decide()` reads exactly the declared input names from `state`;
4. `decide()` writes exactly the declared output names under `output`.

Thresholds live in `context`, not `state`, so they are deliberately **not**
ports — they are tuning knobs, not data flowing between organs.

## Run

```bash
ORGAN_INPUT=samples/long_directive_decompose.json python3 organ.py
python3 check_ports.py
python -m pytest -v
```
