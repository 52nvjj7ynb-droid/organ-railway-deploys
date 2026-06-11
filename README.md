# organ-railway-deploys

A **pure decision organ** (per the orchestrator CONTRACT) that decides which
Railway deployments sitting in `NEEDS_APPROVAL` should be surfaced to the
operator as approval alerts, how many commits are queued behind each gated
deploy, and what each operator-facing alert should say.

It is the extracted decision core of discovery-engine's
`app/services/railway_deploys.py`. That module mixes the decision with heavy
I/O — calling the Railway Backboard GraphQL API to list deployments, reading
`PendingWidgetAction` rows to dedup, writing new `PendingWidgetAction` rows.
None of that belongs in a composable decision. The organ consumes the
*already-fetched* deployment snapshot plus the set of deployment ids already
surfaced, and returns the decision; **the caller performs the writes** the
decision authorises.

## Why this matters

Railway's deploy-approval gate fires once per *first-in-queue* deployment, NOT
once per commit. When a deployment is in `NEEDS_APPROVAL`, commits that arrive
while it waits enter `QUEUED` state. Approving the gated deploy releases **all**
queued deploys behind it with no further gate — which is why a single operator
approval can trigger many sequential prod deploys (incident 2026-06-03:
PRs #1234/#1235 gated; 30 sweep-merges queued behind them auto-deployed on
approval). This organ counts `queued_behind` per service so the operator knows
the blast radius **before** approving.

## Contract

```python
decide(state: dict, context: dict) -> dict
```

Returns `{output, rationale, self_metric}` with `self_metric.confidence` ∈ [0, 1].

### Input (`state`)

A deployment snapshot — the parsed edges of the Railway Backboard `deployments`
GraphQL query:

```json
{
  "deployments": [
    {
      "id": "<deployment id>",
      "status": "NEEDS_APPROVAL | QUEUED | SUCCESS | ...",
      "createdAt": "<ISO timestamp>",
      "meta": {"commitMessage": "...", "commitAuthor": "...", "branch": "main"},
      "service": {"id": "<service id>", "name": "<service name>"}
    }
  ]
}
```

`{}` (or a missing/empty `deployments`) is valid → nothing to surface.

### Context (`context`)

Prior state the caller has already read (NOT a connection port — caller-side
dedup state):

```json
{ "surfaced_correlation_ids": ["<deployment id already surfaced>", ...] }
```

### Output (`output`)

| key | type | meaning |
|-----|------|---------|
| `actions` | array | NEW approval alerts the caller should create (`{correlation_id, title, context}`) |
| `needs_approval` | array | ALL `NEEDS_APPROVAL` deploys, parsed (regardless of dedup) |
| `needs_approval_count` | integer | `len(needs_approval)` |
| `new_action_count` | integer | `len(actions)` after dedup |
| `has_new` | boolean | `new_action_count > 0` |

## Connection manifest — `ports.json`

`ports.json` is the machine-readable wiring contract: the typed `inputs` the
organ reads from `state` and the typed `outputs` it writes under `output`. Every
`type` is drawn from the type vocabulary in `types.json` (vendored from the
orchestrator `types.json` until that repo publishes a fetchable copy — see the
note in `types.json`). `check_ports.py` enforces that ports.json parses, every
type exists in the vocabulary, and `decide()` actually reads/writes the declared
names.

## CLI adapter

```bash
python organ.py < samples/new_approval.json
```

Reads `{state, context}` JSON from stdin (or `$ORGAN_INPUT`), writes
`{output, rationale, self_metric}` to stdout.

## Conformance

`python check_ports.py` and `pytest test_organ.py`. The full CI matrix runs in
`.github/workflows/conformance.yml`.

## Purity

`decide()` is deterministic and stdlib-only (`json`, `os`, `sys`, `typing`). No
network, no DB, no clock, no randomness.
