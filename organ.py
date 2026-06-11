"""Railway Deploy-Approval Decision Organ — pure organ per orchestrator CONTRACT.

This organ decides what to do about a Railway deployment snapshot: which
deployments are sitting in ``NEEDS_APPROVAL`` and should be surfaced to the
operator as approval alerts, how many other commits are queued behind each
gated deploy (all of which auto-deploy the moment the gate is approved), and
exactly what each operator-facing alert should say. Pure: no side effects,
deterministic, stdlib-only.

It is the extracted decision core of discovery-engine's
``app/services/railway_deploys.py``. That module mixes the decision with heavy
I/O — calling the Railway Backboard GraphQL API to list deployments, reading
``PendingWidgetAction`` rows to dedup, writing new ``PendingWidgetAction``
rows. None of that belongs in a composable decision. The organ consumes the
*already-fetched* deployment snapshot (the result of the GraphQL read) plus the
set of deployment ids already surfaced (the result of the dedup read), and
returns the decision; the caller performs the writes the decision authorises.

Railway's gate fires once per "first-in-queue" deployment, NOT once per commit.
When a deployment is in ``NEEDS_APPROVAL``, commits that arrive while it waits
enter ``QUEUED`` state. Approving the gated deploy releases ALL queued deploys
behind it with no further gate — which is why a single operator approval can
trigger many sequential prod deploys (incident 2026-06-03: #1234/#1235 gated;
30 sweep-merges queued behind them auto-deployed on approval). The organ counts
``queued_behind`` per service so the operator knows the blast radius before
approving.

Signature: decide(state: dict, context: dict) -> dict
Returns: {output, rationale, self_metric} with self_metric.confidence required.

A thin CLI adapter (``python organ.py < input.json``) reads ``{state, context}``
from stdin (or ``$ORGAN_INPUT``) and writes ``{output, rationale, self_metric}``
to stdout, so the orchestrator can shell out to this organ like any other.
"""
import json
import os
import sys
from typing import Any, Dict, List, Optional

_NEEDS_APPROVAL = "NEEDS_APPROVAL"
_QUEUED = "QUEUED"
_TITLE_MSG_LEN = 55       # commit-message truncation in the alert title
_CONTEXT_MSG_LEN = 200    # commit-message truncation stored in the alert context


def decide(state: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Decide which NEEDS_APPROVAL Railway deploys to surface to the operator.

    Args:
        state: A deployment snapshot, e.g. the parsed edges of the Railway
            Backboard ``deployments`` GraphQL query that
            discovery-engine ``railway_deploys.list_needs_approval_deployments``
            consumes::

                {
                  "deployments": [
                    {
                      "id": "<deployment id>",
                      "status": "NEEDS_APPROVAL" | "QUEUED" | "SUCCESS" | ...,
                      "createdAt": "<ISO timestamp>",
                      "meta": {
                        "commitMessage": "<msg>",
                        "commitAuthor":  "<author>",
                        "branch":        "<ref>",
                      },
                      "service": {"id": "<service id>", "name": "<service name>"},
                    },
                    ...
                  ]
                }

            Empty dict ``{}`` (or a missing / empty ``deployments``) is valid
            and fail-safe → nothing to surface.
        context: Prior state the caller has already read::

                {
                  "surfaced_correlation_ids": ["<deployment id>", ...],
                }

            ``surfaced_correlation_ids`` are deployment ids that already have a
            pending ``deploy_approval`` action (idempotency dedup). Optional.

    Returns:
        {
            "output": {
                "actions": [               # NEW alerts the caller should create
                    {
                        "correlation_id": str,   # = deployment id
                        "title":          str,
                        "context": {             # PendingWidgetAction context_json
                            "deployment_id":     str,
                            "service_id":        str | None,
                            "service_name":      str,
                            "commit_message":    str,   # truncated to 200
                            "commit_author":     str,
                            "branch":            str,
                            "railway_created_at":str | None,
                            "queued_behind":     int,
                        },
                    },
                    ...
                ],
                "needs_approval": [        # ALL NEEDS_APPROVAL deploys (parsed)
                    {
                        "id", "status", "created_at", "service_id",
                        "service_name", "commit_message", "commit_author",
                        "branch", "queued_behind",
                    },
                    ...
                ],
                "needs_approval_count": int,   # len(needs_approval)
                "new_action_count":     int,   # len(actions) after dedup
                "has_new":              bool,   # new_action_count > 0
            },
            "rationale": str,
            "self_metric": {"confidence": 0.0-1.0},
        }
    """
    deployments = _node_list(state.get("deployments"))
    surfaced = set(_str_list(context.get("surfaced_correlation_ids")))

    # Count QUEUED deploys per service so each gated deploy can report its
    # blast radius (commits that auto-deploy on approval).
    queued_by_service: Dict[str, int] = {}
    for node in deployments:
        if node.get("status") == _QUEUED:
            svc_id = _service_id(node)
            queued_by_service[svc_id] = queued_by_service.get(svc_id, 0) + 1

    needs_approval: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []
    skipped_no_id = 0

    for node in deployments:
        if node.get("status") != _NEEDS_APPROVAL:
            continue
        dep_id = _clean(node.get("id"))
        if not dep_id:
            # A NEEDS_APPROVAL deploy with no id cannot be deduped or approved;
            # refuse to surface an unidentifiable alert.
            skipped_no_id += 1
            continue

        parsed = _parse_deployment(node, dep_id, queued_by_service)
        needs_approval.append(parsed)

        if dep_id in surfaced:
            # Already surfaced as a pending action — dedup, no new alert.
            continue
        actions.append({
            "correlation_id": dep_id,
            "title": _compose_title(parsed["commit_message"], parsed["service_name"]),
            "context": {
                "deployment_id": dep_id,
                "service_id": parsed["service_id"],
                "service_name": parsed["service_name"],
                "commit_message": parsed["commit_message"][:_CONTEXT_MSG_LEN],
                "commit_author": parsed["commit_author"],
                "branch": parsed["branch"],
                "railway_created_at": parsed["created_at"],
                "queued_behind": parsed["queued_behind"],
            },
        })

    output = {
        "actions": actions,
        "needs_approval": needs_approval,
        "needs_approval_count": len(needs_approval),
        "new_action_count": len(actions),
        "has_new": bool(actions),
    }

    rationale = _build_rationale(
        len(deployments), len(needs_approval), len(actions), skipped_no_id
    )
    confidence = _compute_confidence(deployments, skipped_no_id)

    return {
        "output": output,
        "rationale": rationale,
        "self_metric": {"confidence": confidence},
    }


# ---------------------------------------------------------------------------
# Helpers (all pure)
# ---------------------------------------------------------------------------

def _parse_deployment(node: Dict[str, Any], dep_id: str,
                      queued_by_service: Dict[str, int]) -> Dict[str, Any]:
    """Project a raw NEEDS_APPROVAL node into the flat parsed shape.

    Mirrors ``railway_deploys.list_needs_approval_deployments``.
    """
    meta = node.get("meta") if isinstance(node.get("meta"), dict) else {}
    svc = node.get("service") if isinstance(node.get("service"), dict) else {}
    svc_id = _service_id(node)
    service_name = _clean(svc.get("name")) or (svc_id[:8] if svc_id else "unknown service")
    return {
        "id": dep_id,
        "status": _NEEDS_APPROVAL,
        "created_at": node.get("createdAt"),
        "service_id": svc.get("id") or svc_id or None,
        "service_name": service_name,
        "commit_message": _strip(meta.get("commitMessage")),
        "commit_author": _strip(meta.get("commitAuthor")),
        "branch": _strip(meta.get("branch")),
        "queued_behind": queued_by_service.get(svc_id, 0),
    }


def _compose_title(commit_message: str, service_name: str) -> str:
    """Operator-facing alert title. Mirrors railway_deploys."""
    if commit_message:
        return "Deploy approval: %s (%s)" % (commit_message[:_TITLE_MSG_LEN], service_name)
    return "Deploy approval needed — %s" % service_name


def _service_id(node: Dict[str, Any]) -> str:
    """Stable per-service grouping key. Empty string when unidentifiable."""
    svc = node.get("service")
    if isinstance(svc, dict):
        sid = _clean(svc.get("id"))
        if sid:
            return sid
    return ""


def _build_rationale(total: int, needs_approval: int, new_actions: int,
                     skipped_no_id: int) -> str:
    if total == 0:
        return ("No deployments in the snapshot; nothing to surface.")
    if needs_approval == 0:
        return ("%d deployment(s) inspected; none are awaiting approval — "
                "nothing to surface." % total)
    bits = ["%d of %d deployment(s) are NEEDS_APPROVAL" % (needs_approval, total)]
    if new_actions:
        bits.append("%d new approval alert(s) to create" % new_actions)
    else:
        bits.append("all already surfaced (deduped) — no new alerts")
    if skipped_no_id:
        bits.append("%d skipped for missing id" % skipped_no_id)
    return "; ".join(bits) + "."


def _compute_confidence(deployments: List[Dict[str, Any]], skipped_no_id: int) -> float:
    """Confidence reflects how cleanly the snapshot parsed.

    A clean snapshot of well-formed nodes is high-confidence. NEEDS_APPROVAL
    nodes missing an id (which we had to skip) erode it, because the snapshot
    we were handed is malformed.
    """
    if not deployments:
        # Empty snapshot is an unambiguous "nothing to do".
        return 0.6
    base = 0.9
    if skipped_no_id:
        base -= min(0.4, 0.1 * skipped_no_id)
    return round(max(0.1, min(1.0, base)), 2)


def _node_list(val: Any) -> List[Dict[str, Any]]:
    """Return the list of dict deployment nodes, dropping non-dict entries."""
    if not isinstance(val, (list, tuple)):
        return []
    return [v for v in val if isinstance(v, dict)]


def _str_list(val: Any) -> List[str]:
    if not isinstance(val, (list, tuple)):
        return []
    out: List[str] = []
    for v in val:
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
    return out


def _clean(val: Any) -> Optional[str]:
    """Return a stripped non-empty string, else None."""
    if isinstance(val, str):
        s = val.strip()
        if s:
            return s
    return None


def _strip(val: Any) -> str:
    """Return a stripped string ('' for anything non-string-ish)."""
    if isinstance(val, str):
        return val.strip()
    return ""


# ---------------------------------------------------------------------------
# CLI adapter — stdin JSON in, stdout JSON out. Not part of the pure contract;
# a convenience so the orchestrator can shell out: `python organ.py < in.json`.
# ---------------------------------------------------------------------------

def _read_input() -> Dict[str, Any]:
    """Read ``{state, context}`` JSON from stdin, falling back to $ORGAN_INPUT."""
    text = sys.stdin.read()
    if not text.strip():
        text = os.getenv("ORGAN_INPUT", "{}")
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


def main() -> int:
    try:
        data = _read_input()
        result = decide(data.get("state") or {}, data.get("context") or {})
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    except Exception as exc:  # fail-safe — the CLI must never crash silently.
        json.dump({
            "output": {
                "actions": [],
                "needs_approval": [],
                "needs_approval_count": 0,
                "new_action_count": 0,
                "has_new": False,
            },
            "rationale": "CLI fatal error: %s" % exc,
            "self_metric": {"confidence": 0.0, "error": str(exc)},
        }, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
