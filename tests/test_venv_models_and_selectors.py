"""TDD test suite for agentic-venv selectors, home helper, and venv/snapshot IR models."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentic_venv.selectors import (
    ALL_PARTS,
    CONTENT_PARTS,
    HARNESS_PARTS,
    filter_environment_bundle,
    filter_session_ir,
    parse_part_tokens,
)
from agentic_venv.models import (
    AgenticVenvError,
    AvenvManifest,
    CompactionCheckpoint,
    EnvironmentBundle,
    ExitCode,
    GitBundleMeta,
    GitRoots,
    HookItem,
    IRAssistantStep,
    IRTurn,
    InactiveItemRecord,
    LineageHop,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    PluginItem,
    PortSessionError,
    PromotionJournal,
    RuleItem,
    SessionIR,
    SkillItem,
    SubagentItem,
    TaskChecklistItem,
    VenvMetadata,
)
from agentic_venv.utils.paths import get_agentic_venv_home


def _sample_roots(root: str = "/repo") -> GitRoots:
    return GitRoots(
        is_git=True,
        git_dir=f"{root}/.git",
        common_dir=f"{root}/.git",
        worktree_root=root,
        main_checkout_root=root,
        common_repo_id_path=root,
        case_kind="standard_or_linked",
    )


def _rich_bundle() -> EnvironmentBundle:
    sha = "a" * 64
    return EnvironmentBundle(
        source_vendor="claude",
        source_session_id="sess-1",
        src_roots=_sample_roots(),
        tasks=[TaskChecklistItem(item_id="t1", subject="Write tests")],
        plan_markdown="# Implementation Plan\n",
        rules=[
            RuleItem(logical_name="CLAUDE.md", source_abs_path="/repo/CLAUDE.md", body_markdown="ws", sha256=sha, source_scope="workspace_root"),
            RuleItem(logical_name="global.md", source_abs_path="/home/.claude/CLAUDE.md", body_markdown="gl", sha256=sha, source_scope="global"),
        ],
        memories=[
            MemoryItem(logical_name="MEMORY.md", content="proj mem", sha256=sha, kind="auto_index", scope="repo_shared"),
            MemoryItem(logical_name="walkthrough.md", content="sess mem", sha256=sha, kind="walkthrough", scope="session"),
            MemoryItem(logical_name="user_mem.md", content="glob mem", sha256=sha, kind="global", scope="global"),
        ],
        skills=[
            SkillItem(name="ws-skill", scope="workspace", source_dir="/repo/.claude/skills/ws", description="ws", body_markdown="b", sha256=sha),
            SkillItem(name="user-skill", scope="global", source_dir="/home/.claude/skills/us", description="us", body_markdown="b", sha256=sha),
        ],
        subagents=[
            SubagentItem(name="ws-agent", scope="workspace", description="ws", body_markdown="b", sha256=sha),
            SubagentItem(name="user-agent", scope="global", description="us", body_markdown="b", sha256=sha),
        ],
        plugins=[
            PluginItem(name="ws-plug", scope="workspace", source_dir="/repo/plug", sha256=sha),
            PluginItem(name="user-plug", scope="global", source_dir="/home/plug", sha256=sha),
        ],
        hooks=[HookItem(event="PreToolUse", command="echo ok", sha256=sha)],
        mcp_servers=[
            MCPServerItem(name="ws-mcp", scope="workspace", transport="stdio", command="npx", sha256=sha),
            MCPServerItem(name="user-mcp", scope="global_user", transport="stdio", command="uvx", sha256=sha),
        ],
        permissions=PermissionProfile(
            tier=2,
            network_restricted=True,
            rules=[PermissionRule(decision="allow", kind="command", target_expr="pytest")],
        ),
    )


def test_agentic_venv_error_alias_and_part_constants() -> None:
    assert PortSessionError is AgenticVenvError
    err = AgenticVenvError("ERR_INVALID_PART", "bad token", ExitCode.PREFLIGHT_BLOCKED)
    assert isinstance(err, PortSessionError)
    assert err.code == "ERR_INVALID_PART"
    assert err.exit_code == ExitCode.PREFLIGHT_BLOCKED

    assert HARNESS_PARTS == frozenset(
        {"rules", "skills", "agents", "plugins", "hooks", "mcp", "permissions", "project_memory"}
    )
    assert CONTENT_PARTS == frozenset({"transcript", "tasks", "session_memory", "worktree"})
    assert HARNESS_PARTS.isdisjoint(CONTENT_PARTS)
    assert ALL_PARTS == (HARNESS_PARTS | CONTENT_PARTS)


def test_parse_part_tokens_expansions_defaults_and_unknown_rejection() -> None:
    assert parse_part_tokens(None) == set(ALL_PARTS)
    assert parse_part_tokens(None, default_mode="harness") == set(HARNESS_PARTS)
    assert parse_part_tokens(None, default_mode="content") == set(CONTENT_PARTS)
    assert parse_part_tokens("all") == set(ALL_PARTS)
    assert parse_part_tokens("harness,memory") == (set(HARNESS_PARTS) | {"project_memory", "session_memory"})
    assert parse_part_tokens("rules,skills,worktree") == {"rules", "skills", "worktree"}
    assert parse_part_tokens(["rules, skills", "mcp"]) == {"rules", "skills", "mcp"}

    with pytest.raises(AgenticVenvError) as exc_info:
        parse_part_tokens("rules,not_a_part")
    assert exc_info.value.code == "ERR_INVALID_PART"
    assert exc_info.value.exit_code == ExitCode.PREFLIGHT_BLOCKED


def test_filter_environment_bundle_empty_project_user_and_both() -> None:
    bundle = _rich_bundle()

    empty = filter_environment_bundle(bundle, set(ALL_PARTS), scope="empty")
    assert empty.source_vendor == "claude"
    assert empty.src_roots.common_dir == "/repo/.git"
    assert empty.rules == [] and empty.skills == [] and empty.memories == []
    assert empty.mcp_servers == [] and empty.hooks == [] and empty.tasks == []
    assert empty.permissions == PermissionProfile()

    proj = filter_environment_bundle(bundle, set(ALL_PARTS), scope="project")
    assert [r.logical_name for r in proj.rules] == ["CLAUDE.md"]
    assert [s.name for s in proj.skills] == ["ws-skill"]
    assert [a.name for a in proj.subagents] == ["ws-agent"]
    assert [p.name for p in proj.plugins] == ["ws-plug"]
    assert [m.name for m in proj.mcp_servers] == ["ws-mcp"]
    assert {m.logical_name for m in proj.memories} == {"MEMORY.md", "walkthrough.md"}
    assert len(proj.hooks) == 1 and proj.permissions.tier == 2 and len(proj.tasks) == 1

    proj_min = filter_environment_bundle(bundle, {"rules", "session_memory"}, scope="project")
    assert [r.logical_name for r in proj_min.rules] == ["CLAUDE.md"]
    assert [m.logical_name for m in proj_min.memories] == ["walkthrough.md"]
    assert proj_min.skills == [] and proj_min.hooks == [] and proj_min.permissions == PermissionProfile()

    usr_all = filter_environment_bundle(bundle, set(ALL_PARTS), scope="user")
    assert [r.logical_name for r in usr_all.rules] == ["global.md"]
    assert [s.name for s in usr_all.skills] == ["user-skill"]
    assert [a.name for a in usr_all.subagents] == ["user-agent"]
    assert [p.name for p in usr_all.plugins] == ["user-plug"]
    assert [m.name for m in usr_all.mcp_servers] == ["user-mcp"]
    assert [m.logical_name for m in usr_all.memories] == ["user_mem.md"]
    assert usr_all.hooks == [] and usr_all.permissions == PermissionProfile()

    usr_sel = filter_environment_bundle(bundle, set(ALL_PARTS), scope="user", user_parts={"skills", "mcp"})
    assert [s.name for s in usr_sel.skills] == ["user-skill"]
    assert [m.name for m in usr_sel.mcp_servers] == ["user-mcp"]
    assert usr_sel.rules == [] and usr_sel.subagents == [] and usr_sel.plugins == [] and usr_sel.memories == []

    both_sel = filter_environment_bundle(bundle, set(ALL_PARTS), scope="both", user_parts={"skills", "mcp"})
    assert [r.logical_name for r in both_sel.rules] == ["CLAUDE.md"]
    assert {s.name for s in both_sel.skills} == {"ws-skill", "user-skill"}
    assert [a.name for a in both_sel.subagents] == ["ws-agent"]
    assert [p.name for p in both_sel.plugins] == ["ws-plug"]
    assert {m.name for m in both_sel.mcp_servers} == {"ws-mcp", "user-mcp"}
    assert {m.logical_name for m in both_sel.memories} == {"MEMORY.md", "walkthrough.md"}


def test_filter_session_ir_selective_transcript_and_tasks() -> None:
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="sess-1",
        source_cwd_realpath="/repo",
        compaction_checkpoints=[CompactionCheckpoint(summary_text="summary")],
        tasks=[TaskChecklistItem(item_id="1", subject="Do work")],
        turns=[IRTurn(turn_index=0, timestamp="2026-12-12T00:00:00Z", user_kind="human", user_text="hi", steps=[IRAssistantStep(text="yo")])],
        archival_pre_compaction_turns=[IRTurn(turn_index=0, timestamp="2026-12-12T00:00:00Z", user_kind="human", user_text="old")],
    )

    only_tx = filter_session_ir(ir, {"transcript"})
    assert len(only_tx.turns) == 1
    assert len(only_tx.archival_pre_compaction_turns) == 1
    assert len(only_tx.compaction_checkpoints) == 1
    assert only_tx.tasks == []

    only_tasks = filter_session_ir(ir, {"tasks"})
    assert len(only_tasks.tasks) == 1
    assert only_tasks.turns == []
    assert only_tasks.archival_pre_compaction_turns == []
    assert only_tasks.compaction_checkpoints == []

    harness_only = filter_session_ir(ir, set(HARNESS_PARTS))
    assert harness_only.turns == [] and harness_only.tasks == []


def test_get_agentic_venv_home_default_and_override_0700(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default_home = get_agentic_venv_home()
    assert default_home == Path(os.environ["HOME"]) / ".agentic-venv"
    assert default_home.is_dir()
    assert stat.S_IMODE(default_home.stat().st_mode) == 0o700

    custom = tmp_path / "custom_avenv_home"
    custom.mkdir(mode=0o755)
    os.chmod(custom, 0o755)
    monkeypatch.setenv("AGENTIC_VENV_HOME", str(custom))
    resolved = get_agentic_venv_home()
    assert resolved == custom
    assert stat.S_IMODE(resolved.stat().st_mode) == 0o700


def test_venv_and_snapshot_strict_models_roundtrip_and_forbid_extra() -> None:
    hop = LineageHop(hop_index=0, vendor="claude", venv_name="dev", session_id="s1", turn_count=3, timestamp="2026-12-12T10:00:00Z")
    inact = InactiveItemRecord(category="hook", logical_name="Stop[0]", origin_vendor="claude", reason="unsupported", warning_code="WARN_HOOK_SKIPPED")

    meta = VenvMetadata(
        venv_id="venv-01",
        name="dev",
        vendor="codex",
        created_at="2026-12-12T10:05:00Z",
        workdir_realpath="/repo",
        inactive_items=[inact],
        lineage=[hop],
    )
    assert VenvMetadata.model_validate_json(meta.model_dump_json()) == meta

    git_meta = GitBundleMeta(origin_url="https://example.com/repo.git", branch="main", head_sha="deadbeef", has_bundle=True)
    assert GitBundleMeta.model_validate_json(git_meta.model_dump_json()) == git_meta

    manifest = AvenvManifest(
        mode="both",
        source_vendor="claude",
        source_venv_name="dev",
        exported_at="2026-12-12T10:10:00Z",
        bundle_sha256="b" * 64,
        parts_included=sorted(ALL_PARTS),
        inactive_items=[inact],
        lineage=[hop],
        counts={"turns": 3},
    )
    assert AvenvManifest.model_validate_json(manifest.model_dump_json()) == manifest

    promo = PromotionJournal(
        promotion_id="prom-01",
        created_at="2026-12-12T10:15:00Z",
        target_vendor="claude",
        scope="project",
        target_root="/repo",
        created_paths=["/repo/.claude/skills/s1/SKILL.md"],
    )
    assert PromotionJournal.model_validate_json(promo.model_dump_json()) == promo

    with pytest.raises(ValidationError):
        VenvMetadata.model_validate({**meta.model_dump(), "unexpected_field": 123})
    with pytest.raises(ValidationError):
        AvenvManifest.model_validate({**manifest.model_dump(), "unexpected_field": "bad"})
    with pytest.raises(ValidationError):
        PromotionJournal.model_validate({**promo.model_dump(), "extra": True})


def test_selectors_edge_cases_runtime_type_hints_and_acyclic_imports() -> None:
    import subprocess
    import sys
    import typing

    assert parse_part_tokens("content") == set(CONTENT_PARTS)
    assert parse_part_tokens("", default_mode="harness") == set(HARNESS_PARTS)
    assert parse_part_tokens([], default_mode="content") == set(CONTENT_PARTS)

    with pytest.raises(AgenticVenvError) as comma_exc:
        parse_part_tokens(",")
    assert comma_exc.value.code == "ERR_INVALID_PART"

    for fn in (parse_part_tokens, filter_environment_bundle, filter_session_ir, get_agentic_venv_home):
        hints = typing.get_type_hints(fn)
        assert "return" in hints

    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, agentic_venv.selectors; "
                "assert 'agentic_venv.transactions' not in sys.modules; "
                "assert not any(m.startswith('agentic_venv.adapters.') for m in sys.modules)"
            ),
        ],
        check=True,
    )


def test_final_review_both_scope_user_parts_intersection_and_dropped_plugin_hooks() -> None:
    bundle = _rich_bundle()
    # Attach a global plugin hook in bundle.hooks referencing user-plug's source_dir
    user_plug_dir = "/Users/dev/.claude/plugins/user-plug"
    bundle.plugins[1].source_dir = user_plug_dir
    bundle.hooks.append(
        HookItem(
            event="PreToolUse",
            handler_type="command",
            matcher="Bash",
            command=f"{user_plug_dir}/check.sh",
            plugin_root_dir=user_plug_dir,
            sha256="9" * 64,
        )
    )

    # 1. scope="both" with parts={"rules"} and user_parts={"rules", "skills", "mcp"} must intersect usr_parts with parts!
    both_rules_only = filter_environment_bundle(
        bundle, parts={"rules"}, scope="both", user_parts={"rules", "skills", "mcp"}
    )
    assert {r.logical_name for r in both_rules_only.rules} == {"CLAUDE.md", "global.md"}
    assert both_rules_only.skills == []
    assert both_rules_only.mcp_servers == []

    # 2. Dropping global plugin (scope="project" or scope="both" without user "plugins") drops its HookItem too
    proj_filtered = filter_environment_bundle(bundle, set(ALL_PARTS), scope="project")
    assert [p.name for p in proj_filtered.plugins] == ["ws-plug"]
    assert len(proj_filtered.hooks) == 1
    assert proj_filtered.hooks[0].plugin_root_dir is None

    both_no_user_plug = filter_environment_bundle(bundle, set(ALL_PARTS), scope="both", user_parts={"skills"})
    assert [p.name for p in both_no_user_plug.plugins] == ["ws-plug"]
    assert all(h.plugin_root_dir != user_plug_dir for h in both_no_user_plug.hooks)

