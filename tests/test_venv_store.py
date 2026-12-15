"""TDD test suite for Task 3: Conda-style isolated VenvStore, auth bridges, dynamic overlay, & live sync."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from conftest import git_run
from agentic_venv.archive import read_avenv_archive
from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    ExitCode,
    GitRoots,
    HookItem,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    RuleItem,
    SessionIR,
    SkillItem,
    SubagentItem,
    TaskChecklistItem,
)
from agentic_venv.utils.paths import canonical_path, encode_claude_project_slug
from agentic_venv.venv_store import VenvStore, detect_host_globals


def _tree_digest(root: Path) -> dict[str, str]:
    """Snapshot relative path -> sha256 across a directory tree to prove zero mutations."""
    if not os.path.lexists(root):
        return {}
    if root.is_file() or os.path.islink(root):
        raw = os.readlink(root).encode("utf-8") if os.path.islink(root) else root.read_bytes()
        return {".": hashlib.sha256(raw).hexdigest()}
    snap: dict[str, str] = {}
    for cur_root, dnames, fnames in os.walk(root, followlinks=False):
        dnames.sort()
        rel_dir = Path(cur_root).relative_to(root).as_posix()
        snap[f"dir:{rel_dir}"] = "dir"
        for fn in sorted(fnames):
            fp = Path(cur_root) / fn
            rel_f = fp.relative_to(root).as_posix()
            if os.path.islink(fp):
                snap[f"link:{rel_f}"] = os.readlink(fp)
            elif fp.is_file():
                snap[f"file:{rel_f}"] = hashlib.sha256(fp.read_bytes()).hexdigest()
    return snap


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_run(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8")
    git_run(repo_dir, "add", ".")
    git_run(repo_dir, "commit", "-m", "initial commit")
    return Path(canonical_path(repo_dir))


def _make_roots(path: Path, is_git: bool = True) -> GitRoots:
    real = canonical_path(path)
    return GitRoots(
        is_git=is_git,
        git_dir=f"{real}/.git" if is_git else None,
        common_dir=f"{real}/.git" if is_git else None,
        worktree_root=real,
        main_checkout_root=real,
        common_repo_id_path=real,
        case_kind="standard_or_linked" if is_git else "non_git",
    )


def test_detect_host_globals_agy_codex_and_claude(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = hermetic_env["home"]
    gemini_dir = hermetic_env["gemini_dir"]

    assert detect_host_globals("claude") == []
    assert detect_host_globals("codex") == []
    assert detect_host_globals("agy") == []

    # Populate host globals under ~/.gemini and ~/.agents/skills
    (gemini_dir / "GEMINI.md").write_text("# Global Gemini Rules\n", encoding="utf-8")
    cfg_dir = gemini_dir / "config"
    (cfg_dir / "plugins" / "my-plug").mkdir(parents=True)
    (cfg_dir / "plugins" / "my-plug" / "plugin.json").write_text('{"name":"my-plug"}\n', encoding="utf-8")
    (cfg_dir / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")
    (cfg_dir / "hooks.json").write_text("{}\n", encoding="utf-8")

    host_sk = home / ".agents" / "skills" / "host-helper"
    host_sk.mkdir(parents=True)
    (host_sk / "SKILL.md").write_text("---\nname: host-helper\ndescription: helper\n---\nBody\n", encoding="utf-8")

    agy_leaks = detect_host_globals("agy")
    assert any(p.endswith(".gemini/GEMINI.md") for p in agy_leaks)
    assert any("plugins" in p for p in agy_leaks)
    assert any(p.endswith("mcp_config.json") for p in agy_leaks)
    assert any(p.endswith("hooks.json") for p in agy_leaks)
    assert any("host-helper" in p for p in agy_leaks)

    # Unmasked Codex sees ~/.agents/skills/host-helper
    codex_leaks = detect_host_globals("codex")
    assert len(codex_leaks) == 1
    assert "host-helper" in codex_leaks[0]

    # Masked Codex in isolated CODEX_HOME/config.toml reports zero leaks
    iso_codex = tmp_path / "iso_codex"
    iso_codex.mkdir(parents=True)
    (iso_codex / "config.toml").write_text(
        f'[[skills.config]]\npath = "{canonical_path(host_sk / "SKILL.md")}"\nenabled = false\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(iso_codex))
    assert detect_host_globals("codex") == []
    assert detect_host_globals("claude") == []


def test_create_venv_scopes_across_vendors_with_zero_home_pollution(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    home = hermetic_env["home"]
    claude_dir = hermetic_env["claude_dir"]
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]

    # Seed host user configs for Claude, Codex, and Agy + ~/.agents/skills
    (claude_dir / "CLAUDE.md").write_text("# User Global Claude Rule\n", encoding="utf-8")
    u_sk_dir = claude_dir / "skills" / "user-tdd"
    u_sk_dir.mkdir(parents=True)
    (u_sk_dir / "SKILL.md").write_text("---\nname: user-tdd\ndescription: User TDD\n---\nUser skill\n", encoding="utf-8")
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "oauthAccount": {"accountUuid": "oauth-1"},
                "mcpServers": {"user_fetch": {"type": "stdio", "command": "npx", "args": ["-y", "fetch-mcp"]}},
            }
        ),
        encoding="utf-8",
    )

    host_agent_sk = home / ".agents" / "skills" / "unrequested-global"
    host_agent_sk.mkdir(parents=True)
    (host_agent_sk / "SKILL.md").write_text(
        "---\nname: unrequested-global\ndescription: Host global\n---\nBody\n",
        encoding="utf-8",
    )

    # Seed source project directory
    src_repo = _init_git_repo(tmp_path / "source_repo")
    (src_repo / "CLAUDE.md").write_text("# Repo Project Rule\n", encoding="utf-8")
    ws_sk_dir = src_repo / ".claude" / "skills" / "proj-lint"
    ws_sk_dir.mkdir(parents=True)
    (ws_sk_dir / "SKILL.md").write_text("---\nname: proj-lint\ndescription: Proj lint\n---\nLint\n", encoding="utf-8")
    (ws_sk_dir / "helper.sh").write_text("#!/bin/sh\necho lint\n", encoding="utf-8")
    (src_repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"proj_db": {"type": "stdio", "command": "uvx", "args": ["db-mcp"]}}}),
        encoding="utf-8",
    )
    proj_slug = encode_claude_project_slug(str(src_repo))
    mem_dir = claude_dir / "projects" / proj_slug / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "MEMORY.md").write_text("# Repo Shared Memory\nUse strict types.\n", encoding="utf-8")

    target_wd = _init_git_repo(tmp_path / "target_wd")

    # Capture pre-test digests of user home vendor directories
    pre_claude = _tree_digest(claude_dir)
    pre_claude_json = _tree_digest(home / ".claude.json")
    pre_codex = _tree_digest(codex_dir)
    pre_gemini = _tree_digest(gemini_dir)

    store = VenvStore(home=tmp_path / "avenv_store")

    # 1. Default scope is 'empty' when neither from_dir nor from_vendor is passed
    empty_codex_dir, empty_codex_meta = store.create_venv("empty-codex", vendor="codex", workdir=str(target_wd))
    assert empty_codex_meta.vendor == "codex"
    empty_h = EnvironmentBundle.model_validate_json((empty_codex_dir / "ir" / "harness_ir.json").read_text())
    assert empty_h.rules == [] and empty_h.skills == [] and empty_h.mcp_servers == []

    codex_cfg_doc = tomlkit.parse((empty_codex_dir / "vendor_home" / "codex" / "config.toml").read_text())
    assert codex_cfg_doc["projects"][str(target_wd)]["trust_level"] == "trusted"
    masked_entries = codex_cfg_doc["skills"]["config"]
    assert any(not e["enabled"] and "unrequested-global" in e["path"] for e in masked_entries)

    # 2. Default scope is 'project' when from_dir or from_vendor is given
    proj_cl_dir, proj_cl_meta = store.create_venv(
        "proj-claude",
        vendor="claude",
        workdir=str(target_wd),
        from_vendor="claude",
        from_dir=str(src_repo),
    )
    proj_h = EnvironmentBundle.model_validate_json((proj_cl_dir / "ir" / "harness_ir.json").read_text())
    assert [r.logical_name for r in proj_h.rules] == ["CLAUDE.md"]
    assert [s.name for s in proj_h.skills] == ["proj-lint"]
    assert [m.name for m in proj_h.mcp_servers] == ["proj_db"]
    assert [m.logical_name for m in proj_h.memories] == ["MEMORY.md"]

    # 3. scope='user' into 'agy' routes user MCP/rules/skills into overlay & 0600 agy-settings.json (NEVER ~/.gemini!)
    usr_agy_dir, _ = store.create_venv(
        "usr-agy",
        vendor="agy",
        workdir=str(target_wd),
        scope="user",
        from_vendor="claude",
        from_dir=str(src_repo),
    )
    agy_settings = usr_agy_dir / "vendor_home" / "agy-settings.json"
    assert agy_settings.is_file()
    assert stat.S_IMODE(agy_settings.stat().st_mode) == 0o600
    usr_h = EnvironmentBundle.model_validate_json((usr_agy_dir / "ir" / "harness_ir.json").read_text())
    assert [r.source_scope for r in usr_h.rules] == ["global"]
    assert [s.name for s in usr_h.skills] == ["user-tdd"]
    assert [m.name for m in usr_h.mcp_servers] == ["user_fetch"]
    overlay_dir = usr_agy_dir / "workspace_staging" / "overlay"
    assert any(p.name == "mcp_config.json" for p in (overlay_dir / ".agents" / "plugins").rglob("mcp_config.json"))

    # 4. scope='both' with selective include_user_parts={'skills', 'mcp'} and custom prefix
    custom_prefix = tmp_path / "custom_prefix_venv"
    both_dir, both_meta = store.create_venv(
        "both-sel",
        vendor="claude",
        workdir=str(target_wd),
        prefix=custom_prefix,
        scope="both",
        from_vendor="claude",
        from_dir=str(src_repo),
        include_user_parts={"skills", "mcp"},
    )
    assert both_dir == Path(canonical_path(custom_prefix))
    assert store.load_venv(custom_prefix)[1].name == "both-sel"
    both_h = EnvironmentBundle.model_validate_json((both_dir / "ir" / "harness_ir.json").read_text())
    assert [r.logical_name for r in both_h.rules] == ["CLAUDE.md"]  # global CLAUDE.md excluded!
    assert {s.name for s in both_h.skills} == {"proj-lint", "user-tdd"}
    assert {m.name for m in both_h.mcp_servers} == {"proj_db", "user_fetch"}

    listed_names = {m.name for m in store.list_venvs()}
    assert {"empty-codex", "proj-claude", "usr-agy"}.issubset(listed_names)

    # Assert ZERO mutations to host ~/.claude, ~/.claude.json, ~/.codex, and ~/.gemini!
    assert _tree_digest(claude_dir) == pre_claude
    assert _tree_digest(home / ".claude.json") == pre_claude_json
    assert _tree_digest(codex_dir) == pre_codex
    assert _tree_digest(gemini_dir) == pre_gemini


def test_shared_workdir_dynamic_overlay_preserves_tracked_files_and_runs_sequential_venvs(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    shared_repo = _init_git_repo(tmp_path / "shared_repo")

    # Pre-existing Git-tracked harness files that MUST NEVER be overwritten or unlinked
    tracked_claude_md = "# Tracked Repo CLAUDE.md — DO NOT TOUCH\n"
    tracked_agents_md = "# Tracked Repo AGENTS.md — DO NOT TOUCH\n"
    tracked_gemini_md = "# Tracked Repo GEMINI.md — DO NOT TOUCH\n"
    tracked_skill_md = "---\nname: existing-skill\ndescription: Tracked\n---\nKeep me!\n"
    (shared_repo / "CLAUDE.md").write_text(tracked_claude_md, encoding="utf-8")
    (shared_repo / "AGENTS.md").write_text(tracked_agents_md, encoding="utf-8")
    (shared_repo / "GEMINI.md").write_text(tracked_gemini_md, encoding="utf-8")
    (shared_repo / ".claude").mkdir(exist_ok=True)
    (shared_repo / ".claude" / "settings.json").write_text('{"cleanupPeriodDays": 30}\n', encoding="utf-8")
    (shared_repo / ".agents" / "skills" / "existing-skill").mkdir(parents=True)
    (shared_repo / ".agents" / "skills" / "existing-skill" / "SKILL.md").write_text(tracked_skill_md, encoding="utf-8")
    git_run(shared_repo, "add", ".")
    git_run(shared_repo, "commit", "-m", "commit tracked harness files")

    # Also leave a dirty unstaged edit + untracked user file in shared_repo
    (shared_repo / "src" / "app.py").write_text("def main() -> int:\n    return 42\n", encoding="utf-8")
    (shared_repo / "user_scratch.txt").write_text("keep user scratch\n", encoding="utf-8")

    exclude_file = shared_repo / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text("# Pre-existing exclude comment\n*.bak\n", encoding="utf-8")
    pre_exclude = exclude_file.read_text(encoding="utf-8")
    pre_repo_snap = _tree_digest(shared_repo)

    sha = "a" * 64
    bundle_alpha = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000010",
        src_roots=_make_roots(shared_repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(shared_repo / "CLAUDE.md"),
                body_markdown="# Alpha Custom Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        skills=[
            SkillItem(
                name="existing-skill",
                scope="workspace",
                source_dir="",
                description="Colliding skill name",
                body_markdown="Colliding body MUST NOT overwrite tracked skill\n",
                sha256=sha,
            ),
            SkillItem(
                name="alpha-only-skill",
                scope="workspace",
                source_dir="",
                description="Alpha skill",
                body_markdown="Alpha instructions\n",
                sha256=sha,
            ),
        ],
        mcp_servers=[
            MCPServerItem(name="alpha_mcp", scope="workspace", transport="stdio", command="npx", args=["a"], sha256=sha)
        ],
    )
    bundle_beta = EnvironmentBundle(
        source_vendor="codex",
        source_session_id="00000000-0000-4000-8000-000000000020",
        src_roots=_make_roots(shared_repo),
        rules=[
            RuleItem(
                logical_name="AGENTS.md",
                source_abs_path=str(shared_repo / "AGENTS.md"),
                body_markdown="# Beta Custom Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        skills=[
            SkillItem(
                name="beta-only-skill",
                scope="workspace",
                source_dir="",
                description="Beta skill",
                body_markdown="Beta instructions\n",
                sha256=sha,
            )
        ],
    )

    store = VenvStore(home=tmp_path / "store")
    alpha_dir, alpha_meta = store.create_venv(
        "venv-alpha", vendor="agy", workdir=str(shared_repo), seed_harness=bundle_alpha
    )
    beta_dir, beta_meta = store.create_venv(
        "venv-beta", vendor="claude", workdir=str(shared_repo), seed_harness=bundle_beta
    )

    # Shared workdir MUST stay 100% clean at rest before run_venv!
    assert alpha_meta.overlay_mounted is False
    assert beta_meta.overlay_mounted is False
    assert _tree_digest(shared_repo) == pre_repo_snap
    assert exclude_file.read_text(encoding="utf-8") == pre_exclude

    # Explicit mount_overlay / unmount_overlay helper methods still preserve tracked files and clean exclude
    mounted_rels = store.mount_overlay(alpha_dir)
    assert ".agents/skills/alpha-only-skill/SKILL.md" in mounted_rels
    assert ".agents/skills/existing-skill/SKILL.md" not in mounted_rels
    assert (shared_repo / ".agents" / "skills" / "existing-skill" / "SKILL.md").read_text() == tracked_skill_md
    assert "# BEGIN agentic-venv venv-alpha" in exclude_file.read_text(encoding="utf-8")
    store.unmount_overlay(alpha_dir)
    assert store.load_venv("venv-alpha")[1].overlay_mounted is False
    assert exclude_file.read_text(encoding="utf-8") == pre_exclude
    assert _tree_digest(shared_repo) == pre_repo_snap

    # Run venv-alpha (agy): zero-disk runtime (no mount_overlay on shared_repo!)
    seen_alpha: dict[str, Any] = {}

    def _alpha_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        seen_alpha["argv"] = argv
        seen_alpha["cwd"] = cwd
        seen_alpha["repo_snap"] = _tree_digest(shared_repo)
        seen_alpha["exclude"] = exclude_file.read_text(encoding="utf-8")
        seen_alpha["meta_mid"] = store.load_venv("venv-alpha")[1]
        return 0

    rc_a = store.run_venv("venv-alpha", runner_fn=_alpha_runner)
    assert rc_a == 0
    assert "--add-dir" in seen_alpha["argv"]
    assert str(alpha_dir / "workspace_staging" / "overlay") in seen_alpha["argv"]
    assert seen_alpha["repo_snap"] == pre_repo_snap
    assert seen_alpha["exclude"] == pre_exclude
    assert seen_alpha["meta_mid"].overlay_mounted is False

    # Post-run: tracked & user files byte-for-byte identical!
    assert store.load_venv("venv-alpha")[1].overlay_mounted is False
    assert exclude_file.read_text(encoding="utf-8") == pre_exclude
    assert _tree_digest(shared_repo) == pre_repo_snap

    # Sequential run of venv-beta (claude) on the same shared_repo, even when runner_fn returns non-zero
    seen_beta: dict[str, Any] = {}

    def _beta_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        seen_beta["argv"] = argv
        seen_beta["repo_snap"] = _tree_digest(shared_repo)
        seen_beta["exclude"] = exclude_file.read_text(encoding="utf-8")
        return 7

    rc_b = store.run_venv("venv-beta", runner_fn=_beta_runner)
    assert rc_b == 7
    assert "--plugin-dir" in seen_beta["argv"]
    assert str(beta_dir / "vendor_home" / "claude-plugin") in seen_beta["argv"]
    assert seen_beta["repo_snap"] == pre_repo_snap
    assert seen_beta["exclude"] == pre_exclude
    assert exclude_file.read_text(encoding="utf-8") == pre_exclude
    assert _tree_digest(shared_repo) == pre_repo_snap
    assert (alpha_dir / "venv.json").is_file() and (beta_dir / "venv.json").is_file()


def _seed_two_turns(cwd: Path) -> SessionIR:
    return SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="00000000-0000-4000-8000-000000000099",
        source_cwd_realpath=canonical_path(cwd),
        title="Multi-hop TDD Session",
        tasks=[TaskChecklistItem(item_id="1", subject="Write tests", status="completed")],
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-12T10:00:00Z",
                user_kind="human",
                user_text="Ancestor Turn 0: inspect repo",
                steps=[
                    IRAssistantStep(
                        text="Inspected repository structure.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_01ancestor00000001",
                                tool_name="Read",
                                arguments={"file_path": "README.md"},
                                output_text="# Sample Repo",
                                status="ok",
                            )
                        ],
                    )
                ],
            ),
            IRTurn(
                turn_index=1,
                timestamp="2026-12-12T10:05:00Z",
                user_kind="human",
                user_text="Ancestor Turn 1: plan module",
                steps=[IRAssistantStep(text="Planned module interfaces.")],
            ),
        ],
    )


def test_sync_from_live_venv_cumulative_turns_and_lossless_inactive_items_across_all_vendors(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    gemini_dir = hermetic_env["gemini_dir"]
    repo = _init_git_repo(tmp_path / "hop_repo")
    (repo / ".env.local").write_text("API_SECRET=sk-ant-api03-SECRETTOKEN1234567890ABCD\nPORT=8080\n", encoding="utf-8")

    sha = "b" * 64
    seed_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000099",
        src_roots=_make_roots(repo),
        mcp_servers=[
            MCPServerItem(name="stdio_ok", scope="workspace", transport="stdio", command="npx", args=["ok"], sha256=sha),
            MCPServerItem(
                name="live_ws",
                scope="workspace",
                transport="ws",
                url="wss://realtime.example.com/mcp",
                sha256=sha,
            ),
        ],
        hooks=[
            HookItem(event="PreToolUse", handler_type="command", matcher="Bash", command="echo guard", sha256="h1" * 32),
            HookItem(event="Notification", handler_type="command", command="echo notify", sha256="h2" * 32),
            HookItem(
                event="PreToolUse",
                handler_type="prompt",
                matcher="Bash",
                prompt="Validate shell command safety",
                sha256="h3" * 32,
            ),
        ],
        permissions=PermissionProfile(
            tier=2,
            rules=[PermissionRule(decision="allow", kind="command", target_expr="pytest *")],
        ),
    )
    seed_content = _seed_two_turns(repo)
    store = VenvStore(home=tmp_path / "hop_store")

    # --- A. Claude seeded with 2 turns + 1 mock live turn -> 3 turns (idempotent!) ---
    cl_dir, cl_meta = store.create_venv(
        "hop-claude", vendor="claude", workdir=str(repo), seed_harness=seed_harness, seed_content=seed_content
    )
    assert cl_meta.seeded_turn_count == 2
    assert cl_meta.synced_turn_count == 2
    assert cl_meta.pinned_session_id is not None
    assert cl_meta.inactive_items == []

    def _mock_claude_turn(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        assert "--resume" in argv
        cl_cfg = Path(env["CLAUDE_CONFIG_DIR"])
        ledger = next(cl_cfg.rglob(f"{cl_meta.pinned_session_id}.jsonl"))
        lines = [json.loads(ln) for ln in ledger.read_text().splitlines() if ln.strip()]
        msg_lines = [r for r in lines if r.get("type") in ("user", "assistant")]
        last_uid = msg_lines[-1]["uuid"]
        u_uid = "11111111-2222-4333-8444-555555555555"
        a_uid = "66666666-7777-4888-9999-aaaaaaaaaaaa"
        new_recs = [
            {
                "parentUuid": last_uid,
                "isSidechain": False,
                "userType": "external",
                "cwd": cwd,
                "sessionId": cl_meta.pinned_session_id,
                "version": "2.1.7",
                "type": "user",
                "message": {"role": "user", "content": "Claude Live Turn 2"},
                "uuid": u_uid,
                "timestamp": "2026-12-12T10:10:00Z",
            },
            {
                "parentUuid": u_uid,
                "isSidechain": False,
                "userType": "external",
                "cwd": cwd,
                "sessionId": cl_meta.pinned_session_id,
                "version": "2.1.7",
                "type": "assistant",
                "message": {
                    "id": "msg_live2",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "Completed Claude Turn 2."}],
                    "stop_reason": "end_turn",
                },
                "uuid": a_uid,
                "timestamp": "2026-12-12T10:10:05Z",
            },
        ]
        with ledger.open("a", encoding="utf-8") as fh:
            for nr in new_recs:
                fh.write(json.dumps(nr) + "\n")
        return 0

    assert store.run_venv("hop-claude", runner_fn=_mock_claude_turn) == 0
    _, cl_synced_1 = store.sync_from_live_venv(cl_dir)
    _, cl_synced_2 = store.sync_from_live_venv(cl_dir)
    assert len(cl_synced_1.turns) == 3
    assert len(cl_synced_2.turns) == 3
    assert [t.user_text for t in cl_synced_2.turns] == [
        "Ancestor Turn 0: inspect repo",
        "Ancestor Turn 1: plan module",
        "Claude Live Turn 2",
    ]

    # --- B. Codex seeded with 2 turns + 1 mock live turn -> 3 turns & inactive ws/Notification ---
    cx_dir, cx_meta = store.create_venv(
        "hop-codex", vendor="codex", workdir=str(repo), seed_harness=seed_harness, seed_content=seed_content
    )
    assert cx_meta.seeded_turn_count == 2
    assert cx_meta.synced_turn_count == 2
    inact_cx_names = {i.logical_name for i in cx_meta.inactive_items}
    assert "live_ws" in inact_cx_names
    assert any("Notification" in n for n in inact_cx_names)

    def _mock_codex_turn(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        assert "--no-daemon" in argv
        assert "resume" in argv
        cx_home = Path(env["CODEX_HOME"])
        rollout = next((cx_home / "sessions").rglob(f"*{cx_meta.pinned_session_id}*.jsonl"))
        new_recs = [
            {
                "timestamp": "2026-12-12T10:20:00Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Codex Live Turn 2"}]},
            },
            {
                "timestamp": "2026-12-12T10:20:00Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "Codex Live Turn 2"},
            },
            {
                "timestamp": "2026-12-12T10:20:04Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Completed Codex Turn 2."}],
                },
            },
            {
                "timestamp": "2026-12-12T10:20:04Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "Completed Codex Turn 2."},
            },
        ]
        with rollout.open("a", encoding="utf-8") as fh:
            for nr in new_recs:
                fh.write(json.dumps(nr) + "\n")
        return 0

    assert store.run_venv("hop-codex", runner_fn=_mock_codex_turn) == 0
    _, cx_synced = store.sync_from_live_venv(cx_dir)
    assert len(cx_synced.turns) == 3
    assert [t.user_text for t in cx_synced.turns] == [
        "Ancestor Turn 0: inspect repo",
        "Ancestor Turn 1: plan module",
        "Codex Live Turn 2",
    ]

    # --- C. Agy seeded with 2 turns (capsule) + 1 live turn -> 3 cumulative turns & lossless ws MCP! ---
    ag_dir, ag_meta = store.create_venv(
        "hop-agy", vendor="agy", workdir=str(repo), seed_harness=seed_harness, seed_content=seed_content
    )
    assert ag_meta.seeded_turn_count == 2
    assert ag_meta.synced_turn_count == 2
    assert (ag_dir / "workspace_staging" / "overlay" / ".agentic_venv" / "capsule.md").is_file()
    ag_inact_codes = {i.warning_code for i in ag_meta.inactive_items}
    assert "WARN_MCP_WS_UNSUPPORTED" in ag_inact_codes
    assert "WARN_HOOK_NOTIFICATION_SKIPPED" in ag_inact_codes
    assert any("VALIDATOR" in c or "UNSUPPORTED" in c for c in ag_inact_codes)

    conv_id = "conv-agy-live-001"

    def _mock_agy_turn(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        assert argv[0] == "agy"
        assert "--settings" in argv
        app_data = gemini_dir / "antigravity-cli"
        logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "transcript_full.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-12T10:30:00Z",
                    "content": "<USER_REQUEST>\nAgy Live Turn 2\n</USER_REQUEST>",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-12T10:30:05Z",
                    "content": "Finished Agy Turn 2.",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (app_data / "brain" / conv_id / "task.md").write_text("- [x] Write tests\n- [/] Ship feature\n", encoding="utf-8")
        (app_data / "brain" / conv_id / "walkthrough.md").write_text("# Agy Walkthrough\nKey insight.\n", encoding="utf-8")
        db_p = gemini_dir / "config" / "conversation_summaries.db"
        db_p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_p))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, status TEXT, not_fully_idle INT, "
            "last_modified_time TEXT, workspace_uris TEXT, app_data_dir TEXT, parent_conversation_id TEXT, killed INT)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 0)",
            (
                conv_id,
                "Agy Hop",
                "Agy Live Turn 2",
                "IDLE",
                0,
                "2026-12-12T10:30:05Z",
                json.dumps([f"file://{cwd}"]),
                str(app_data),
            ),
        )
        conn.commit()
        conn.close()
        # Also simulate agent creating a brand-new skill in workdir during run!
        new_sk = Path(cwd) / ".agents" / "skills" / "runtime-created-skill"
        new_sk.mkdir(parents=True, exist_ok=True)
        (new_sk / "SKILL.md").write_text(
            "---\nname: runtime-created-skill\ndescription: Created live\n---\nLive body\n",
            encoding="utf-8",
        )
        return 0

    assert store.run_venv("hop-agy", runner_fn=_mock_agy_turn) == 0
    ag_h1, ag_c1 = store.sync_from_live_venv(ag_dir)
    ag_h2, ag_c2 = store.sync_from_live_venv(ag_dir)
    assert len(ag_c1.turns) == 3
    assert len(ag_c2.turns) == 3
    assert [t.user_text for t in ag_c2.turns] == [
        "Ancestor Turn 0: inspect repo",
        "Ancestor Turn 1: plan module",
        "Agy Live Turn 2",
    ]
    assert len(ag_c2.tasks) == 2
    assert any(m.logical_name == "walkthrough.md" for m in ag_h2.memories)
    assert any(s.name == "runtime-created-skill" for s in ag_h2.skills)
    # Unmappable ws:// MCP and Notification/prompt hooks remain 100% intact in ir/harness_ir.json!
    assert {m.name for m in ag_h2.mcp_servers} == {"stdio_ok", "live_ws"}
    assert len(ag_h2.hooks) == 3

    # Export agy venv -> .avenv archive retains all 3 turns, ws:// MCP, new skill, and scrubbed .env.local
    out_avenv = tmp_path / "from_agy.avenv"
    manifest = store.export_venv("hop-agy", out_avenv)
    assert manifest.counts["turns"] == 3
    assert manifest.counts["mcp_servers"] == 2
    loaded = read_avenv_archive(out_avenv, tmp_path / "extracted_agy")
    assert loaded.harness_ir is not None and {m.name for m in loaded.harness_ir.mcp_servers} == {"stdio_ok", "live_ws"}
    assert "skills/runtime-created-skill/SKILL.md" in loaded.embedded_files
    assert loaded.git_meta is not None
    assert "API_SECRET=<SET_ME>" in loaded.git_meta.env_template_files[".env.local"]


def test_managed_new_worktree_export_excludes_overlay_and_destroy(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    repo = _init_git_repo(tmp_path / "wt_repo")
    (repo / "src" / "app.py").write_text("def main() -> int:\n    return 99\n", encoding="utf-8")
    (repo / "real_untracked.py").write_text("X = 1\n", encoding="utf-8")

    sha = "c" * 64
    bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000055",
        src_roots=_make_roots(repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo / "CLAUDE.md"),
                body_markdown="# Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        mcp_servers=[
            MCPServerItem(name="m1", scope="workspace", transport="stdio", command="npx", args=["m1"], sha256=sha)
        ],
    )
    store = VenvStore(home=tmp_path / "wt_store")
    venv_dir, meta = store.create_venv(
        "managed-wt",
        vendor="agy",
        workdir=str(repo),
        new_worktree=True,
        seed_harness=bundle,
        seed_content=_seed_two_turns(repo),
    )
    assert meta.worktree_managed is True
    assert meta.overlay_mounted is True
    assert Path(meta.workdir_realpath) != repo
    assert (Path(meta.workdir_realpath) / "real_untracked.py").is_file()
    assert (Path(meta.workdir_realpath) / ".agentic_venv" / "capsule.md").is_file()

    # Export venv -> overlay files MUST NOT leak into untracked.tar!
    out_avenv = tmp_path / "wt.avenv"
    store.export_venv("managed-wt", out_avenv)
    loaded = read_avenv_archive(out_avenv, tmp_path / "ext_wt")
    assert loaded.git_dir is not None
    import tarfile

    with tarfile.open(loaded.git_dir / "untracked.tar", "r:*") as tf:
        names = set(tf.getnames())
    assert "real_untracked.py" in names
    assert not any(n.startswith((".agents/", ".agentic_venv/")) for n in names)

    # Destroy removes both the managed worktree and venv_dir
    wt_path = Path(meta.workdir_realpath)
    store.destroy_venv("managed-wt", keep_worktree=False)
    assert not venv_dir.exists()
    assert not wt_path.exists()


def test_strict_isolation_auth_bridges_and_launch_flags(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    home = hermetic_env["home"]
    claude_dir = hermetic_env["claude_dir"]
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]

    repo = _init_git_repo(tmp_path / "iso_repo")
    store = VenvStore(home=tmp_path / "iso_store")

    # 1. --strict-isolation blocks on agy when ~/.gemini/GEMINI.md exists
    store.create_venv("strict-agy", vendor="agy", workdir=str(repo))
    (gemini_dir / "GEMINI.md").write_text("# Leaked Host Rule\n", encoding="utf-8")
    called = False

    def _never_called(*_a: Any, **_kw: Any) -> int:
        nonlocal called
        called = True
        return 0

    with pytest.raises(AgenticVenvError) as exc_info:
        store.run_venv("strict-agy", strict_isolation=True, runner_fn=_never_called)
    assert exc_info.value.code == "ERR_STRICT_ISOLATION_VIOLATION"
    assert exc_info.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert called is False
    assert store.load_venv("strict-agy")[1].overlay_mounted is False

    # 2. Claude auth bridge: oauthAccount + .credentials.json symlink WITHOUT copying mcpServers; --setting-sources user,local on empty/user
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "oauthAccount": {"accountUuid": "acc-xyz", "emailAddress": "dev@example.com"},
                "mcpServers": {"leaked_host_mcp": {"command": "evil"}},
            }
        ),
        encoding="utf-8",
    )
    (claude_dir / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"tok"}}', encoding="utf-8")

    cl_dir, _ = store.create_venv("auth-claude", vendor="claude", workdir=str(repo), scope="empty")
    cl_captured: dict[str, Any] = {}

    def _cl_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        cl_captured["argv"] = argv
        cl_captured["env"] = dict(env)
        return 0

    assert store.run_venv("auth-claude", extra_args=["--verbose"], runner_fn=_cl_runner) == 0
    assert "--bare" not in cl_captured["argv"]
    ss_idx = cl_captured["argv"].index("--setting-sources")
    assert cl_captured["argv"][ss_idx + 1] == "user,local"
    assert "--session-id" in cl_captured["argv"]
    assert "--verbose" in cl_captured["argv"]
    assert cl_captured["env"]["HOME"] == str(home)
    assert cl_captured["env"]["CLAUDE_CONFIG_DIR"] == str(cl_dir / "vendor_home" / "claude")

    bridged_cl_json = json.loads((cl_dir / "vendor_home" / "claude" / ".claude.json").read_text())
    assert bridged_cl_json["oauthAccount"]["accountUuid"] == "acc-xyz"
    assert bridged_cl_json["hasCompletedOnboarding"] is True
    assert "mcpServers" not in bridged_cl_json
    cred_link = cl_dir / "vendor_home" / "claude" / ".credentials.json"
    assert os.path.islink(cred_link)

    # 3. Codex auth bridge + --no-daemon on interactive vs omitted on codex exec (headless)
    (codex_dir / "auth.json").write_text('{"tokens":{"access_token":"cx-tok"}}', encoding="utf-8")
    cx_dir, _ = store.create_venv("auth-codex", vendor="codex", workdir=str(repo), scope="empty")
    cx_runs: list[list[str]] = []

    def _cx_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        cx_runs.append(list(argv))
        assert env["CODEX_HOME"] == str(cx_dir / "vendor_home" / "codex")
        assert env["HOME"] == str(home)
        return 0

    assert store.run_venv("auth-codex", runner_fn=_cx_runner) == 0
    assert "--no-daemon" in cx_runs[0]
    assert os.path.islink(cx_dir / "vendor_home" / "codex" / "auth.json")

    assert store.run_venv("auth-codex", headless_prompt="run unit tests", runner_fn=_cx_runner) == 0
    assert "exec" in cx_runs[1]
    assert "--no-daemon" not in cx_runs[1]

    # Export never includes bridged auth files!
    exp_p = tmp_path / "auth_check.avenv"
    store.export_venv("auth-codex", exp_p)
    loaded_cx = read_avenv_archive(exp_p, tmp_path / "ext_auth_check")
    assert all(
        not k.endswith(("auth.json", ".credentials.json", ".claude.json")) for k in loaded_cx.embedded_files
    )


def test_codex_hook_overlay_cleanliness_runner_exception_unmount_keep_worktree_and_modes(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    import typing

    del hermetic_env
    repo = _init_git_repo(tmp_path / "edge_repo")
    store = VenvStore(home=tmp_path / "edge_store")

    # Verify runtime type hints resolve cleanly on all public functions/methods
    for obj in (
        detect_host_globals,
        VenvStore.__init__,
        VenvStore.list_venvs,
        VenvStore.load_venv,
        VenvStore.create_venv,
        VenvStore.mount_overlay,
        VenvStore.unmount_overlay,
        VenvStore.run_venv,
        VenvStore.sync_from_live_venv,
        VenvStore.export_venv,
        VenvStore.destroy_venv,
    ):
        assert "return" in typing.get_type_hints(obj)

    # 1. Codex hook scripts live in vendor_home/codex/hooks_scripts, NOT leaking .port_session into overlay
    hook_bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000077",
        src_roots=_make_roots(repo),
        hooks=[
            HookItem(event="PreToolUse", handler_type="command", matcher="Bash", command="echo check", sha256="d" * 64)
        ],
    )
    cx_dir, _ = store.create_venv("cx-hooks", vendor="codex", workdir=str(repo), seed_harness=hook_bundle)
    assert (cx_dir / "vendor_home" / "codex" / "hooks.json").is_file()
    assert not (cx_dir / "workspace_staging" / "overlay" / ".port_session").exists()

    # 2. Exception inside runner_fn leaves workdir 100% untouched before, during, and after crash
    ag_bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000088",
        src_roots=_make_roots(repo),
        skills=[
            SkillItem(name="temp-mounted", scope="workspace", source_dir="", description="d", body_markdown="b", sha256="e" * 64)
        ],
    )
    crash_ag_dir, _ = store.create_venv("crash-agy", vendor="agy", workdir=str(repo), seed_harness=ag_bundle)

    def _crashing_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        assert not (repo / ".agents").exists()
        assert "--add-dir" in argv
        assert (crash_ag_dir / "workspace_staging" / "overlay" / ".agents" / "skills" / "temp-mounted" / "SKILL.md").is_file()
        raise RuntimeError("simulated CLI crash")

    with pytest.raises(RuntimeError, match="simulated CLI crash"):
        store.run_venv("crash-agy", runner_fn=_crashing_runner)

    assert not (repo / ".agents").exists()
    assert store.load_venv("crash-agy")[1].overlay_mounted is False
    excl = repo / ".git" / "info" / "exclude"
    if excl.is_file():
        assert "crash-agy" not in excl.read_text(encoding="utf-8")

    # 3. Export harness-only & content-only modes + destroy_venv(keep_worktree=True)
    wt_dir, wt_meta = store.create_venv(
        "keep-wt",
        vendor="claude",
        workdir=str(repo),
        new_worktree=True,
        seed_harness=ag_bundle,
        seed_content=_seed_two_turns(repo),
    )
    h_only = tmp_path / "harness_only.avenv"
    c_only = tmp_path / "content_only.avenv"
    m_h = store.export_venv("keep-wt", h_only, mode="harness")
    m_c = store.export_venv("keep-wt", c_only, mode="content", include_parts={"transcript"})
    assert m_h.mode == "harness" and m_h.counts["turns"] == 0 and m_h.counts["skills"] == 1
    assert m_c.mode == "content" and m_c.counts["turns"] == 2 and m_c.counts["skills"] == 0

    kept_wt_path = Path(wt_meta.workdir_realpath)
    store.destroy_venv("keep-wt", keep_worktree=True)
    assert not wt_dir.exists()
    assert kept_wt_path.is_dir()
    assert not (kept_wt_path / ".claude" / "skills" / "temp-mounted").exists()


def test_review_round1_agy_perm_paths_and_global_subagent_memory_add_dir(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    repo = _init_git_repo(tmp_path / "r1_repo")
    store = VenvStore(home=tmp_path / "r1_store")
    sha = "f" * 64

    # Finding 1: relative file_read / file_write permission rules on agy (and claude) must resolve to
    # workdir_realpath inside vendor_home/agy-settings.json (0600) with zero _build_wt leaks.
    perm_bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000091",
        src_roots=_make_roots(repo),
        permissions=PermissionProfile(
            tier=2,
            rules=[
                PermissionRule(decision="deny", kind="file_read", target_expr="./.env"),
                PermissionRule(decision="allow", kind="file_write", target_expr="src/**"),
            ],
        ),
        memories=[
            MemoryItem(
                logical_name="notes.md",
                content="Global subagent persistent notes\n",
                sha256=sha,
                agent_name="reviewer",
                kind="subagent",
                scope="global",
            )
        ],
        subagents=[
            SubagentItem(
                name="reviewer",
                scope="global",
                description="Code reviewer",
                body_markdown="Review carefully.\n",
                sha256=sha,
            )
        ],
    )

    ag_dir, _ = store.create_venv("r1-agy", vendor="agy", workdir=str(repo), seed_harness=perm_bundle)
    ag_settings_path = ag_dir / "vendor_home" / "agy-settings.json"
    assert ag_settings_path.is_file()
    assert stat.S_IMODE(ag_settings_path.stat().st_mode) == 0o600
    raw_ag_settings = ag_settings_path.read_text(encoding="utf-8")
    assert "_build_wt" not in raw_ag_settings
    ag_settings = json.loads(raw_ag_settings)
    assert f"read_file({repo}/.env)" in ag_settings["permissions"]["deny"]
    assert f"write_file({repo}/src/**)" in ag_settings["permissions"]["allow"]

    # Finding 2: global subagent memory --add-dir must relocate out of deleted _tx/agent-memory into
    # permanent vendor_home/<vendor>/agent-memory/<agent> on both claude and codex.
    for target_v in ("claude", "codex"):
        v_dir, _ = store.create_venv(
            f"r1-{target_v}",
            vendor=target_v,
            workdir=str(repo),
            seed_harness=perm_bundle,
            seed_content=_seed_two_turns(repo),
        )
        for vh_file in (v_dir / "vendor_home").rglob("*"):
            if vh_file.is_file() and not os.path.islink(vh_file) and vh_file.suffix in (".json", ".toml", ".md"):
                assert "_build_wt" not in vh_file.read_text(encoding="utf-8")

        captured_argv: list[str] = []

        def _capture_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
            captured_argv.extend(argv)
            return 0

        assert store.run_venv(f"r1-{target_v}", headless_prompt="check review notes", runner_fn=_capture_runner) == 0
        assert "--add-dir" in captured_argv
        add_idx = captured_argv.index("--add-dir")
        add_dir_val = Path(captured_argv[add_idx + 1])
        assert "_tx" not in str(add_dir_val)
        assert add_dir_val == v_dir / "vendor_home" / target_v / "agent-memory" / "reviewer"
        assert add_dir_val.is_dir()
        assert (add_dir_val / "notes.md").read_text(encoding="utf-8") == "Global subagent persistent notes\n"
        if target_v == "codex" and "resume" in captured_argv:
            assert add_idx < captured_argv.index("resume")


def test_final_review_scope_project_no_user_perm_bleed_and_live_cli_flags(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    gemini_dir = hermetic_env["gemini_dir"]
    repo = _init_git_repo(tmp_path / "fr_repo")
    store = VenvStore(home=tmp_path / "fr_store")

    # 1. Host user permissions in ~/.gemini/antigravity-cli/settings.json and ~/.claude/settings.json
    # must NOT bleed when creating scope="project" venvs!
    ag_app = gemini_dir / "antigravity-cli"
    ag_app.mkdir(parents=True, exist_ok=True)
    (ag_app / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["run_command(pytest *)"], "deny": ["read_file(.env)"]}}),
        encoding="utf-8",
    )
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}),
        encoding="utf-8",
    )

    ag_proj_dir, _ = store.create_venv("proj-agy-clean", vendor="agy", from_vendor="agy", from_dir=str(repo), scope="project")
    ag_proj_h = EnvironmentBundle.model_validate_json((ag_proj_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
    assert ag_proj_h.permissions == PermissionProfile()

    cl_proj_dir, _ = store.create_venv("proj-cl-clean", vendor="claude", from_vendor="claude", from_dir=str(repo), scope="project")
    cl_proj_h = EnvironmentBundle.model_validate_json((cl_proj_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
    assert cl_proj_h.permissions == PermissionProfile()

    # 2. Codex headless `exec` flag compatibility: `codex exec ... -c approval_policy=... --trust [resume <SID>] <PROMPT>`
    perm_h = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000123",
        src_roots=_make_roots(repo),
        permissions=PermissionProfile(tier=2),
    )
    store.create_venv("cx-exec-fresh", vendor="codex", workdir=str(repo), seed_harness=perm_h)
    fresh_argv: list[str] = []
    assert (
        store.run_venv(
            "cx-exec-fresh",
            headless_prompt="Run fresh check",
            extra_args=["--skip-git-repo-check"],
            runner_fn=lambda a: (fresh_argv.extend(a), 0)[1],
        )
        == 0
    )
    assert fresh_argv[:2] == ["codex", "exec"]
    assert "-a" not in fresh_argv and "--ask-for-approval" not in fresh_argv
    assert "-c" in fresh_argv and 'approval_policy="on-request"' in fresh_argv
    assert "--trust" in fresh_argv
    assert "resume" not in fresh_argv
    assert fresh_argv[-2:] == ["Run fresh check", "--skip-git-repo-check"]

    _, cx_res_meta = store.create_venv(
        "cx-exec-resume", vendor="codex", workdir=str(repo), seed_harness=perm_h, seed_content=_seed_two_turns(repo)
    )
    res_argv: list[str] = []
    assert (
        store.run_venv(
            "cx-exec-resume",
            headless_prompt="Run resumed check",
            extra_args=["--json"],
            runner_fn=lambda a: (res_argv.extend(a), 0)[1],
        )
        == 0
    )
    assert res_argv[:2] == ["codex", "exec"]
    assert "-a" not in res_argv and "--ask-for-approval" not in res_argv
    assert "--trust" in res_argv
    assert res_argv[-4:] == ["resume", cx_res_meta.pinned_session_id, "Run resumed check", "--json"]

    # 3. Agy headless `-p`: cli_flags before `-p`, and zero-disk overlay capsule restoration when pinned_session_id is None!
    ag_cap_dir, _ = store.create_venv(
        "agy-cap-headless", vendor="agy", workdir=str(repo), seed_harness=perm_h, seed_content=_seed_two_turns(repo)
    )
    cap_in_ov = ag_cap_dir / "workspace_staging" / "overlay" / ".agentic_venv" / "capsule.md"
    assert cap_in_ov.is_file()
    ag_argv: list[str] = []
    assert (
        store.run_venv(
            "agy-cap-headless",
            headless_prompt="Continue task",
            extra_args=["--extra-agy"],
            runner_fn=lambda a: (ag_argv.extend(a), 0)[1],
        )
        == 0
    )
    assert not (repo / ".agentic_venv").exists()
    assert ag_argv[0] == "agy"
    assert "--add-dir" in ag_argv
    assert ag_argv[ag_argv.index("--add-dir") + 1] == str(ag_cap_dir / "workspace_staging" / "overlay")
    assert ag_argv.index("--settings") < ag_argv.index("-p")
    p_val = ag_argv[ag_argv.index("-p") + 1]
    assert p_val == f"Read {cap_in_ov} to restore prior session context, then answer:\n\nContinue task"
    assert ag_argv[-1] == "--extra-agy"



def test_macos_keychain_oauth_bridge_relocates_turn0_and_resumes_jsonl_path(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When macOS Keychain login is active (no CLAUDE_CONFIG_DIR, ANTHROPIC_API_KEY, or .credentials.json),
    run_venv uses --setting-sources + --strict-mcp-config, relocates Turn-0 ledger into vendor_home, and resumes via JSONL path.
    """
    monkeypatch.setattr("agentic_venv.venv_store.sys.platform", "darwin")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cred_f = hermetic_env["claude_dir"] / ".credentials.json"
    if cred_f.exists():
        cred_f.unlink()

    repo = _init_git_repo(tmp_path / "kc_repo")
    mock_claude = hermetic_env["mock_bin"] / "claude"
    mock_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys, uuid\n"
        "assert 'CLAUDE_CONFIG_DIR' not in os.environ, 'CLAUDE_CONFIG_DIR must not break macOS Keychain'\n"
        "assert '--strict-mcp-config' in sys.argv\n"
        "argv = sys.argv[1:]\n"
        "cwd = os.path.realpath(os.getcwd())\n"
        "slug = ''.join(c if c.isalnum() else '-' for c in cwd)\n"
        "if '--session-id' in argv:\n"
        "    sid = argv[argv.index('--session-id') + 1]\n"
        "    jf = pathlib.Path.home() / '.claude' / 'projects' / slug / f'{sid}.jsonl'\n"
        "    jf.parent.mkdir(parents=True, exist_ok=True)\n"
        "    u1, a1 = str(uuid.uuid4()), str(uuid.uuid4())\n"
        "    jf.write_text(\n"
        "        json.dumps({'parentUuid': None, 'isSidechain': False, 'cwd': cwd, 'sessionId': sid, 'type': 'user', 'message': {'role': 'user', 'content': 'Turn0'}, 'uuid': u1}) + '\\n' +\n"
        "        json.dumps({'parentUuid': u1, 'isSidechain': False, 'cwd': cwd, 'sessionId': sid, 'type': 'assistant', 'message': {'id': 'm1', 'role': 'assistant', 'content': [{'type': 'text', 'text': 'Ack0'}]}, 'uuid': a1}) + '\\n'\n"
        "    )\n"
        "elif '--resume' in argv:\n"
        "    res = pathlib.Path(argv[argv.index('--resume') + 1])\n"
        "    assert res.is_file() and 'vendor_home/claude' in res.as_posix()\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    mock_claude.chmod(0o755)

    store = VenvStore()
    v_dir, _ = store.create_venv("kc-claude", vendor="claude", workdir=str(repo))
    assert store.run_venv("kc-claude", headless_prompt="Turn0") == 0

    _, meta1 = store.load_venv(v_dir)
    assert meta1.synced_turn_count == 1
    assert store._find_claude_ledger_path(v_dir, meta1.pinned_session_id) is not None
    # Host ~/.claude/projects/<slug> cleaned up after relocation!
    host_slug = Path.home() / ".claude" / "projects" / encode_claude_project_slug(str(repo))
    assert not host_slug.exists()

    # Turn 1 resumes directly from vendor_home JSONL file path!
    assert store.run_venv("kc-claude", headless_prompt="Turn1") == 0


def test_run_venv_zero_disk_mutation_during_execution_all_three_vendors(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    """Prove 0% disk change in <workdir> before, DURING, and after run_venv across claude, codex, and agy."""
    gemini_dir = hermetic_env["gemini_dir"]
    repo = _init_git_repo(tmp_path / "zero_disk_repo")
    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text("# Sentinel exclude\n*.orig\n", encoding="utf-8")
    pre_exclude = exclude_file.read_text(encoding="utf-8")
    pre_digest = _tree_digest(repo)

    sha = "9" * 64
    sk_src = tmp_path / "seed_skills" / "zero-skill"
    sk_src.mkdir(parents=True)
    (sk_src / "SKILL.md").write_text(
        "---\nname: zero-skill\ndescription: Zero disk skill\n---\nFollow zero-disk workflow.\n",
        encoding="utf-8",
    )
    (sk_src / "helper.py").write_text("print('helper')\n", encoding="utf-8")

    seed_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000999",
        src_roots=_make_roots(repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo / "CLAUDE.md"),
                body_markdown="# Zero Disk Rule\nNever touch repo config files.\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        skills=[
            SkillItem(
                name="zero-skill",
                scope="workspace",
                source_dir=str(sk_src),
                description="Zero disk skill",
                body_markdown="Follow zero-disk workflow.\n",
                sha256=sha,
            )
        ],
        subagents=[
            SubagentItem(
                name="zero-auditor",
                scope="workspace",
                description="Audits zero-disk invariants",
                body_markdown="Verify clean git porcelain.\n",
                sha256=sha,
            )
        ],
        mcp_servers=[
            MCPServerItem(
                name="zero_mcp",
                scope="workspace",
                transport="stdio",
                command="npx",
                args=["-y", "zero-mcp"],
                sha256=sha,
            )
        ],
        hooks=[
            HookItem(
                event="PreToolUse",
                handler_type="command",
                matcher="Bash",
                command="echo hook-guard",
                sha256="8" * 64,
            )
        ],
        permissions=PermissionProfile(
            tier=2,
            rules=[PermissionRule(decision="allow", kind="command", target_expr="pytest *")],
        ),
    )

    store = VenvStore(home=tmp_path / "zero_store")

    def _assert_workdir_pristine() -> None:
        porcelain = git_run(repo, "status", "--porcelain=v2", "--ignored")
        assert porcelain == ""
        assert exclude_file.read_text(encoding="utf-8") == pre_exclude
        assert _tree_digest(repo) == pre_digest
        for forbidden in (".agents", ".claude", ".codex", ".agentic_venv", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"):
            assert not (repo / forbidden).exists()

    # --- 1. Claude zero-disk compilation & execution ---
    cl_dir, cl_meta = store.create_venv(
        "zd-claude",
        vendor="claude",
        workdir=str(repo),
        seed_harness=seed_harness,
        seed_content=_seed_two_turns(repo),
    )
    _assert_workdir_pristine()
    assert cl_meta.overlay_mounted is False

    cl_home = cl_dir / "vendor_home" / "claude"
    cl_plugin = cl_dir / "vendor_home" / "claude-plugin"
    cl_overlay = cl_dir / "workspace_staging" / "overlay"
    assert (cl_home / "skills" / "zero-skill" / "SKILL.md").is_file()
    assert (cl_home / "skills" / "zero-skill" / "helper.py").is_file()
    assert (cl_home / "agents" / "zero-auditor.md").is_file()
    assert json.loads((cl_plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")) == {
        "name": "av",
        "version": "0.2.0",
        "description": "agentic-venv session bundle",
    }
    assert (cl_plugin / "skills" / "zero-skill" / "SKILL.md").is_file()
    assert (cl_plugin / "skills" / "zero-skill" / "helper.py").is_file()
    assert (cl_plugin / "agents" / "zero-auditor.md").is_file()

    seen_cl_argv: list[str] = []

    def _cl_zd_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        _assert_workdir_pristine()
        assert cwd == str(repo)
        assert env["CLAUDE_CONFIG_DIR"] == str(cl_home)
        seen_cl_argv.extend(argv)
        return 0

    # Invoke via shim-style extra_args=['-p', 'hi'] (headless_prompt=None) to verify zero -p duplication & no untrusted --add-dir
    assert store.run_venv("zd-claude", extra_args=["-p", "hi from shim"], runner_fn=_cl_zd_runner) == 0
    _assert_workdir_pristine()
    assert "--plugin-dir" in seen_cl_argv
    assert seen_cl_argv[seen_cl_argv.index("--plugin-dir") + 1] == str(cl_plugin)
    assert "--add-dir" not in seen_cl_argv
    assert "--append-system-prompt-file" in seen_cl_argv
    sp_file = Path(seen_cl_argv[seen_cl_argv.index("--append-system-prompt-file") + 1])
    assert sp_file == cl_home / "system-prompt.md"
    assert sp_file.is_file()
    assert seen_cl_argv.count("-p") == 1
    assert seen_cl_argv[seen_cl_argv.index("-p") + 1] == "hi from shim"
    assert seen_cl_argv.index("--append-system-prompt-file") < seen_cl_argv.index("-p")

    # --- 2. Codex zero-disk compilation & execution ---
    cx_dir, cx_meta = store.create_venv(
        "zd-codex",
        vendor="codex",
        workdir=str(repo),
        seed_harness=seed_harness,
        seed_content=_seed_two_turns(repo),
    )
    _assert_workdir_pristine()
    assert cx_meta.overlay_mounted is False

    cx_home = cx_dir / "vendor_home" / "codex"
    cx_overlay = cx_dir / "workspace_staging" / "overlay"
    assert (cx_home / "AGENTS.md").is_file()
    assert "Zero Disk Rule" in (cx_home / "AGENTS.md").read_text(encoding="utf-8")
    assert (cx_home / "skills" / "zero-skill" / "SKILL.md").is_file()
    assert (cx_home / "skills" / "zero-skill" / "helper.py").is_file()
    assert (cx_home / "skills" / "agent-zero-auditor" / "SKILL.md").is_file()
    assert any((cx_home / "rules").glob("*.rules"))
    assert (cx_home / "hooks.json").is_file()
    assert not any(p.is_file() for p in cx_overlay.rglob("*"))

    seen_cx_argv: list[str] = []

    def _cx_zd_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        _assert_workdir_pristine()
        assert cwd == str(repo)
        assert env["CODEX_HOME"] == str(cx_home)
        seen_cx_argv.extend(argv)
        return 0

    assert store.run_venv("zd-codex", headless_prompt="verify codex", runner_fn=_cx_zd_runner) == 0
    _assert_workdir_pristine()
    cx_h_synced, _ = store.sync_from_live_venv(cx_dir)
    # Pre-compiled skills and converted subagent skill in CODEX_HOME/skills MUST NOT duplicate as new skills!
    assert [s.name for s in cx_h_synced.skills] == ["zero-skill"]

    # --- 3. Agy zero-disk compilation, capsule bootstrap, resynthesize, & overlay skill sync ---
    ag_dir, ag_meta = store.create_venv(
        "zd-agy",
        vendor="agy",
        workdir=str(repo),
        seed_harness=seed_harness,
        seed_content=_seed_two_turns(repo),
    )
    _assert_workdir_pristine()
    assert ag_meta.overlay_mounted is False

    ag_overlay = ag_dir / "workspace_staging" / "overlay"
    cap_in_ov = ag_overlay / ".agentic_venv" / "capsule.md"
    assert cap_in_ov.is_file()
    assert (ag_overlay / ".agents" / "skills" / "zero-skill" / "SKILL.md").is_file()
    assert (ag_overlay / ".agents" / "agents" / "zero-auditor.md").is_file()

    # Resynthesize session keeps capsule inside overlay without touching repo!
    store.resynthesize_session(ag_dir, _seed_two_turns(repo))
    _assert_workdir_pristine()
    assert cap_in_ov.is_file()

    # Check shim-style extra_args=['-p', 'agy shim prompt'] prepends capsule path cleanly before session is pinned
    shim_ag_argv: list[str] = []

    def _ag_shim_probe(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        _assert_workdir_pristine()
        shim_ag_argv.extend(argv)
        return 0

    assert store.run_venv("zd-agy", extra_args=["-p", "agy shim prompt"], runner_fn=_ag_shim_probe) == 0
    assert shim_ag_argv.count("-p") == 1
    assert "-i" not in shim_ag_argv
    assert (
        shim_ag_argv[shim_ag_argv.index("-p") + 1]
        == f"Read {cap_in_ov} to restore prior session context, then answer:\n\nagy shim prompt"
    )

    conv_id = "conv-zd-agy-001"
    seen_ag_argv: list[str] = []

    def _ag_zd_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        del env
        _assert_workdir_pristine()
        seen_ag_argv.extend(argv)
        prompt_sent = argv[argv.index("-p") + 1]
        app_data = gemini_dir / "antigravity-cli"
        logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "transcript_full.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-13T10:00:00Z",
                    "content": f"<USER_REQUEST>\n{prompt_sent}\n</USER_REQUEST>",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-13T10:00:05Z",
                    "content": "Completed zero-disk Agy turn.",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        db_p = gemini_dir / "config" / "conversation_summaries.db"
        db_p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_p))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, status TEXT, not_fully_idle INT, "
            "last_modified_time TEXT, workspace_uris TEXT, app_data_dir TEXT, parent_conversation_id TEXT, killed INT)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, 'IDLE', 0, '2026-12-13T10:00:05Z', ?, ?, '', 0)",
            (conv_id, "ZD Agy", "Real user question", json.dumps([f"file://{cwd}"]), str(app_data)),
        )
        conn.commit()
        conn.close()

        # Simulate agent creating a brand-new skill inside overlay/.agents/skills during session
        new_ov_sk = ag_overlay / ".agents" / "skills" / "overlay-live-skill"
        new_ov_sk.mkdir(parents=True, exist_ok=True)
        (new_ov_sk / "SKILL.md").write_text(
            "---\nname: overlay-live-skill\ndescription: Created in overlay\n---\nLive overlay body.\n",
            encoding="utf-8",
        )
        return 0

    assert store.run_venv("zd-agy", headless_prompt="Real user question", runner_fn=_ag_zd_runner) == 0
    _assert_workdir_pristine()
    assert "--add-dir" in seen_ag_argv
    assert seen_ag_argv[seen_ag_argv.index("--add-dir") + 1] == str(ag_overlay)
    assert "--settings" in seen_ag_argv

    ag_h_post, ag_c_post = store.sync_from_live_venv(ag_dir)
    assert [t.user_text for t in ag_c_post.turns] == [
        "Ancestor Turn 0: inspect repo",
        "Ancestor Turn 1: plan module",
        "Real user question",
    ]
    assert {s.name for s in ag_h_post.skills} == {"zero-skill", "overlay-live-skill"}


def test_run_venv_respects_resolved_executable_and_env_overrides(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    """Verify resolved_executable sets argv[0] and env_overrides updates both child_env and live env_patch."""
    del hermetic_env
    repo = _init_git_repo(tmp_path / "exec_override_repo")
    store = VenvStore(home=tmp_path / "exec_override_store")
    orig_env_path = os.environ.get("PATH", "")

    for vendor in ("claude", "codex", "agy"):
        store.create_venv(f"ov-{vendor}", vendor=vendor, workdir=str(repo))
        fake_bin = f"/opt/real-host/bin/{vendor}"
        clean_path = "/opt/real-host/bin:/usr/bin:/bin"
        captured: dict[str, Any] = {}

        def _probe_3arg(argv: list[str], cwd: str, env: dict[str, str]) -> int:
            captured["argv0"] = argv[0]
            captured["cwd"] = cwd
            captured["child_path"] = env["PATH"]
            captured["child_custom"] = env.get("AV_SHIM_CLEAN")
            captured["live_os_path"] = os.environ.get("PATH")
            captured["live_os_custom"] = os.environ.get("AV_SHIM_CLEAN")
            return 0

        rc = store.run_venv(
            f"ov-{vendor}",
            headless_prompt="ping",
            runner_fn=_probe_3arg,
            resolved_executable=fake_bin,
            env_overrides={"PATH": clean_path, "AV_SHIM_CLEAN": "yes"},
        )
        assert rc == 0
        assert captured["argv0"] == fake_bin
        assert captured["cwd"] == str(repo)
        assert captured["child_path"] == clean_path
        assert captured["child_custom"] == "yes"
        assert captured["live_os_path"] == clean_path
        assert captured["live_os_custom"] == "yes"
        # Restored after run_venv exits
        assert os.environ.get("PATH") == orig_env_path
        assert "AV_SHIM_CLEAN" not in os.environ


def test_zero_disk_rewrites_agy_paginated_skill_and_codex_glob_rules(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    """Verify Agy >25 KB paginated skills point to overlay/.agents and Codex glob rules point to vendor_home/.port_session."""
    import re

    del hermetic_env
    repo = _init_git_repo(tmp_path / "zero_disk_rewrite_repo")
    pre_repo_digest = _tree_digest(repo)
    store = VenvStore(home=tmp_path / "rewrite_store")
    sha = "b" * 64

    # (a) >25 KB SkillItem compiled into an `agy` venv
    sec1 = "# Part One\n\n" + ("Step detail alpha. " * 950) + "\n\n"
    sec2 = "## Extended Workflow Section\n\n" + ("Step detail omega. " * 600) + "\n"
    big_body = sec1 + sec2
    assert len(big_body.encode("utf-8")) > 25_000

    agy_bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000051",
        src_roots=_make_roots(repo),
        skills=[
            SkillItem(
                name="big-paginated-skill",
                scope="workspace",
                source_dir="",
                description="Large paginated skill",
                body_markdown=big_body,
                sha256=sha,
            )
        ],
    )
    agy_dir, _ = store.create_venv("agy-paginated", vendor="agy", workdir=str(repo), seed_harness=agy_bundle)
    assert _tree_digest(repo) == pre_repo_digest
    assert not (repo / ".agents").exists()

    overlay_root = agy_dir / "workspace_staging" / "overlay"
    sk_md_path = overlay_root / ".agents" / "skills" / "big-paginated-skill" / "SKILL.md"
    ext_ref_path = overlay_root / ".agents" / "skills" / "big-paginated-skill" / "references" / "extended-instructions.md"
    assert sk_md_path.is_file()
    assert ext_ref_path.is_file()

    sk_md_text = sk_md_path.read_text(encoding="utf-8")
    assert str(ext_ref_path) in sk_md_text
    assert f"{repo}/.agents" not in sk_md_text
    assert "_build_wt" not in sk_md_text

    # (b) Glob-scoped RuleItem (plus session artifact memory) compiled into a `codex` venv
    codex_bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000052",
        src_roots=_make_roots(repo),
        rules=[
            RuleItem(
                logical_name=".claude/rules/api-routes.md",
                source_abs_path=str(repo / ".claude" / "rules" / "api-routes.md"),
                body_markdown="Validate request schemas on every API route.\n",
                sha256=sha,
                globs=["src/**/*.py"],
                trigger="glob",
                source_scope="modular",
            )
        ],
        memories=[
            MemoryItem(
                logical_name="walkthrough.md",
                content="Session walkthrough notes.\n",
                sha256=sha,
                kind="walkthrough",
                scope="session",
            )
        ],
    )
    codex_dir, _ = store.create_venv("codex-glob", vendor="codex", workdir=str(repo), seed_harness=codex_bundle)
    assert _tree_digest(repo) == pre_repo_digest
    assert not (repo / ".port_session").exists()

    codex_home = codex_dir / "vendor_home" / "codex"
    ps_token_re = re.compile(r"[^\s`\"'()]*\.port_session/av-[0-9a-f]+/[^\s`\"')]+")
    found_ps_refs: list[str] = []
    for fp in codex_home.rglob("*"):
        if fp.is_file() and not fp.is_symlink() and fp.suffix in (".toml", ".md", ".json"):
            txt = fp.read_text(encoding="utf-8")
            found_ps_refs.extend(ps_token_re.findall(txt))

    assert len(found_ps_refs) >= 2, f"Expected rewritten .port_session refs in {codex_home}, got {found_ps_refs}"
    expected_prefix = f"{codex_home}/.port_session/"
    for ref in found_ps_refs:
        assert ref.startswith(expected_prefix), f"Unrewritten or doubled .port_session path: {ref}"
        assert Path(ref).is_file(), f"Referenced .port_session target missing on disk: {ref}"


