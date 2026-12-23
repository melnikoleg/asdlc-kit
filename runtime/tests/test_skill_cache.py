"""Workspace fingerprints that guard SkillCache reuse."""
from __future__ import annotations

from runtime.skill_cache import workspace_fingerprint


def _project(tmp_path):
    (tmp_path / ".claude" / "agents").mkdir(parents=True)
    (tmp_path / ".claude" / "agents" / "planner-agent.md").write_text(
        "Planner v1"
    )
    (tmp_path / "app.py").write_text("print('hello')\n")
    return tmp_path


def test_fingerprint_ignores_generated_docs_and_cache(tmp_path):
    root = _project(tmp_path)
    before = workspace_fingerprint(root)
    (root / "docs" / "task").mkdir(parents=True)
    (root / "docs" / "task" / "PRD.md").write_text("generated")
    (root / ".asdlc" / "skill-cache").mkdir(parents=True)
    (root / ".asdlc" / "skill-cache" / "entry.json").write_text("{}")
    assert workspace_fingerprint(root) == before
    (root / "app.py").write_text("print('changed')\n")
    assert workspace_fingerprint(root) != before


def test_changes_in_authored_docs_invalidate_fingerprint(tmp_path):
    root = _project(tmp_path)
    (root / "docs" / "design").mkdir(parents=True)
    reference = root / "docs" / "design" / "architecture.md"
    reference.write_text("Initial design")
    before = workspace_fingerprint(root)
    reference.write_text("Updated design")
    assert workspace_fingerprint(root) != before


def test_agent_instruction_change_invalidates_fingerprint(tmp_path):
    root = _project(tmp_path)
    before = workspace_fingerprint(root)
    (root / ".claude" / "agents" / "planner-agent.md").write_text("Planner v2")
    assert workspace_fingerprint(root) != before
