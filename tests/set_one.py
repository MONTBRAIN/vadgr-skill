"""A valid constants file for the tests, with no other effect on import, so the live drivers can
import it too."""

from __future__ import annotations

from ledger.control import DEFAULT_CONSTANTS


# The set one constants a valid constants file carries beside the timing defaults: an example of
# the owner's shapes, not his values.
SET_ONE = {
    "python": "3.12",
    "expression_allow": ["github.repository", "github.run_id"],
    "action_allow": {"actions/checkout": "0" * 40},
    "set_two_environments": [],
    "script_tools": [],
    "script_modules": [],
    "script_expressions": [],
    "script_env": [],
    "repositories": {"vadgr-skill": "MONTBRAIN/vadgr-skill", "vadgr-docs": "MONTBRAIN/vadgr-docs"},
    "set_one_workflows": {"vadgr-skill": [".github/workflows/secret-scan.yml"]},
    "set_one_code": {"vadgr-skill": ["verify/", "oracle/"]},
    "policy_documents": {"vadgr-docs": ["general/ENGINEERING.md", "AGENTS.md"]},
    "workflow_migration": {},
    "gate_repository": "vadgr-skill",
    "decision_register": {"repo": "vadgr-docs", "path": "PLANS.md", "heading": "# Decisions"},
    "review_tool": {"version": "2.1.346", "sha256": "0" * 64},
    "plan": {"repo": "vadgr-docs", "plans": "PLANS.md", "progress": "PROGRESS.md"},
}


def full_constants(**changes) -> dict:
    """A valid constants file: the timing defaults, the set one example, then the changes."""
    return {**DEFAULT_CONSTANTS, **SET_ONE, **changes}
