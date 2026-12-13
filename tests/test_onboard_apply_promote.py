"""TDD test suite for Task 4: Onboarding (`import`/`switch`), `apply`/`rollback`, & `promote`/`unpromote`."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import typing
import uuid
from pathlib import Path

import pytest

from conftest import git_run
from agentic_venv.archive import read_avenv_archive, write_avenv_archive
from agentic_venv.git_ops import compute_porcelain_v2_digest
from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    ExitCode,
    GitRoots,
    HookItem,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    InactiveItemRecord,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    PromotionJournal,
    RuleItem,
    SessionIR,
    SkillItem,
    SubagentItem,
    TaskChecklistItem,
)
from agentic_venv.selectors import HARNESS_PARTS
from agentic_venv.onboard import (
    apply_avenv_into_venv,
    import_avenv,
    rollback_venv_apply,
    switch_venv,
)
from agentic_venv.promote import (
    PROTECTED_USER_GEMINI_PATHS,
    promote_source,
    unpromote,
)
from agentic_venv.utils.paths import canonical_path, get_agentic_venv_home
from agentic_venv.venv_store import VenvStore


def _tree_digest(root: Path) -> dict[str, str]:
    """Snapshot relative path -> sha256 + mode across a directory tree for byte-for-byte assertions."""
    if not os.path.lexists(root):
        return {}
    if root.is_file() or os.path.islink(root):
        if os.path.islink(root):
            return {"link:.": os.readlink(root)}
        mode = oct(stat.S_IMODE(root.stat().st_mode))
        return {"file:.": f"{hashlib.sha256(root.read_bytes()).hexdigest()}:{mode}"}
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
                mode = oct(stat.S_IMODE(fp.stat().st_mode))
                snap[f"file:{rel_f}"] = f"{hashlib.sha256(fp.read_bytes()).hexdigest()}:{mode}"
    return snap


def _init_git_repo_with_bare_origin(tmp_path: Path, name: str) -> tuple[Path, Path]:
    bare_origin = tmp_path / f"{name}_origin.git"
    bare_origin.mkdir(parents=True, exist_ok=True)
    git_run(bare_origin, "init", "--bare", "-b", "main")

    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init", "-b", "main")
    (repo / "README.md").write_text("# Agentic Venv Project\n", encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "service.py").write_text("def serve() -> str:\n    return 'v1'\n", encoding="utf-8")
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "initial commit")
    git_run(repo, "remote", "add", "origin", str(bare_origin))
    git_run(repo, "push", "-u", "origin", "main")
    return Path(canonical_path(repo)), Path(canonical_path(bare_origin))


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


def _seed_two_turns(cwd: Path) -> SessionIR:
    return SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="00000000-0000-4000-8000-000000000101",
        source_cwd_realpath=canonical_path(cwd),
        title="Onboarding & Return-to-Origin Session",
        tasks=[TaskChecklistItem(item_id="1", subject="Design onboarding", status="completed")],
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-12T12:00:00Z",
                user_kind="human",
                user_text="Turn 0: inspect service.py",
                steps=[
                    IRAssistantStep(
                        text="Read service.py.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_01onboard000001",
                                tool_name="Read",
                                arguments={"file_path": "src/service.py"},
                                output_text="def serve() -> str:\n    return 'v1'\n",
                                status="ok",
                            )
                        ],
                    )
                ],
            ),
            IRTurn(
                turn_index=1,
                timestamp="2026-12-12T12:05:00Z",
                user_kind="human",
                user_text="Turn 1: prepare feature branch",
                steps=[IRAssistantStep(text="Prepared dirty state for handoff.")],
            ),
        ],
    )


def test_import_avenv_machine_b_clone_into_unmapped_modes_and_set_me_onboarding(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    repo_a, _ = _init_git_repo_with_bare_origin(tmp_path, "machine_a_repo")

    # Add an unpushed commit + staged edit + unstaged edit + untracked file + .env.local secret on Machine A
    git_run(repo_a, "checkout", "-b", "feat/onboard")
    (repo_a / "src" / "committed_unpushed.py").write_text("UNPUSHED = True\n", encoding="utf-8")
    git_run(repo_a, "add", "src/committed_unpushed.py")
    git_run(repo_a, "commit", "-m", "unpushed feature commit")

    (repo_a / "README.md").write_text("# Agentic Venv Project\nStaged docs line.\n", encoding="utf-8")
    git_run(repo_a, "add", "README.md")
    (repo_a / "src" / "service.py").write_text("def serve() -> str:\n    return 'v2-unstaged'\n", encoding="utf-8")
    (repo_a / "notes_untracked.txt").write_text("untracked scratch\n", encoding="utf-8")
    (repo_a / ".gitignore").write_text(".env*\n", encoding="utf-8")
    git_run(repo_a, "add", ".gitignore")
    (repo_a / ".env.local").write_text(
        "API_SECRET=sk-ant-api03-MACHINEASECRET1234567890XYZ\nSERVICE_PORT=8080\n",
        encoding="utf-8",
    )

    sha = "a" * 64
    sk_src = tmp_path / "skill_src" / "deploy-helper"
    sk_src.mkdir(parents=True)
    (sk_src / "SKILL.md").write_text("---\nname: deploy-helper\ndescription: Deploy\n---\nDeploy steps\n", encoding="utf-8")
    (sk_src / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    seed_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000101",
        src_roots=_make_roots(repo_a),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo_a / "CLAUDE.md"),
                body_markdown="# Strict TDD Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        skills=[
            SkillItem(
                name="deploy-helper",
                scope="workspace",
                source_dir=str(sk_src),
                description="Deploy",
                body_markdown="Deploy steps\n",
                sha256=sha,
            )
        ],
        mcp_servers=[
            MCPServerItem(
                name="missing_bin_mcp",
                scope="workspace",
                transport="stdio",
                command="missing-custom-mcp-binary-xyz",
                args=["--serve"],
                sha256=sha,
            ),
            MCPServerItem(
                name="realtime_ws",
                scope="workspace",
                transport="ws",
                url="wss://ws.example.com/mcp",
                sha256=sha,
            ),
        ],
        hooks=[
            HookItem(event="Notification", handler_type="command", command="echo ding", sha256="b" * 64),
        ],
    )

    store_a = VenvStore(home=tmp_path / "store_a")
    store_a.create_venv(
        "origin-claude",
        vendor="claude",
        workdir=str(repo_a),
        seed_harness=seed_harness,
        seed_content=_seed_two_turns(repo_a),
    )
    bundle_avenv = tmp_path / "handoff.avenv"
    manifest = store_a.export_venv("origin-claude", bundle_avenv)
    assert "missing-custom-mcp-binary-xyz" in manifest.required_binaries
    assert "API_SECRET" in manifest.required_env_vars
    expected_porcelain = compute_porcelain_v2_digest(str(repo_a))

    store_b = VenvStore(home=tmp_path / "store_b")

    # 1. on_unmapped="fail" -> raises ERR_UNMAPPED_CAPABILITY (exit 2) and rolls back clone_into dir!
    clone_fail_dir = tmp_path / "machine_b_fail"
    with pytest.raises(AgenticVenvError) as exc_fail:
        import_avenv(
            store=store_b,
            avenv_path=bundle_avenv,
            name="b-codex-fail",
            to_vendor="codex",
            clone_into=str(clone_fail_dir),
            on_unmapped="fail",
        )
    assert exc_fail.value.code == "ERR_UNMAPPED_CAPABILITY"
    assert exc_fail.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert not clone_fail_dir.exists()
    assert store_b.list_venvs() == []

    # 2. on_unmapped="ask" -> abort ("a") raises ERR_UNMAPPED_CAPABILITY (exit 2) & cleans up clone_into!
    clone_abort_dir = tmp_path / "machine_b_abort"
    seen_prompts_abort: list[str] = []
    with pytest.raises(AgenticVenvError) as exc_abort:
        import_avenv(
            store=store_b,
            avenv_path=bundle_avenv,
            name="b-codex-abort",
            to_vendor="codex",
            clone_into=str(clone_abort_dir),
            on_unmapped="ask",
            prompt_fn=lambda p: (seen_prompts_abort.append(p), "a")[1],
        )
    assert exc_abort.value.code == "ERR_UNMAPPED_CAPABILITY"
    assert exc_abort.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert len(seen_prompts_abort) == 1
    assert not clone_abort_dir.exists()

    # 3. install_missing="ask" -> abort on missing binary raises ERR_MISSING_PREREQUISITE (exit 2) & cleans up!
    clone_prereq_abort = tmp_path / "machine_b_prereq_abort"
    with pytest.raises(AgenticVenvError) as exc_prereq:
        import_avenv(
            store=store_b,
            avenv_path=bundle_avenv,
            name="b-codex-prereq-abort",
            to_vendor="codex",
            clone_into=str(clone_prereq_abort),
            on_unmapped="skip",
            install_missing="ask",
            prompt_fn=lambda _p: "abort",
        )
    assert exc_prereq.value.code == "ERR_MISSING_PREREQUISITE"
    assert exc_prereq.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert not clone_prereq_abort.exists()

    # 4. Interactive ask + getpass_fn populates <SET_ME> in .env.local (0600) + skip unmapped -> succeeds!
    clone_ask_dir = tmp_path / "machine_b_ask_ok"
    ask_prompts: list[str] = []
    secret_prompts: list[str] = []

    def _ask_prompt(prompt: str) -> str:
        ask_prompts.append(prompt)
        if "[c]ontinue" in prompt:
            return "c"
        return "s"

    def _getpass_prompt(prompt: str) -> str:
        secret_prompts.append(prompt)
        return "sk-ant-api03-MACHINEBSECRET987654321"

    ask_venv_dir, ask_meta = import_avenv(
        store=store_b,
        avenv_path=bundle_avenv,
        name="b-codex-ask",
        to_vendor="codex",
        clone_into=str(clone_ask_dir),
        on_unmapped="ask",
        install_missing="ask",
        prompt_fn=_ask_prompt,
        getpass_fn=_getpass_prompt,
    )
    assert ask_meta.vendor == "codex"
    assert secret_prompts == ["Enter value for .env.local:API_SECRET (leave blank to keep <SET_ME>): "]
    env_local_b = clone_ask_dir / ".env.local"
    assert env_local_b.is_file()
    assert stat.S_IMODE(env_local_b.stat().st_mode) == 0o600
    assert env_local_b.read_text(encoding="utf-8") == (
        "API_SECRET=sk-ant-api03-MACHINEBSECRET987654321\nSERVICE_PORT=8080\n"
    )
    assert compute_porcelain_v2_digest(str(clone_ask_dir)) == expected_porcelain
    assert (clone_ask_dir / "src" / "committed_unpushed.py").read_text(encoding="utf-8") == "UNPUSHED = True\n"
    assert (clone_ask_dir / "notes_untracked.txt").read_text(encoding="utf-8") == "untracked scratch\n"
    assert len(ask_meta.lineage) == len(manifest.lineage) + 1
    assert ask_meta.lineage[-1].hop_index == len(manifest.lineage)
    assert ask_meta.lineage[-1].vendor == "codex"
    assert ask_meta.lineage[-1].venv_name == "b-codex-ask"
    assert ask_meta.seeded_turn_count == 2

    # 5. on_unmapped="skip" -> records inactive_items in venv.json while keeping them in ir/harness_ir.json!
    clone_skip_dir = tmp_path / "machine_b_skip_ok"
    skip_venv_dir, skip_meta = import_avenv(
        store=store_b,
        avenv_path=bundle_avenv,
        name="b-agy-skip",
        to_vendor="agy",
        clone_into=str(clone_skip_dir),
        on_unmapped="skip",
        install_missing="skip",
    )
    inact_names = {i.logical_name for i in skip_meta.inactive_items}
    assert "realtime_ws" in inact_names
    assert any("Notification" in n for n in inact_names)
    skip_h = EnvironmentBundle.model_validate_json((skip_venv_dir / "ir" / "harness_ir.json").read_text())
    assert {m.name for m in skip_h.mcp_servers} == {"missing_bin_mcp", "realtime_ws"}
    assert len(skip_h.hooks) == 1
    assert "API_SECRET=<SET_ME>" in (clone_skip_dir / ".env.local").read_text(encoding="utf-8")


def test_switch_venv_same_machine_copies_env_secrets_0600_and_respects_no_copy_flag(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    repo, _ = _init_git_repo_with_bare_origin(tmp_path, "switch_repo")
    (repo / ".gitignore").write_text(".env*\n", encoding="utf-8")
    git_run(repo, "add", ".gitignore")
    git_run(repo, "commit", "-m", "ignore dotenv")
    (repo / ".env.local").write_text("STRIPE_SECRET=sk-ant-api03-LOCALDEVSECRET55555\nDEBUG=1\n", encoding="utf-8")
    os.chmod(repo / ".env.local", 0o600)

    sha = "c" * 64
    seed_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000202",
        src_roots=_make_roots(repo),
        mcp_servers=[
            MCPServerItem(name="ws_only", scope="workspace", transport="ws", url="wss://x.example/mcp", sha256=sha)
        ],
    )
    store = VenvStore(home=tmp_path / "switch_store")
    store.create_venv(
        "src-claude",
        vendor="claude",
        workdir=str(repo),
        seed_harness=seed_harness,
        seed_content=_seed_two_turns(repo),
    )

    # 1. copy_env_secrets=True (default) copies local .env.local secret at 0600 into new worktree!
    sw_dir, sw_meta = switch_venv(
        store=store,
        source_ref="src-claude",
        to_vendor="codex",
        target_name="dst-codex-secrets",
        new_worktree=True,
        copy_env_secrets=True,
        on_unmapped="skip",
    )
    assert sw_meta.worktree_managed is True
    assert Path(sw_meta.workdir_realpath) != repo
    dst_env = Path(sw_meta.workdir_realpath) / ".env.local"
    assert dst_env.is_file()
    assert stat.S_IMODE(dst_env.stat().st_mode) == 0o600
    assert dst_env.read_text(encoding="utf-8") == "STRIPE_SECRET=sk-ant-api03-LOCALDEVSECRET55555\nDEBUG=1\n"
    assert sw_meta.seeded_turn_count == 2
    assert [h.vendor for h in sw_meta.lineage] == ["claude", "codex"]
    sw_h = EnvironmentBundle.model_validate_json((sw_dir / "ir" / "harness_ir.json").read_text())
    assert [m.name for m in sw_h.mcp_servers] == ["ws_only"]

    # 2. copy_env_secrets=False writes <SET_ME> scrubbed template at 0600 without leaking plaintext secret!
    _, sw_no_sec_meta = switch_venv(
        store=store,
        source_ref="src-claude",
        to_vendor="agy",
        target_name="dst-agy-nosecrets",
        new_worktree=True,
        copy_env_secrets=False,
        on_unmapped="skip",
    )
    no_sec_env = Path(sw_no_sec_meta.workdir_realpath) / ".env.local"
    assert no_sec_env.is_file()
    assert stat.S_IMODE(no_sec_env.stat().st_mode) == 0o600
    assert "STRIPE_SECRET=<SET_ME>" in no_sec_env.read_text(encoding="utf-8")
    assert "LOCALDEVSECRET55555" not in no_sec_env.read_text(encoding="utf-8")


def test_apply_avenv_into_venv_divergence_checks_return_to_origin_and_byte_exact_rollback(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    gemini_dir = hermetic_env["gemini_dir"]
    origin_repo, _ = _init_git_repo_with_bare_origin(tmp_path, "origin_repo")
    (origin_repo / ".gitignore").write_text(".env*\n", encoding="utf-8")
    git_run(origin_repo, "add", ".gitignore")
    git_run(origin_repo, "commit", "-m", "ignore dotenv")

    local_env_content = "API_SECRET=sk-ant-api03-CLAUDEORIGINLOCALKEY777\nPORT=4000\n"
    (origin_repo / ".env.local").write_text(local_env_content, encoding="utf-8")
    os.chmod(origin_repo / ".env.local", 0o600)
    (origin_repo / "pre_apply_note.txt").write_text("before agy hop\n", encoding="utf-8")

    sha = "d" * 64
    claude_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000303",
        src_roots=_make_roots(origin_repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(origin_repo / "CLAUDE.md"),
                body_markdown="# Origin Claude Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        mcp_servers=[
            MCPServerItem(
                name="claude_proprietary_ws",
                scope="workspace",
                transport="ws",
                url="wss://claude-only.example.com/mcp",
                sha256=sha,
            )
        ],
        hooks=[
            HookItem(event="Notification", handler_type="command", command="echo notify-claude", sha256="e" * 64),
            HookItem(
                event="PreToolUse",
                handler_type="prompt",
                matcher="Bash",
                prompt="Ensure command is safe",
                sha256="f" * 64,
            ),
        ],
        memories=[
            MemoryItem(
                logical_name="MEMORY.md",
                content="# Origin Project Memory\nKeep architecture clean.\n",
                sha256=sha,
                kind="auto_index",
                scope="repo_shared",
            )
        ],
    )

    store = VenvStore(home=tmp_path / "apply_store")
    cl_dir, cl_meta_init = store.create_venv(
        "venv-claude",
        vendor="claude",
        workdir=str(origin_repo),
        seed_harness=claude_harness,
        seed_content=_seed_two_turns(origin_repo),
    )

    # Export venv-claude -> import into venv-agy on a separate Machine B checkout, run Turn 2 + git commit + edits
    to_agy_avenv = tmp_path / "claude_to_agy.avenv"
    store.export_venv("venv-claude", to_agy_avenv)

    agy_repo_dir = tmp_path / "agy_checkout"
    import_avenv(
        store=store,
        avenv_path=to_agy_avenv,
        name="venv-agy",
        to_vendor="agy",
        clone_into=str(agy_repo_dir),
        on_unmapped="skip",
    )

    conv_id = "conv-agy-delta-001"

    def _run_agy_delta(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        del argv, env
        wt = Path(cwd)
        # Make a new commit + staged edit + unstaged edit + new untracked file + new .env key in agy checkout
        (wt / "src" / "agy_feature.py").write_text("def agy_added() -> int:\n    return 200\n", encoding="utf-8")
        git_run(wt, "add", "src/agy_feature.py")
        git_run(wt, "commit", "-m", "agy committed feature")

        (wt / "README.md").write_text("# Agentic Venv Project\nUpdated by Agy.\n", encoding="utf-8")
        git_run(wt, "add", "README.md")
        (wt / "src" / "service.py").write_text("def serve() -> str:\n    return 'v3-from-agy'\n", encoding="utf-8")
        if (wt / "pre_apply_note.txt").exists():
            (wt / "pre_apply_note.txt").unlink()
        (wt / "agy_untracked.md").write_text("# Agy Notes\n", encoding="utf-8")
        (wt / ".env.local").write_text(
            "API_SECRET=<SET_ME>\nPORT=4000\nNEW_PUBLIC_FLAG=enabled\n",
            encoding="utf-8",
        )

        app_data = gemini_dir / "antigravity-cli"
        logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "transcript_full.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-12T12:20:00Z",
                    "content": "<USER_REQUEST>\nTurn 2 in Agy: implement agy_feature.py\n</USER_REQUEST>",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-12T12:20:10Z",
                    "content": "Implemented agy_feature.py and updated service.py.",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (app_data / "brain" / conv_id / "task.md").write_text(
            "- [x] Design onboarding\n- [x] Implement agy_feature.py\n",
            encoding="utf-8",
        )
        (app_data / "brain" / conv_id / "walkthrough.md").write_text(
            "# Agy Session Walkthrough\nAdded agy_feature.py.\n",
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
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 0)",
            (
                conv_id,
                "Agy Delta",
                "Turn 2 in Agy",
                "IDLE",
                0,
                "2026-12-12T12:20:10Z",
                json.dumps([f"file://{cwd}"]),
                str(app_data),
            ),
        )
        conn.commit()
        conn.close()
        return 0

    assert store.run_venv("venv-agy", runner_fn=_run_agy_delta) == 0
    agy_delta_avenv = tmp_path / "agy_delta.avenv"
    store.export_venv("venv-agy", agy_delta_avenv, mode="content")

    # --- A. Clean return-to-origin apply into venv-claude + byte-exact rollback_venv_apply ---
    pre_origin_repo_snap = _tree_digest(origin_repo)
    pre_cl_ir_snap = _tree_digest(cl_dir / "ir")
    pre_cl_vh_snap = _tree_digest(cl_dir / "vendor_home")
    pre_cl_meta_raw = (cl_dir / "venv.json").read_bytes()
    pre_session_id = cl_meta_init.pinned_session_id
    assert pre_session_id is not None

    applied_meta = apply_avenv_into_venv(store, agy_delta_avenv, "venv-claude")
    assert applied_meta.pinned_session_id is not None
    assert applied_meta.pinned_session_id != pre_session_id
    assert uuid.UUID(applied_meta.pinned_session_id).version == 4
    assert applied_meta.seeded_turn_count == 3
    assert applied_meta.synced_turn_count == 3

    # Original Claude proprietary MCP & hooks preserved 100%, while Agy session_memory merged!
    post_h = EnvironmentBundle.model_validate_json((cl_dir / "ir" / "harness_ir.json").read_text())
    assert [m.name for m in post_h.mcp_servers] == ["claude_proprietary_ws"]
    assert len(post_h.hooks) == 2
    assert any(m.logical_name == "MEMORY.md" and m.scope == "repo_shared" for m in post_h.memories)
    assert any(m.logical_name == "walkthrough.md" and m.scope == "session" for m in post_h.memories)

    # Cumulative 3 turns & updated tasks in content_ir + new Claude .jsonl ledger synthesized
    post_c = SessionIR.model_validate_json((cl_dir / "ir" / "content_ir.json").read_text())
    assert [t.user_text for t in post_c.turns] == [
        "Turn 0: inspect service.py",
        "Turn 1: prepare feature branch",
        "Turn 2 in Agy: implement agy_feature.py",
    ]
    assert len(post_c.tasks) == 2
    assert any((cl_dir / "vendor_home" / "claude").rglob(f"{applied_meta.pinned_session_id}.jsonl"))

    # Worktree advanced to Agy's commit + dirty edits while preserving Claude's local .env.local secret!
    assert (origin_repo / "src" / "agy_feature.py").read_text(encoding="utf-8") == "def agy_added() -> int:\n    return 200\n"
    assert (origin_repo / "src" / "service.py").read_text(encoding="utf-8") == "def serve() -> str:\n    return 'v3-from-agy'\n"
    assert (origin_repo / "agy_untracked.md").is_file()
    assert not (origin_repo / "pre_apply_note.txt").exists()
    env_after_apply = (origin_repo / ".env.local").read_text(encoding="utf-8")
    assert "API_SECRET=sk-ant-api03-CLAUDEORIGINLOCALKEY777" in env_after_apply
    assert "NEW_PUBLIC_FLAG=enabled" in env_after_apply
    assert stat.S_IMODE((origin_repo / ".env.local").stat().st_mode) == 0o600

    # Rollback restores venv-claude AND origin_repo worktree byte-for-byte!
    rolled_meta = rollback_venv_apply(store, "venv-claude")
    assert rolled_meta.pinned_session_id == pre_session_id
    assert rolled_meta.synced_turn_count == 2
    assert (cl_dir / "venv.json").read_bytes() == pre_cl_meta_raw
    assert _tree_digest(cl_dir / "ir") == pre_cl_ir_snap
    assert _tree_digest(cl_dir / "vendor_home") == pre_cl_vh_snap
    assert _tree_digest(origin_repo) == pre_origin_repo_snap

    # --- B. Review Focus #5: Turn divergence blocks apply with ERR_VENV_DIVERGED (succeeds with force=True) ---
    def _mock_extra_local_claude_turn(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        cl_cfg = Path(env["CLAUDE_CONFIG_DIR"])
        ledger = next(cl_cfg.rglob(f"{pre_session_id}.jsonl"))
        lines = [json.loads(ln) for ln in ledger.read_text().splitlines() if ln.strip()]
        msg_lines = [r for r in lines if r.get("type") in ("user", "assistant")]
        last_uid = msg_lines[-1]["uuid"]
        u_uid = "22222222-3333-4444-8555-666666666666"
        a_uid = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "parentUuid": last_uid,
                        "isSidechain": False,
                        "userType": "external",
                        "cwd": cwd,
                        "sessionId": pre_session_id,
                        "version": "2.1.7",
                        "type": "user",
                        "message": {"role": "user", "content": "Diverging local Turn 2 in Claude"},
                        "uuid": u_uid,
                        "timestamp": "2026-12-12T12:25:00Z",
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "parentUuid": u_uid,
                        "isSidechain": False,
                        "userType": "external",
                        "cwd": cwd,
                        "sessionId": pre_session_id,
                        "version": "2.1.7",
                        "type": "assistant",
                        "message": {
                            "id": "msg_div",
                            "type": "message",
                            "role": "assistant",
                            "model": "claude-sonnet-4-6",
                            "content": [{"type": "text", "text": "Local diverging reply."}],
                            "stop_reason": "end_turn",
                        },
                        "uuid": a_uid,
                        "timestamp": "2026-12-12T12:25:02Z",
                    }
                )
                + "\n"
            )
        return 0

    assert store.run_venv("venv-claude", runner_fn=_mock_extra_local_claude_turn) == 0
    div_repo_snap = _tree_digest(origin_repo)
    with pytest.raises(AgenticVenvError) as exc_div_turn:
        apply_avenv_into_venv(store, agy_delta_avenv, "venv-claude", force=False)
    assert exc_div_turn.value.code == "ERR_VENV_DIVERGED"
    assert exc_div_turn.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert _tree_digest(origin_repo) == div_repo_snap

    # Also test diverging git commit blocked when force=False, then succeeds with force=True!
    (origin_repo / "local_diverged_commit.txt").write_text("diverged git history\n", encoding="utf-8")
    git_run(origin_repo, "add", "local_diverged_commit.txt")
    git_run(origin_repo, "commit", "-m", "local diverging commit")
    div_git_snap = _tree_digest(origin_repo)

    with pytest.raises(AgenticVenvError) as exc_div_git:
        apply_avenv_into_venv(store, agy_delta_avenv, "venv-claude", force=False)
    assert exc_div_git.value.code == "ERR_VENV_DIVERGED"
    assert exc_div_git.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert _tree_digest(origin_repo) == div_git_snap

    forced_meta = apply_avenv_into_venv(store, agy_delta_avenv, "venv-claude", force=True)
    assert forced_meta.synced_turn_count == 3
    assert (origin_repo / "src" / "agy_feature.py").is_file()
    assert not (origin_repo / "local_diverged_commit.txt").exists()


def test_promote_and_unpromote_user_and_project_scopes_dry_run_and_protected_gemini_paths(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    home = hermetic_env["home"]
    claude_dir = hermetic_env["claude_dir"]
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]

    # Verify exact 11-path PROTECTED_USER_GEMINI_PATHS set and seed every one with sentinel data
    assert len(PROTECTED_USER_GEMINI_PATHS) == 11
    expected_10 = {
        ".env",
        "config/config.json",
        "config/import_manifest.json",
        "antigravity-cli/settings.json",
        "antigravity-cli/jetski_state.pbtxt",
        "policies/main.toml",
        "trustedFolders.json",
        "trusted_hooks.json",
        "oauth_creds.json",
        "google_accounts.json",
    }
    assert expected_10.issubset(PROTECTED_USER_GEMINI_PATHS)

    protected_digests: dict[str, str] = {}
    for rel_prot in sorted(PROTECTED_USER_GEMINI_PATHS):
        p_file = gemini_dir / rel_prot
        p_file.parent.mkdir(parents=True, exist_ok=True)
        payload = f"SENTINEL-DO-NOT-TOUCH:{rel_prot}\n".encode("utf-8")
        p_file.write_bytes(payload)
        protected_digests[rel_prot] = hashlib.sha256(payload).hexdigest()

    # Pre-seed user instruction files so fenced merges & clean unpromote restoration are verified
    (claude_dir / "CLAUDE.md").write_text("# Existing User Claude Instructions\n", encoding="utf-8")
    (codex_dir / "AGENTS.md").write_text("# Existing User Codex Instructions\n", encoding="utf-8")
    (gemini_dir / "GEMINI.md").write_text(
        "# Existing User Gemini Instructions\n\n## Gemini Added Memories\n- Keep existing memory.\n",
        encoding="utf-8",
    )

    repo, _ = _init_git_repo_with_bare_origin(tmp_path, "promo_src_repo")
    sk_src = tmp_path / "promo_skill" / "strict-tdd"
    sk_src.mkdir(parents=True)
    (sk_src / "SKILL.md").write_text("---\nname: strict-tdd\ndescription: Strict TDD\n---\nWrite RED first.\n", encoding="utf-8")
    (sk_src / "check.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    sha = "1" * 64
    promo_bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000404",
        src_roots=_make_roots(repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo / "CLAUDE.md"),
                body_markdown="Always run pytest before committing.\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        skills=[
            SkillItem(
                name="strict-tdd",
                scope="workspace",
                source_dir=str(sk_src),
                description="Strict TDD",
                body_markdown="Write RED first.\n",
                sha256=sha,
            )
        ],
        subagents=[
            SubagentItem(
                name="code-auditor",
                scope="workspace",
                description="Audits diffs",
                body_markdown="Audit every line.\n",
                sha256=sha,
            )
        ],
        mcp_servers=[
            MCPServerItem(
                name="very_long_enterprise_analytics_mcp_server_name",
                scope="workspace",
                transport="stdio",
                command="npx",
                args=["-y", "@org/analytics-mcp"],
                sha256=sha,
            )
        ],
        hooks=[
            HookItem(event="PreToolUse", handler_type="command", matcher="Bash", command="echo guard", sha256=sha)
        ],
        permissions=PermissionProfile(
            tier=2,
            rules=[PermissionRule(decision="allow", kind="command", target_expr="pytest *")],
        ),
    )

    store = VenvStore(home=tmp_path / "promo_store")
    store.create_venv("promo-venv", vendor="claude", workdir=str(repo), seed_harness=promo_bundle)
    promo_avenv = tmp_path / "promo_bundle.avenv"
    store.export_venv("promo-venv", promo_avenv, mode="harness")

    target_proj = _init_git_repo_with_bare_origin(tmp_path, "target_proj")[0]

    # 1. dry_run=True leaves ZERO filesystem mutations anywhere (home, store, target_proj)!
    snap_home_before = _tree_digest(home)
    snap_store_before = _tree_digest(store.home)
    snap_proj_before = _tree_digest(target_proj)

    dry_user_j = promote_source(store, "promo-venv", to_vendor="agy", scope="user", dry_run=True)
    dry_proj_j = promote_source(
        store, promo_avenv, to_vendor="claude", scope="project", target_dir=str(target_proj), dry_run=True
    )
    assert isinstance(dry_user_j, PromotionJournal) and dry_user_j.created_paths
    assert isinstance(dry_proj_j, PromotionJournal) and dry_proj_j.created_paths
    assert _tree_digest(home) == snap_home_before
    assert _tree_digest(store.home) == snap_store_before
    assert _tree_digest(target_proj) == snap_proj_before

    # 2. scope="project" from .avenv writes committable files WITHOUT .git/info/exclude hiding + unpromote!
    excl_proj = target_proj / ".git" / "info" / "exclude"
    pre_excl_txt = excl_proj.read_text(encoding="utf-8") if excl_proj.is_file() else ""
    proj_j = promote_source(
        store, promo_avenv, to_vendor="claude", scope="project", target_dir=str(target_proj), dry_run=False
    )
    assert (target_proj / "CLAUDE.md").is_file()
    assert f"# BEGIN agentic-venv {proj_j.promotion_id}" in (target_proj / "CLAUDE.md").read_text(encoding="utf-8")
    assert (target_proj / ".claude" / "skills" / "strict-tdd" / "SKILL.md").is_file()
    assert (target_proj / ".claude" / "skills" / "strict-tdd" / "check.sh").is_file()
    assert (target_proj / ".mcp.json").is_file()
    post_excl_txt = excl_proj.read_text(encoding="utf-8") if excl_proj.is_file() else ""
    assert post_excl_txt == pre_excl_txt  # zero .git/info/exclude hiding!

    unpromote(store, proj_j.promotion_id)
    assert _tree_digest(target_proj) == snap_proj_before

    # 3. scope="user" across agy, claude, codex -> fenced blocks, plugins, 0600 journal, protected paths untouched, & unpromote!
    pre_claude_snap = _tree_digest(claude_dir)
    pre_codex_snap = _tree_digest(codex_dir)
    pre_gemini_snap = _tree_digest(gemini_dir)

    agy_j = promote_source(store, "promo-venv", to_vendor="agy", scope="user")
    assert agy_j.promotion_id.startswith("av-")
    j_file = get_agentic_venv_home() / "promotions" / f"{agy_j.promotion_id}.json"
    assert j_file.is_file()
    assert stat.S_IMODE(j_file.stat().st_mode) == 0o600

    gem_md_txt = (gemini_dir / "GEMINI.md").read_text(encoding="utf-8")
    assert "# Existing User Gemini Instructions" in gem_md_txt
    assert f"# BEGIN agentic-venv {agy_j.promotion_id}" in gem_md_txt
    assert "## Gemini Added Memories" in gem_md_txt
    assert (gemini_dir / "config" / "skills" / "strict-tdd" / "SKILL.md").is_file()
    plug_dir = gemini_dir / "config" / "plugins" / agy_j.promotion_id
    assert (plug_dir / "plugin.json").is_file()
    mcp_cfg = json.loads((plug_dir / "mcp_config.json").read_text(encoding="utf-8"))
    for srv_key in mcp_cfg["mcpServers"]:
        assert len(f"mcp_{agy_j.promotion_id}_{srv_key}_tool") <= 64
    assert (plug_dir / "hooks" / "hooks.json").is_file()

    # Every single protected path under ~/.gemini is 100% untouched!
    for rel_prot, exp_sha in protected_digests.items():
        assert hashlib.sha256((gemini_dir / rel_prot).read_bytes()).hexdigest() == exp_sha

    cl_j = promote_source(store, "promo-venv", to_vendor="claude", scope="user")
    assert f"# BEGIN agentic-venv {cl_j.promotion_id}" in (claude_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert (claude_dir / "skills" / "strict-tdd" / "SKILL.md").is_file()

    cx_j = promote_source(store, "promo-venv", to_vendor="codex", scope="user")
    assert f"# BEGIN agentic-venv {cx_j.promotion_id}" in (codex_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert (codex_dir / "skills" / "strict-tdd" / "SKILL.md").is_file()

    unpromote(store, agy_j.promotion_id)
    unpromote(store, cl_j.promotion_id)
    unpromote(store, cx_j.promotion_id)

    assert _tree_digest(gemini_dir) == pre_gemini_snap
    assert _tree_digest(claude_dir) == pre_claude_snap
    assert _tree_digest(codex_dir) == pre_codex_snap

    # Verify runtime type hints resolve cleanly on all public functions
    for fn in (import_avenv, switch_venv, apply_avenv_into_venv, rollback_venv_apply, promote_source, unpromote):
        assert "return" in typing.get_type_hints(fn)


def test_edge_cases_linked_worktree_apply_selective_parts_and_error_guards(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    gemini_dir = hermetic_env["gemini_dir"]
    repo, _ = _init_git_repo_with_bare_origin(tmp_path, "linked_wt_repo")
    sha = "2" * 64
    base_h = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000505",
        src_roots=_make_roots(repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo / "CLAUDE.md"),
                body_markdown="# Base Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        skills=[
            SkillItem(name="only-skill", scope="workspace", source_dir="", description="Skill", body_markdown="Body\n", sha256=sha)
        ],
    )
    store = VenvStore(home=tmp_path / "edge_onboard_store")

    # 1. Create a managed linked-worktree venv, switch to codex, add a commit on main in codex checkout, and apply back!
    wt_venv_dir, wt_meta = store.create_venv(
        "wt-claude",
        vendor="claude",
        workdir=str(repo),
        new_worktree=True,
        seed_harness=base_h,
        seed_content=_seed_two_turns(repo),
    )
    assert wt_meta.worktree_managed is True

    # rollback_venv_apply before any apply -> ERR_NO_APPLY_SNAPSHOT
    with pytest.raises(AgenticVenvError) as exc_no_snap:
        rollback_venv_apply(store, "wt-claude")
    assert exc_no_snap.value.code == "ERR_NO_APPLY_SNAPSHOT"

    handoff_av = tmp_path / "wt_handoff.avenv"
    store.export_venv("wt-claude", handoff_av)
    b_checkout = tmp_path / "b_checkout"
    b_venv_dir, _ = import_avenv(store, handoff_av, name="b-codex", to_vendor="codex", clone_into=str(b_checkout))
    (b_checkout / "from_b.py").write_text("B = 1\n", encoding="utf-8")
    git_run(b_checkout, "add", "from_b.py")
    git_run(b_checkout, "commit", "-m", "commit on b_checkout")

    # Add a new skill to b-codex harness_ir and export mode="both"
    b_h = EnvironmentBundle.model_validate_json((b_venv_dir / "ir" / "harness_ir.json").read_text())
    b_h.skills.append(
        SkillItem(name="added-in-b", scope="workspace", source_dir="", description="Added", body_markdown="B\n", sha256=sha)
    )
    (b_venv_dir / "ir" / "harness_ir.json").write_text(b_h.model_dump_json(indent=2) + "\n", encoding="utf-8")
    back_av = tmp_path / "back_from_b.avenv"
    store.export_venv("b-codex", back_av, mode="both")

    # Apply onto linked-worktree venv WITH explicit harness part "skills" included!
    updated_wt_meta = apply_avenv_into_venv(store, back_av, "wt-claude", include_parts={"worktree", "skills"})
    assert updated_wt_meta.overlay_mounted is True
    assert (Path(updated_wt_meta.workdir_realpath) / "from_b.py").is_file()
    updated_h = EnvironmentBundle.model_validate_json((wt_venv_dir / "ir" / "harness_ir.json").read_text())
    assert {s.name for s in updated_h.skills} == {"only-skill", "added-in-b"}

    rollback_venv_apply(store, "wt-claude")
    assert not (Path(updated_wt_meta.workdir_realpath) / "from_b.py").exists()

    # 2. Selective parts={"skills"} promote into non-existent project dir + unpromote removes created dir
    fresh_proj = tmp_path / "brand_new_proj_dir"
    sel_j = promote_source(
        store, "wt-claude", to_vendor="codex", scope="project", target_dir=str(fresh_proj), parts={"skills"}
    )
    assert (fresh_proj / ".agents" / "skills" / "only-skill" / "SKILL.md").is_file()
    assert not (fresh_proj / "AGENTS.md").exists()  # rules excluded!
    unpromote(store, sel_j.promotion_id)
    assert not fresh_proj.exists()

    # 3. Unknown promotion ID -> ERR_PROMOTION_NOT_FOUND, and protected ~/.gemini guard raises ERR_PROTECTED_PATH
    with pytest.raises(AgenticVenvError) as exc_no_promo:
        unpromote(store, "av-nonexistent")
    assert exc_no_promo.value.code == "ERR_PROMOTION_NOT_FOUND"

    from agentic_venv.promote import _assert_not_protected_gemini_path

    for prot_rel in PROTECTED_USER_GEMINI_PATHS:
        with pytest.raises(AgenticVenvError) as exc_prot:
            _assert_not_protected_gemini_path(gemini_dir / prot_rel, gemini_dir)
        assert exc_prot.value.code == "ERR_PROTECTED_PATH"


def test_import_avenv_preflight_blocks_before_git_unpack_and_supports_existing_linked_worktree(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    src_repo, bare_origin = _init_git_repo_with_bare_origin(tmp_path, "preflight_src_repo")
    (src_repo / "from_archive.py").write_text("FROM_ARCHIVE = True\n", encoding="utf-8")
    git_run(src_repo, "add", "from_archive.py")
    git_run(src_repo, "commit", "-m", "archive commit on main")

    sha = "9" * 64
    unmapped_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000909",
        src_roots=_make_roots(src_repo),
        mcp_servers=[
            MCPServerItem(
                name="missing_prereq_mcp",
                scope="workspace",
                transport="stdio",
                command="missing-prereq-binary-99999",
                args=[],
                sha256=sha,
            ),
            MCPServerItem(
                name="ws_unmapped",
                scope="workspace",
                transport="ws",
                url="wss://unmapped.example.com/mcp",
                sha256=sha,
            ),
        ],
    )
    store = VenvStore(home=tmp_path / "preflight_store")
    store.create_venv("src-main-claude", vendor="claude", workdir=str(src_repo), seed_harness=unmapped_harness)
    bundle_av = tmp_path / "main_branch_unmapped.avenv"
    store.export_venv("src-main-claude", bundle_av)

    # Create a separate existing local repo checkout with its own commit + staged + unstaged + untracked edits
    existing_repo = tmp_path / "existing_local_repo"
    git_run(tmp_path, "clone", str(bare_origin), str(existing_repo))
    existing_repo = Path(canonical_path(existing_repo))
    (existing_repo / "local_committed.py").write_text("LOCAL_ONLY = 1\n", encoding="utf-8")
    git_run(existing_repo, "add", "local_committed.py")
    git_run(existing_repo, "commit", "-m", "local commit that must not be reset")
    (existing_repo / "README.md").write_text("# Local Staged Edit\n", encoding="utf-8")
    git_run(existing_repo, "add", "README.md")
    (existing_repo / "src" / "service.py").write_text("def serve() -> str:\n    return 'local-dirty'\n", encoding="utf-8")
    (existing_repo / "local_untracked_precious.txt").write_text("DO NOT WIPE ME\n", encoding="utf-8")

    pre_existing_snap = _tree_digest(existing_repo)
    pre_head = git_run(existing_repo, "rev-parse", "HEAD")

    # 1. on_unmapped="fail" with new_worktree=False MUST fail BEFORE unpacking git into existing_repo!
    with pytest.raises(AgenticVenvError) as exc_fail:
        import_avenv(
            store=store,
            avenv_path=bundle_av,
            name="blocked-fail",
            to_vendor="codex",
            workdir=str(existing_repo),
            new_worktree=False,
            on_unmapped="fail",
        )
    assert exc_fail.value.code == "ERR_UNMAPPED_CAPABILITY"
    assert git_run(existing_repo, "rev-parse", "HEAD") == pre_head
    assert _tree_digest(existing_repo) == pre_existing_snap

    # 2. on_unmapped="ask" -> "a" MUST ALSO fail BEFORE unpacking git into existing_repo!
    with pytest.raises(AgenticVenvError) as exc_ask_abort:
        import_avenv(
            store=store,
            avenv_path=bundle_av,
            name="blocked-ask",
            to_vendor="codex",
            workdir=str(existing_repo),
            new_worktree=False,
            on_unmapped="ask",
            prompt_fn=lambda _p: "a",
        )
    assert exc_ask_abort.value.code == "ERR_UNMAPPED_CAPABILITY"
    assert _tree_digest(existing_repo) == pre_existing_snap

    # 3. install_missing="ask" -> "a" MUST ALSO fail BEFORE unpacking git into existing_repo!
    with pytest.raises(AgenticVenvError) as exc_bin_abort:
        import_avenv(
            store=store,
            avenv_path=bundle_av,
            name="blocked-prereq",
            to_vendor="codex",
            workdir=str(existing_repo),
            new_worktree=False,
            on_unmapped="skip",
            install_missing="ask",
            prompt_fn=lambda _p: "a",
        )
    assert exc_bin_abort.value.code == "ERR_MISSING_PREREQUISITE"
    assert _tree_digest(existing_repo) == pre_existing_snap

    # 4. Importing with new_worktree=False into an EXISTING linked worktree while main is checked out in existing_repo!
    existing_linked_wt = tmp_path / "existing_linked_wt"
    git_run(existing_repo, "worktree", "add", "-b", "linked/dev", str(existing_linked_wt))
    existing_linked_wt = Path(canonical_path(existing_linked_wt))

    _, linked_meta = import_avenv(
        store=store,
        avenv_path=bundle_av,
        name="into-linked-wt",
        to_vendor="codex",
        workdir=str(existing_linked_wt),
        new_worktree=False,
        on_unmapped="skip",
    )
    assert Path(linked_meta.workdir_realpath) == existing_linked_wt
    assert (existing_linked_wt / "from_archive.py").read_text(encoding="utf-8") == "FROM_ARCHIVE = True\n"
    assert git_run(existing_linked_wt, "symbolic-ref", "--short", "HEAD") == "linked/dev"


def test_final_review_apply_preserves_manifest_inactive_origin_and_promote_venv_shadowed_by_cwd_file(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del hermetic_env
    repo, _ = _init_git_repo_with_bare_origin(tmp_path, "fr_onboard_repo")
    store = VenvStore(home=tmp_path / "fr_onboard_store")
    sha = "a" * 64

    # 1. `apply_avenv_into_venv` preserves `origin_vendor` from `loaded.manifest.inactive_items`
    store.create_venv("target-cx", vendor="codex", workdir=str(repo), scope="empty")
    inc_harness = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000777",
        src_roots=_make_roots(repo),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo / "CLAUDE.md"),
                body_markdown="# Promoted Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
        mcp_servers=[
            MCPServerItem(name="ws_from_agy", scope="workspace", transport="ws", url="wss://ex.com/mcp", sha256=sha)
        ],
    )
    delta_av = tmp_path / "delta_origin.avenv"
    write_avenv_archive(
        out_path=delta_av,
        mode="harness",
        parts=set(HARNESS_PARTS),
        source_vendor="claude",
        harness_ir=inc_harness,
        inactive_items=[
            InactiveItemRecord(
                category="mcp_server",
                logical_name="ws_from_agy",
                origin_vendor="agy",
                reason="ws unsupported",
                warning_code="WARN_MCP_WS_UNSUPPORTED",
            )
        ],
    )
    applied_meta = apply_avenv_into_venv(store, delta_av, "target-cx", include_parts={"rules", "mcp"})
    ws_inact = [i for i in applied_meta.inactive_items if i.logical_name == "ws_from_agy"]
    assert len(ws_inact) == 1
    assert ws_inact[0].origin_vendor == "agy"

    # 2. `promote_source` resolves managed venv name even when a regular file of the same name exists in CWD
    shadow_cwd = tmp_path / "shadow_cwd"
    shadow_cwd.mkdir()
    (shadow_cwd / "target-cx").write_text("not an avenv archive\n", encoding="utf-8")
    monkeypatch.chdir(shadow_cwd)

    promo_dst = tmp_path / "promo_dst_repo"
    promo_dst.mkdir()
    journal = promote_source(
        store, "target-cx", to_vendor="codex", scope="project", target_dir=str(promo_dst), dry_run=True
    )
    assert any(p.endswith("AGENTS.md") for p in journal.created_paths)


def test_import_avenv_skip_git_unpack_preserves_existing_workdir_zero_disk(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    """When skip_git_unpack=True (and clone_into is None and not new_worktree), import_avenv leaves workdir 100% untouched."""
    del hermetic_env
    repo_a, bare_origin = _init_git_repo_with_bare_origin(tmp_path, "snap_src_repo")
    git_run(repo_a, "checkout", "-b", "feat/ephemeral-snap")
    (repo_a / "src" / "snap_only.py").write_text("SNAP = 1\n", encoding="utf-8")
    git_run(repo_a, "add", "src/snap_only.py")
    git_run(repo_a, "commit", "-m", "unpushed snap commit")
    (repo_a / "dirty_untracked.txt").write_text("do not unpack onto existing workdir\n", encoding="utf-8")
    (repo_a / ".gitignore").write_text(".env*\n", encoding="utf-8")
    (repo_a / ".env.local").write_text("API_SECRET=sk-ant-api03-SNAPSECRET1234567890\n", encoding="utf-8")

    sha = "7" * 64
    seed_h = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000888",
        src_roots=_make_roots(repo_a),
        rules=[
            RuleItem(
                logical_name="CLAUDE.md",
                source_abs_path=str(repo_a / "CLAUDE.md"),
                body_markdown="# Ephemeral Snapshot Rule\n",
                sha256=sha,
                source_scope="workspace_root",
            )
        ],
    )
    store_src = VenvStore(home=tmp_path / "store_src")
    store_src.create_venv(
        "src-snap",
        vendor="claude",
        workdir=str(repo_a),
        seed_harness=seed_h,
        seed_content=_seed_two_turns(repo_a),
    )
    snap_avenv = tmp_path / "ephemeral.avenv"
    store_src.export_venv("src-snap", snap_avenv)
    assert read_avenv_archive(snap_avenv, tmp_path / "verify_git_pack").git_dir is not None

    # Create existing checkout repo_b on main with its own .env.local (mode 0644)
    repo_b = tmp_path / "existing_checkout_b"
    git_run(tmp_path, "clone", str(bare_origin), str(repo_b))
    repo_b = Path(canonical_path(repo_b))
    (repo_b / ".env.local").write_text("LOCAL_DEV=keep_me\n", encoding="utf-8")
    os.chmod(repo_b / ".env.local", 0o644)
    pre_b_head = git_run(repo_b, "rev-parse", "HEAD")
    pre_b_digest = _tree_digest(repo_b)

    store_dst = VenvStore(home=tmp_path / "store_dst")
    imp_dir, imp_meta = import_avenv(
        store=store_dst,
        avenv_path=snap_avenv,
        name="ephemeral-imported",
        to_vendor="claude",
        workdir=str(repo_b),
        skip_git_unpack=True,
        install_missing="ask",
        getpass_fn=lambda _p: "SHOULD_NOT_BE_CALLED",
    )
    assert git_run(repo_b, "rev-parse", "HEAD") == pre_b_head
    assert not (repo_b / "src" / "snap_only.py").exists()
    assert not (repo_b / "dirty_untracked.txt").exists()
    assert _tree_digest(repo_b) == pre_b_digest
    assert imp_meta.seeded_turn_count == 2
    imp_h = EnvironmentBundle.model_validate_json((imp_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
    assert len(imp_h.rules) == 1

    # When clone_into IS explicitly supplied, git state IS unpacked even if skip_git_unpack=True
    explicit_clone = tmp_path / "explicit_clone_b"
    _, clone_meta = import_avenv(
        store=store_dst,
        avenv_path=snap_avenv,
        name="explicit-clone-imported",
        to_vendor="claude",
        clone_into=str(explicit_clone),
        skip_git_unpack=True,
    )
    assert (Path(clone_meta.workdir_realpath) / "src" / "snap_only.py").is_file()
    assert (Path(clone_meta.workdir_realpath) / "dirty_untracked.txt").is_file()


