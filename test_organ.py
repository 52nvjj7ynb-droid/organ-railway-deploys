"""Unit tests for the Railway deploy-approval decision organ.

Pure-function tests: deterministic, stdlib + pytest only.
"""
import json
from pathlib import Path

import pytest

from organ import decide, _compose_title, _service_id

ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Contract / fail-safe
# ---------------------------------------------------------------------------

def test_empty_state_is_failsafe():
    result = decide({}, {})
    out = result["output"]
    assert out["actions"] == []
    assert out["needs_approval"] == []
    assert out["needs_approval_count"] == 0
    assert out["new_action_count"] == 0
    assert out["has_new"] is False
    assert 0.0 <= result["self_metric"]["confidence"] <= 1.0


def test_return_envelope_shape():
    result = decide({"deployments": []}, {})
    assert set(result.keys()) == {"output", "rationale", "self_metric"}
    assert "confidence" in result["self_metric"]
    assert isinstance(result["rationale"], str)


def test_output_top_level_keys_stable():
    expected = {"actions", "needs_approval", "needs_approval_count",
                "new_action_count", "has_new"}
    for state in ({}, {"deployments": []}, _one_needs_approval()):
        assert set(decide(state, {}).get("output", {}).keys()) == expected


# ---------------------------------------------------------------------------
# Core decision
# ---------------------------------------------------------------------------

def _one_needs_approval(dep_id="dep-1", svc="web", svc_id="svc-1",
                        msg="feat: thing", status="NEEDS_APPROVAL"):
    return {
        "deployments": [
            {
                "id": dep_id,
                "status": status,
                "createdAt": "2026-06-11T09:00:00Z",
                "meta": {"commitMessage": msg, "commitAuthor": "alice", "branch": "main"},
                "service": {"id": svc_id, "name": svc},
            }
        ]
    }


def test_non_approval_statuses_ignored():
    for status in ("SUCCESS", "BUILDING", "QUEUED", "FAILED", "REMOVED"):
        out = decide(_one_needs_approval(status=status), {})["output"]
        assert out["needs_approval_count"] == 0
        assert out["actions"] == []


def test_single_needs_approval_surfaces_action():
    out = decide(_one_needs_approval(), {})["output"]
    assert out["needs_approval_count"] == 1
    assert out["new_action_count"] == 1
    assert out["has_new"] is True
    action = out["actions"][0]
    assert action["correlation_id"] == "dep-1"
    assert action["title"] == "Deploy approval: feat: thing (web)"
    ctx = action["context"]
    assert ctx["deployment_id"] == "dep-1"
    assert ctx["service_name"] == "web"
    assert ctx["branch"] == "main"
    assert ctx["queued_behind"] == 0


def test_dedup_already_surfaced():
    state = _one_needs_approval(dep_id="dep-x")
    out = decide(state, {"surfaced_correlation_ids": ["dep-x"]})["output"]
    # Still reported as needing approval...
    assert out["needs_approval_count"] == 1
    # ...but no NEW action is produced.
    assert out["new_action_count"] == 0
    assert out["actions"] == []
    assert out["has_new"] is False


def test_queued_behind_counted_per_service():
    state = {
        "deployments": [
            {"id": "gate", "status": "NEEDS_APPROVAL", "createdAt": "t0",
             "meta": {"commitMessage": "m", "commitAuthor": "a", "branch": "main"},
             "service": {"id": "svc-A", "name": "web"}},
            {"id": "q1", "status": "QUEUED", "service": {"id": "svc-A", "name": "web"}},
            {"id": "q2", "status": "QUEUED", "service": {"id": "svc-A", "name": "web"}},
            # A QUEUED on a different service must NOT count toward svc-A.
            {"id": "q3", "status": "QUEUED", "service": {"id": "svc-B", "name": "worker"}},
        ]
    }
    out = decide(state, {})["output"]
    assert out["needs_approval"][0]["queued_behind"] == 2
    assert out["actions"][0]["context"]["queued_behind"] == 2


def test_needs_approval_missing_id_is_skipped():
    state = {
        "deployments": [
            {"id": "", "status": "NEEDS_APPROVAL", "service": {"id": "s", "name": "web"}},
            {"status": "NEEDS_APPROVAL", "service": {"id": "s", "name": "web"}},
            {"id": "good", "status": "NEEDS_APPROVAL",
             "meta": {"commitMessage": "ok"}, "service": {"id": "s", "name": "web"}},
        ]
    }
    out = decide(state, {})["output"]
    # Only the well-formed one surfaces.
    assert out["needs_approval_count"] == 1
    assert out["actions"][0]["correlation_id"] == "good"


def test_title_without_commit_message():
    state = _one_needs_approval(msg="")
    out = decide(state, {})["output"]
    assert out["actions"][0]["title"] == "Deploy approval needed — web"


def test_title_truncated_to_55():
    long_msg = "x" * 100
    title = _compose_title(long_msg, "web")
    assert title == "Deploy approval: " + ("x" * 55) + " (web)"


def test_context_message_truncated_to_200():
    long_msg = "y" * 300
    state = _one_needs_approval(msg=long_msg)
    out = decide(state, {})["output"]
    assert len(out["actions"][0]["context"]["commit_message"]) == 200


def test_service_name_falls_back_to_id_prefix():
    state = {
        "deployments": [
            {"id": "d", "status": "NEEDS_APPROVAL",
             "service": {"id": "abcdef0123456789", "name": ""}}
        ]
    }
    out = decide(state, {})["output"]
    assert out["needs_approval"][0]["service_name"] == "abcdef01"


def test_multiple_approvals_partial_dedup():
    state = {
        "deployments": [
            {"id": "a", "status": "NEEDS_APPROVAL", "meta": {"commitMessage": "A"},
             "service": {"id": "s", "name": "web"}},
            {"id": "b", "status": "NEEDS_APPROVAL", "meta": {"commitMessage": "B"},
             "service": {"id": "s", "name": "web"}},
        ]
    }
    out = decide(state, {"surfaced_correlation_ids": ["a"]})["output"]
    assert out["needs_approval_count"] == 2
    assert out["new_action_count"] == 1
    assert out["actions"][0]["correlation_id"] == "b"


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------

def test_non_list_deployments_failsafe():
    for bad in (None, "x", 5, {"id": "d"}):
        out = decide({"deployments": bad}, {})["output"]
        assert out["needs_approval_count"] == 0
        assert out["actions"] == []


def test_non_dict_nodes_dropped():
    state = {"deployments": ["string", 42, None,
                             {"id": "d", "status": "NEEDS_APPROVAL",
                              "meta": {"commitMessage": "ok"},
                              "service": {"id": "s", "name": "web"}}]}
    out = decide(state, {})["output"]
    assert out["needs_approval_count"] == 1


def test_determinism():
    state = _one_needs_approval()
    ctx = {"surfaced_correlation_ids": ["other"]}
    assert decide(state, ctx) == decide(state, ctx)


def test_confidence_in_range_all_cases():
    cases = [{}, {"deployments": []}, _one_needs_approval(),
             {"deployments": [{"status": "NEEDS_APPROVAL"}]}]  # missing id
    for state in cases:
        conf = decide(state, {})["self_metric"]["confidence"]
        assert 0.1 <= conf <= 1.0


def test_missing_id_erodes_confidence():
    clean = decide(_one_needs_approval(), {})["self_metric"]["confidence"]
    dirty = decide({"deployments": [{"status": "NEEDS_APPROVAL",
                                     "service": {"id": "s", "name": "web"}}]},
                   {})["self_metric"]["confidence"]
    assert dirty < clean


def test_service_id_helper():
    assert _service_id({"service": {"id": "abc"}}) == "abc"
    assert _service_id({"service": {"id": ""}}) == ""
    assert _service_id({"service": None}) == ""
    assert _service_id({}) == ""


# ---------------------------------------------------------------------------
# Samples
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,want_needs,want_new", [
    ("no_approvals.json", 0, 0),
    ("new_approval.json", 1, 1),
    ("already_surfaced.json", 1, 0),
])
def test_samples(name, want_needs, want_new):
    sample = json.loads((ROOT / "samples" / name).read_text())
    out = decide(sample.get("state", {}), sample.get("context", {}))["output"]
    assert out["needs_approval_count"] == want_needs
    assert out["new_action_count"] == want_new


def test_new_approval_sample_queued_behind():
    sample = json.loads((ROOT / "samples" / "new_approval.json").read_text())
    out = decide(sample["state"], sample["context"])["output"]
    assert out["actions"][0]["context"]["queued_behind"] == 2
