"""Usage example — wire railway_deploys.py to the organ.

Shows how discovery-engine's ``app/services/railway_deploys.py`` would call
this organ: it does the I/O (Railway GraphQL list, DB dedup read), hands the
organ the resolved snapshot + prior state, and performs the writes the
decision authorises (creating one PendingWidgetAction per returned action).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from organ import decide  # noqa: E402


def main() -> None:
    # I/O the CALLER performs (here faked from a sample):
    sample = json.loads((Path(__file__).resolve().parent / "new_approval.json").read_text())
    state = sample["state"]          # = list_needs_approval_deployments() raw edges
    context = sample["context"]      # = ids that already have a pending action

    result = decide(state, context)
    out = result["output"]

    print("rationale:", result["rationale"])
    print("confidence:", result["self_metric"]["confidence"])
    print("needs_approval_count:", out["needs_approval_count"])
    print("new_action_count:", out["new_action_count"])
    for action in out["actions"]:
        # The caller would now create a PendingWidgetAction:
        #   PendingWidgetAction(action_type="deploy_approval",
        #       correlation_id=action["correlation_id"],
        #       title=action["title"], context_json=action["context"], ...)
        print("  CREATE:", action["title"], "| queued_behind=",
              action["context"]["queued_behind"])


if __name__ == "__main__":
    main()
