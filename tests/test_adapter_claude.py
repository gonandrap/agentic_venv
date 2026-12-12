"""Comprehensive TDD suite for Anthropic Claude Code Adapter (`adapters/claude.py`)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from agentic_venv.adapters.base import VendorAdapter
from agentic_venv.adapters.claude import ClaudeAdapter
from agentic_venv.models import (
    DiagnosticWarning,
    ExitCode,
    GitRoots,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    MemoryItem,
    MCPServerItem,
    PermissionProfile,
    PermissionRule,
    PortIds,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
    RuleItem,
    SessionIR,
    SourceDispositionJournal,
    TaskChecklistItem,
    WorktreeJournal,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.utils.paths import (
    canonical_path,
    derive_port_ids,
    encode_claude_project_slug,
    generate_uuid4,
    resolve_git_roots,
)
try:
    from tests.conftest import git_run
except ModuleNotFoundError:
    from conftest import git_run  # type: ignore[no-redef]


def _init_git_repo(repo_dir: Path) -> GitRoots:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_run(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    git_run(repo_dir, "add", "README.md")
    git_run(repo_dir, "commit", "-m", "initial commit")
    return resolve_git_roots(str(repo_dir))


def _make_tx(archive_root: Path, ids: PortIds, workdir: str, target_injected_turns: int = 0) -> TransactionManager:
    tx = TransactionManager(archive_root, ids)
    journal = RollbackJournalV2(
        port_uuid=ids.port_uuid,
        port_id=ids.port_id,
        lifecycle_state="BACKED_UP",
        created_at="2026-12-11T20:00:00Z",
        source_vendor="claude",
        target_vendor="claude",
        workdir_realpath=canonical_path(workdir),
        git_worktree=WorktreeJournal(mode="in-place", is_git=True),
        source_disposition=SourceDispositionJournal(
            session_id=generate_uuid4(),
            source_cwd_realpath=canonical_path(workdir),
            mode="keep",
            backup_dir=str(archive_root / "backup" / "source"),
            target_session_id=ids.target_session_id,
            target_injected_turns=target_injected_turns,
        ),
    )
    tx.initialize(journal)
    return tx


def _write_jsonl(path: Path, records: list[dict[str, Any] | str], age_sec: float = 60.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for rec in records:
        if isinstance(rec, str):
            lines.append(rec)
        else:
            lines.append(json.dumps(rec, ensure_ascii=False))
    path.write_text("\n".join(lines) + ("\n" if lines and not isinstance(records[-1], str) else ""), encoding="utf-8")
    if age_sec > 0:
        past = time.time() - age_sec
        os.utime(path, (past, past))


def test_claude_adapter_conforms_to_vendor_adapter_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = ClaudeAdapter()
    assert isinstance(adapter, VendorAdapter)
    assert adapter.vendor == "claude"
    assert adapter.detect_cli_version() == "2.1.7"

    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))
    assert adapter.detect_cli_version() is None


def test_claude_discovery_excludes_sidechains_and_handles_long_slugs(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    adapter = ClaudeAdapter()

    # Build a >200-char canonical workspace path so sanitized slug exceeds 200 chars
    deep_seg = "monorepo_service_alpha_" * 10
    long_dir = tmp_path / deep_seg / "packages" / "billing_engine"
    long_dir.mkdir(parents=True, exist_ok=True)
    long_cwd = canonical_path(long_dir)
    slug = encode_claude_project_slug(long_cwd)
    assert len(slug) > 200

    # Simulate Claude's unexported hash-suffixed directory name (>200 chars)
    hashed_proj_dir = claude_dir / "projects" / f"{slug[:200]}-9f8e7d6c"
    hashed_proj_dir.mkdir(parents=True, exist_ok=True)

    # Also create a decoy >200-char sibling sharing the exact first 200 slug chars!
    other_dir = tmp_path / deep_seg / "packages" / "billing_worker"
    other_dir.mkdir(parents=True, exist_ok=True)
    other_cwd = canonical_path(other_dir)
    assert encode_claude_project_slug(other_cwd)[:200] == slug[:200]
    decoy_proj_dir = claude_dir / "projects" / f"{slug[:200]}-11223344"
    decoy_proj_dir.mkdir(parents=True, exist_ok=True)

    expected_main_uuid = generate_uuid4()
    sidechain_uuid = generate_uuid4()
    empty_uuid = generate_uuid4()
    other_ws_uuid = generate_uuid4()

    u1, a1 = generate_uuid4(), generate_uuid4()
    _write_jsonl(
        hashed_proj_dir / f"{expected_main_uuid}.jsonl",
        [
            {
                "parentUuid": None,
                "isSidechain": False,
                "userType": "external",
                "cwd": long_cwd,
                "sessionId": expected_main_uuid,
                "version": "2.1.7",
                "gitBranch": "feat/long-slug",
                "type": "user",
                "message": {"role": "user", "content": "Refactor billing invoice webhook"},
                "uuid": u1,
                "timestamp": "2026-12-11T17:00:00Z",
            },
            {
                "parentUuid": u1,
                "isSidechain": False,
                "userType": "external",
                "cwd": long_cwd,
                "sessionId": expected_main_uuid,
                "version": "2.1.7",
                "gitBranch": "feat/long-slug",
                "type": "assistant",
                "message": {
                    "id": "msg_01MAIN",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-5-20250929",
                    "content": [{"type": "text", "text": "Inspecting webhook handler now."}],
                    "stop_reason": "end_turn",
                },
                "uuid": a1,
                "timestamp": "2026-12-11T17:00:05Z",
            },
            {
                "type": "custom-title",
                "customTitle": "billing-webhook-refactor",
                "sessionId": expected_main_uuid,
            },
        ],
    )

    # 1. Legacy flat subagent file: agent-*.jsonl (must be excluded)
    _write_jsonl(
        hashed_proj_dir / "agent-a1b2c3.jsonl",
        [
            {
                "parentUuid": None,
                "isSidechain": True,
                "cwd": long_cwd,
                "sessionId": expected_main_uuid,
                "type": "user",
                "message": {"role": "user", "content": "Subagent task"},
                "uuid": generate_uuid4(),
                "timestamp": "2026-12-11T17:00:02Z",
            }
        ],
    )

    # 2. Nested v2.1+ subagent file: <id>/subagents/agent-*.jsonl (must be excluded)
    _write_jsonl(
        hashed_proj_dir / expected_main_uuid / "subagents" / "agent-sub99.jsonl",
        [
            {
                "parentUuid": None,
                "isSidechain": True,
                "cwd": long_cwd,
                "sessionId": expected_main_uuid,
                "type": "user",
                "message": {"role": "user", "content": "Nested subagent"},
                "uuid": generate_uuid4(),
                "timestamp": "2026-12-11T17:00:03Z",
            }
        ],
    )

    # 3. Leaf isSidechain=True session file (must be excluded)
    _write_jsonl(
        hashed_proj_dir / f"{sidechain_uuid}.jsonl",
        [
            {
                "parentUuid": None,
                "isSidechain": True,
                "cwd": long_cwd,
                "sessionId": sidechain_uuid,
                "type": "user",
                "message": {"role": "user", "content": "Sidechain leaf"},
                "uuid": generate_uuid4(),
                "timestamp": "2026-12-11T17:00:04Z",
            }
        ],
    )

    # 4. Zero user/assistant records file (must be excluded)
    _write_jsonl(
        hashed_proj_dir / f"{empty_uuid}.jsonl",
        [{"type": "file-history-snapshot", "messageId": generate_uuid4(), "snapshot": {}}],
    )

    # 5. Session in decoy sibling workspace (excluded for long_cwd, included in include_all=True)
    ou1, oa1 = generate_uuid4(), generate_uuid4()
    _write_jsonl(
        decoy_proj_dir / f"{other_ws_uuid}.jsonl",
        [
            {
                "parentUuid": None,
                "isSidechain": False,
                "cwd": other_cwd,
                "sessionId": other_ws_uuid,
                "type": "user",
                "message": {"role": "user", "content": "Other workspace prompt"},
                "uuid": ou1,
                "timestamp": "2026-12-11T16:00:00Z",
            },
            {
                "parentUuid": ou1,
                "isSidechain": False,
                "cwd": other_cwd,
                "sessionId": other_ws_uuid,
                "type": "assistant",
                "message": {
                    "id": "msg_02OTHER",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Done."}],
                },
                "uuid": oa1,
                "timestamp": "2026-12-11T16:00:03Z",
            },
        ],
        age_sec=120.0,
    )

    sessions = adapter.discover_sessions(cwd_realpath=long_cwd)
    assert [s.session_id for s in sessions] == [expected_main_uuid]
    assert sessions[0].cwd_realpath == long_cwd
    assert sessions[0].title == "billing-webhook-refactor"
    assert sessions[0].git_branch == "feat/long-slug"
    assert sessions[0].liveness == "IDLE"

    all_sessions = adapter.discover_sessions(cwd_realpath=None, include_all=True)
    assert [s.session_id for s in all_sessions] == [expected_main_uuid, other_ws_uuid]


def test_claude_check_liveness_foreground_pid_reuse_guard_bg_tasks_and_write_lock(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    claude_tmpdir = hermetic_env["claude_tmpdir"]
    mock_bin = hermetic_env["mock_bin"]
    adapter = ClaudeAdapter()

    ws = tmp_path / "repo"
    ws.mkdir(parents=True)
    real_ws = canonical_path(ws)
    slug = encode_claude_project_slug(real_ws)
    proj_dir = claude_dir / "projects" / slug
    sid = generate_uuid4()
    u1, a1 = generate_uuid4(), generate_uuid4()
    ledger = proj_dir / f"{sid}.jsonl"

    _write_jsonl(
        ledger,
        [
            {
                "parentUuid": None,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "type": "user",
                "message": {"role": "user", "content": "Hello"},
                "uuid": u1,
                "timestamp": "2026-12-11T17:00:00Z",
            },
            {
                "parentUuid": u1,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "type": "assistant",
                "message": {"id": "msg_1", "role": "assistant", "content": [{"type": "text", "text": "Hi"}]},
                "uuid": a1,
                "timestamp": "2026-12-11T17:00:01Z",
            },
        ],
        age_sec=60.0,
    )

    # 1. Clean idle state
    rep_idle = adapter.check_liveness(sid, str(ledger))
    assert rep_idle.status == "IDLE"
    assert not rep_idle.has_background_tasks

    # 2. Stale ESRCH PID file + PID-reuse guard (current pytest PID is alive, but NOT 'claude'!)
    sessions_reg = claude_dir / "sessions"
    sessions_reg.mkdir(parents=True, exist_ok=True)
    (sessions_reg / "99999991.json").write_text(
        json.dumps({"pid": 99999991, "sessionId": sid, "cwd": real_ws}), encoding="utf-8"
    )
    reused_pid = os.getpid()
    (sessions_reg / f"{reused_pid}.json").write_text(
        json.dumps({"pid": reused_pid, "sessionId": sid, "cwd": real_ws}), encoding="utf-8"
    )
    rep_reuse = adapter.check_liveness(sid, str(ledger))
    assert rep_reuse.status == "IDLE"

    # 3. Real live `claude` process (spawned via mock_bin/claude sleeping briefly)
    live_claude_script = mock_bin / "claude-live-runner"
    live_claude_script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    live_claude_script.chmod(0o755)
    proc = subprocess.Popen([str(live_claude_script), "--resume", sid])
    try:
        (sessions_reg / f"{proc.pid}.json").write_text(
            json.dumps({"pid": proc.pid, "sessionId": sid, "cwd": real_ws}), encoding="utf-8"
        )
        rep_fg = adapter.check_liveness(sid, str(ledger))
        assert rep_fg.status == "LIVE_FOREGROUND"
        assert any(str(proc.pid) in s for s in rep_fg.signals)
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        (sessions_reg / f"{proc.pid}.json").unlink(missing_ok=True)

    # 4. Background task .output file with recent mtime in CLAUDE_CODE_TMPDIR
    bg_out = claude_tmpdir / slug / sid / "tasks" / "bgtask1.output"
    bg_out.parent.mkdir(parents=True, exist_ok=True)
    bg_out.write_text("running suite...\n", encoding="utf-8")
    rep_bg = adapter.check_liveness(sid, str(ledger))
    assert rep_bg.status == "LIVE_BACKGROUND_TASK"
    assert rep_bg.has_background_tasks is True
    past = time.time() - 60.0
    os.utime(bg_out, (past, past))

    # 5. Recent .jsonl write lock (< 3s mtime)
    now = time.time()
    os.utime(ledger, (now, now))
    rep_recent = adapter.check_liveness(sid, str(ledger))
    assert rep_recent.status == "RECENT_WRITE_LOCK"


def test_claude_live_snapshot_truncates_partial_eof_and_repairs_dangling_tool(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    claude_tmpdir = hermetic_env["claude_tmpdir"]
    adapter = ClaudeAdapter()

    ws = tmp_path / "live_repo"
    ws.mkdir(parents=True)
    real_ws = canonical_path(ws)
    slug = encode_claude_project_slug(real_ws)
    proj_dir = claude_dir / "projects" / slug
    session_id = generate_uuid4()

    # Build realistic DAG with interleaved `progress` lines inside parentUuid chain,
    # a rewound dead branch, split `msg_01SPLIT` streaming lines, a dangling `tool_use`,
    # and a partial corrupted trailing JSON line at EOF!
    u1 = generate_uuid4()
    prog1 = generate_uuid4()
    dead_branch_a = generate_uuid4()
    a1_think = generate_uuid4()
    prog2 = generate_uuid4()
    a1_text = generate_uuid4()
    a1_tool1 = generate_uuid4()
    a1_tool2 = generate_uuid4()
    prog3 = generate_uuid4()
    tr1 = generate_uuid4()
    a2_dangling = generate_uuid4()
    prog4 = generate_uuid4()

    records: list[dict[str, Any] | str] = [
        {
            "parentUuid": None,
            "isSidechain": False,
            "userType": "external",
            "cwd": real_ws,
            "sessionId": session_id,
            "version": "2.1.7",
            "type": "user",
            "message": {"role": "user", "content": "Run linter and typecheck in parallel, then deploy."},
            "uuid": u1,
            "timestamp": "2026-12-11T18:00:00Z",
        },
        # Rewound abandoned branch off u1 (must NOT appear in active path)
        {
            "parentUuid": u1,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "assistant",
            "message": {
                "id": "msg_DEAD",
                "role": "assistant",
                "content": [{"type": "text", "text": "ABANDONED REWIND TEXT"}],
            },
            "uuid": dead_branch_a,
            "timestamp": "2026-12-11T18:00:01Z",
        },
        # Progress node directly inside the active parentUuid chain!
        {
            "parentUuid": u1,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "progress",
            "data": {"type": "hook_progress"},
            "uuid": prog1,
            "timestamp": "2026-12-11T18:00:02Z",
        },
        # Split streaming assistant message sharing message.id == "msg_01SPLIT" across 4 records (with progress interleaved)
        {
            "parentUuid": prog1,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "assistant",
            "message": {
                "id": "msg_01SPLIT",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "thinking", "thinking": "Let me run ruff and mypy first.", "signature": "sig123"}
                ],
            },
            "uuid": a1_think,
            "timestamp": "2026-12-11T18:00:03Z",
        },
        {
            "parentUuid": a1_think,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "progress",
            "data": {"type": "stream_progress"},
            "uuid": prog2,
            "timestamp": "2026-12-11T18:00:03.500Z",
        },
        {
            "parentUuid": prog2,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "assistant",
            "message": {
                "id": "msg_01SPLIT",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [{"type": "text", "text": "Running ruff and mypy now."}],
            },
            "uuid": a1_text,
            "timestamp": "2026-12-11T18:00:04Z",
        },
        {
            "parentUuid": a1_text,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "assistant",
            "message": {
                "id": "msg_01SPLIT",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "tool_use", "id": "toolu_01RUFF000000000000000001", "name": "Bash", "input": {"command": "ruff check ."}}
                ],
            },
            "uuid": a1_tool1,
            "timestamp": "2026-12-11T18:00:04.200Z",
        },
        {
            "parentUuid": a1_tool1,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "assistant",
            "message": {
                "id": "msg_01SPLIT",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "tool_use", "id": "toolu_01MYPY000000000000000002", "name": "Bash", "input": {"command": "mypy src"}}
                ],
            },
            "uuid": a1_tool2,
            "timestamp": "2026-12-11T18:00:04.400Z",
        },
        {
            "parentUuid": a1_tool2,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "progress",
            "data": {"type": "bash_progress", "output": "All checks passed"},
            "uuid": prog3,
            "timestamp": "2026-12-11T18:00:05Z",
        },
        {
            "parentUuid": prog3,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01RUFF000000000000000001",
                        "content": "All checks passed!",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01MYPY000000000000000002",
                        "content": "Success: no issues found",
                        "is_error": False,
                    },
                ],
            },
            "uuid": tr1,
            "timestamp": "2026-12-11T18:00:06Z",
        },
        # Step 2: Dangling in-flight tool call at snapshot time
        {
            "parentUuid": tr1,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "assistant",
            "message": {
                "id": "msg_02DANGLING",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "text", "text": "Deploying preview build..."},
                    {
                        "type": "tool_use",
                        "id": "toolu_02DEPLOY0000000000000003",
                        "name": "Bash",
                        "input": {"command": "./deploy.sh"},
                    },
                ],
            },
            "uuid": a2_dangling,
            "timestamp": "2026-12-11T18:00:07Z",
        },
        {
            "parentUuid": a2_dangling,
            "isSidechain": False,
            "cwd": real_ws,
            "sessionId": session_id,
            "type": "progress",
            "data": {"type": "bash_progress", "output": "Uploading bundle..."},
            "uuid": prog4,
            "timestamp": "2026-12-11T18:00:08Z",
        },
        # Partial mid-write non-JSON line at EOF
        '{"parentUuid": "' + prog4 + '", "type": "progress", "incomplete_eof',
    ]

    ledger_path = proj_dir / f"{session_id}.jsonl"
    _write_jsonl(ledger_path, records, age_sec=0.0)  # mtime=now + dangling tool -> active!

    # Also add an active background task output to verify WARN_ORPHAN_BACKGROUND_TASK
    bg_out = claude_tmpdir / slug / session_id / "tasks" / "bg1.output"
    bg_out.parent.mkdir(parents=True, exist_ok=True)
    bg_out.write_text("watching logs...\n", encoding="utf-8")

    # Without allow_active=True, read_session MUST block with ERR_SOURCE_SESSION_ACTIVE (Exit 2)
    with pytest.raises(PortSessionError) as exc_info:
        adapter.read_session(session_id, backup_dir=None, allow_active=False)
    assert exc_info.value.code == "ERR_SOURCE_SESSION_ACTIVE"
    assert exc_info.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # Read-only inspect mode (backup_dir=None, allow_active=True) performs zero writes
    ro_ir, ro_warns = adapter.read_session(session_id, backup_dir=None, allow_active=True)
    assert len(ro_ir.turns) == 1
    assert not (tmp_path / "nonexistent_backup").exists()

    # Full backup snapshot mode
    backup_dir = tmp_path / "archive_backup" / "source"
    ir, warns = adapter.read_session(session_id, backup_dir=backup_dir, allow_active=True)

    assert (backup_dir / "source-state.json").is_file()
    assert len(ir.turns) == 1
    assert "ABANDONED REWIND TEXT" not in json.dumps(ir.model_dump())
    assert ir.dropped_events >= 1
    assert ir.source_model == "claude-opus-4-6"

    # Step 1 coalesced thinking + text + 2 parallel tool_use pairs
    assert len(ir.turns[0].steps) == 2
    step0 = ir.turns[0].steps[0]
    assert step0.thinking == ["Let me run ruff and mypy first."]
    assert step0.text == "Running ruff and mypy now."
    assert [p.call_id for p in step0.tool_pairs] == [
        "toolu_01RUFF000000000000000001",
        "toolu_01MYPY000000000000000002",
    ]
    assert all(p.status == "ok" for p in step0.tool_pairs)

    # Step 2 repaired dangling tool 1:1
    step1 = ir.turns[0].steps[1]
    assert step1.tool_pairs[-1].call_id == "toolu_02DEPLOY0000000000000003"
    assert step1.tool_pairs[-1].status == "interrupted_repaired"
    assert step1.tool_pairs[-1].output_text != ""

    warn_codes = {w.code for w in warns}
    assert {"WARN_DANGLING_TOOL_REPAIRED", "WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT", "WARN_ORPHAN_BACKGROUND_TASK"} <= warn_codes


def test_claude_compaction_boundary_and_logical_parent_uuid_walk(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    adapter = ClaudeAdapter()

    ws = tmp_path / "compact_repo"
    ws.mkdir(parents=True)
    real_ws = canonical_path(ws)
    slug = encode_claude_project_slug(real_ws)
    proj_dir = claude_dir / "projects" / slug
    sid = generate_uuid4()

    u_pre = generate_uuid4()
    a_pre = generate_uuid4()
    cb_uuid = generate_uuid4()
    cs_uuid = generate_uuid4()
    u_post = generate_uuid4()
    a_post = generate_uuid4()

    _write_jsonl(
        proj_dir / f"{sid}.jsonl",
        [
            {
                "parentUuid": None,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "version": "2.1.7",
                "slug": "calm-river-falcon",
                "type": "user",
                "message": {"role": "user", "content": "Pre-compaction design prompt"},
                "uuid": u_pre,
                "timestamp": "2026-12-11T15:00:00Z",
            },
            {
                "parentUuid": u_pre,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "version": "2.1.7",
                "type": "assistant",
                "message": {
                    "id": "msg_PRE",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Pre-compaction architecture answer."}],
                },
                "uuid": a_pre,
                "timestamp": "2026-12-11T15:00:10Z",
            },
            {
                "parentUuid": None,
                "logicalParentUuid": a_pre,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "version": "2.1.7",
                "type": "system",
                "subtype": "compact_boundary",
                "content": "Conversation compacted",
                "uuid": cb_uuid,
                "timestamp": "2026-12-11T15:30:00Z",
            },
            {
                "parentUuid": cb_uuid,
                "isSidechain": False,
                "isCompactSummary": True,
                "cwd": real_ws,
                "sessionId": sid,
                "version": "2.1.7",
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "Summary of prior context: decided on SQLite online backup.",
                },
                "uuid": cs_uuid,
                "timestamp": "2026-12-11T15:30:01Z",
            },
            {
                "parentUuid": cs_uuid,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "version": "2.1.7",
                "type": "user",
                "message": {"role": "user", "content": "Now implement Phase 2 disposition."},
                "uuid": u_post,
                "timestamp": "2026-12-11T15:31:00Z",
            },
            {
                "parentUuid": u_post,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "version": "2.1.7",
                "type": "assistant",
                "message": {
                    "id": "msg_POST",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Implementing Phase 2 disposition now."}],
                },
                "uuid": a_post,
                "timestamp": "2026-12-11T15:31:08Z",
            },
        ],
    )

    # Populate tasks/<sid>/*.json and plans/calm-river-falcon.md
    tasks_dir = claude_dir / "tasks" / sid
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / "1.json").write_text(
        json.dumps(
            {
                "id": "1",
                "subject": "Parse compact_boundary",
                "description": "Jump logicalParentUuid",
                "status": "completed",
                "blockedBy": [],
            }
        ),
        encoding="utf-8",
    )
    (tasks_dir / "2.json").write_text(
        json.dumps(
            {
                "id": "2",
                "subject": "Write disposition tests",
                "description": "Verify archive and restore",
                "status": "in_progress",
                "blockedBy": ["1"],
            }
        ),
        encoding="utf-8",
    )
    plans_dir = claude_dir / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    (plans_dir / "calm-river-falcon.md").write_text("# Implementation Plan\n1. Step A\n", encoding="utf-8")

    ir, warns = adapter.read_session(sid, backup_dir=None, allow_active=False)
    assert warns == []

    # Synthetic isCompactSummary user turn MUST NOT appear in active turns or pre-compaction turns!
    assert [t.user_text for t in ir.archival_pre_compaction_turns] == ["Pre-compaction design prompt"]
    assert [t.user_text for t in ir.turns] == ["Now implement Phase 2 disposition."]
    assert len(ir.compaction_checkpoints) == 1
    assert "decided on SQLite online backup" in ir.compaction_checkpoints[0].summary_text

    assert len(ir.tasks) == 2
    assert ir.tasks[0].status == "completed"
    assert ir.tasks[1].blocked_by == ["1"]
    assert ir.plan_markdown is not None and "Implementation Plan" in ir.plan_markdown


def test_claude_read_and_write_environment_roundtrip(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    home = hermetic_env["home"]
    claude_dir = hermetic_env["claude_dir"]
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]
    adapter = ClaudeAdapter()

    src_repo = tmp_path / "src_repo"
    src_roots = _init_git_repo(src_repo)
    real_src = src_roots.worktree_root

    # 1. Workspace & Global rules
    (src_repo / "CLAUDE.md").write_text("# Root Rules\nUse Python 3.12.\n", encoding="utf-8")
    (src_repo / "CLAUDE.local.md").write_text("Prefer local uv cache.\n", encoding="utf-8")
    (src_repo / "packages" / "api").mkdir(parents=True)
    (src_repo / "packages" / "api" / "CLAUDE.md").write_text("Validate API schemas.\n", encoding="utf-8")
    rules_dir = src_repo / ".claude" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "testing.md").write_text(
        '---\npaths:\n  - "tests/**/*.py"\n---\nNever mock filesystem fixtures.\n',
        encoding="utf-8",
    )
    (claude_dir / "CLAUDE.md").write_text("Global preference: concise answers.\n", encoding="utf-8")

    # 2. Auto Memory (keyed by common_repo_id_path) + Subagent Memory
    mem_dir = claude_dir / "projects" / encode_claude_project_slug(src_roots.common_repo_id_path) / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "MEMORY.md").write_text("- [DB Notes](debugging.md) — SQLite WAL tips\n", encoding="utf-8")
    (mem_dir / "debugging.md").write_text("---\nname: DB Notes\ntype: feedback\n---\nUse mode=ro backup.\n", encoding="utf-8")

    ag_mem_dir = src_repo / ".claude" / "agent-memory" / "sec-reviewer"
    ag_mem_dir.mkdir(parents=True)
    (ag_mem_dir / "findings.md").write_text("Check double-slash path anchors.\n", encoding="utf-8")

    # 3. Skills, legacy commands, subagents, & workspace plugin
    sk_dir = src_repo / ".claude" / "skills" / "deploy-check"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: deploy-check\ndescription: Verify deploy readiness\ncontext: fork\n---\nRun !`pytest` on $ARGUMENTS.\n",
        encoding="utf-8",
    )
    cmd_dir = src_repo / ".claude" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "lint.md").write_text("---\ndescription: Run ruff lint\n---\nLint $ARGUMENTS\n", encoding="utf-8")

    agents_dir = src_repo / ".claude" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "sec-reviewer.md").write_text(
        "---\nname: sec-reviewer\ndescription: Security audit agent\ntools: Read, Grep, Bash\ndisallowedTools: Write\npermissionMode: plan\n---\nAudit diffs.\n",
        encoding="utf-8",
    )

    plug_dir = src_repo / ".claude" / "plugins" / "team-kit"
    (plug_dir / ".claude-plugin").mkdir(parents=True)
    (plug_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "team-kit", "version": "1.0.0"}), encoding="utf-8"
    )
    (plug_dir / "skills" / "triage").mkdir(parents=True)
    (plug_dir / "skills" / "triage" / "SKILL.md").write_text(
        "---\nname: triage\ndescription: Triage issues\n---\nTriage steps.\n", encoding="utf-8"
    )

    # 4. Hooks & 5-tier permissions + additionalDirectories
    extra_dir = tmp_path / "shared_schemas"
    extra_dir.mkdir()
    (src_repo / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "permissions": {
                    "defaultMode": "bypassPermissions",
                    "allow": ["Bash(pytest *)", "mcp__sentry__get_issue"],
                    "ask": ["Bash(git push *)"],
                    "deny": ["Read(./.env)", "WebFetch(domain:evil.example.com)"],
                    "additionalDirectories": [str(extra_dir)],
                },
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "echo ok", "timeout": 15}],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # 5. .mcp.json + ~/.claude.json (local_project & global_user MCPs)
    (src_repo / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "sentry": {
                        "type": "http",
                        "url": "https://mcp.sentry.dev/mcp",
                        "headers": {"Authorization": "Bearer ${SENTRY_TOKEN}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "global-docs": {"type": "stdio", "command": "npx", "args": ["-y", "docs-mcp"]}
                },
                "projects": {
                    real_src: {
                        "mcpServers": {
                            "local-db": {
                                "type": "stdio",
                                "command": "uvx",
                                "args": ["db-mcp"],
                                "env": {"DB_URL": "${DB_URL}"},
                            }
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    sid = generate_uuid4()
    tasks_dir = claude_dir / "tasks" / sid
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "1.json").write_text(
        json.dumps({"id": "1", "subject": "Port env", "description": "", "status": "pending", "blockedBy": []}),
        encoding="utf-8",
    )
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id=sid,
        source_cwd_realpath=real_src,
        source_model="claude-opus-4-6",
        source_effort="high",
        tasks=[TaskChecklistItem(item_id="1", subject="Port env", status="pending")],
        plan_markdown="# Plan\nShip it.\n",
    )

    opts = PortOptions(
        source_vendor="claude",
        target_vendor="claude",
        cwd_realpath=real_src,
        include_global_memory="ephemeral",
        include_user_mcp=True,
    )
    bundle, r_warns = adapter.read_environment(ir, src_roots, opts)
    assert r_warns == []
    assert len(bundle.rules) >= 5  # CLAUDE.md, CLAUDE.local.md, subdir, modular, global
    assert any(m.kind == "auto_index" for m in bundle.memories)
    assert any(m.kind == "topic" for m in bundle.memories)
    assert any(m.kind == "subagent" for m in bundle.memories)
    assert len(bundle.skills) >= 2
    assert len(bundle.subagents) == 1
    assert len(bundle.plugins) >= 1
    assert len(bundle.hooks) == 1
    assert {s.scope for s in bundle.mcp_servers} == {"workspace", "local_project", "global_user"}
    assert bundle.permissions.tier == 4

    # Materialize into a fresh target git repo and verify 5-step pipeline + Tier-4 clamp
    dst_repo = tmp_path / "dst_repo"
    dst_roots = _init_git_repo(dst_repo)
    ids = derive_port_ids(dst_roots, "claude", None, codex_dir, gemini_dir / "config")
    tx = _make_tx(tmp_path / "arch_env", ids, dst_roots.worktree_root)

    # Add a cross-vendor walkthrough memory so _materialize_claude_repo_memory also exercises MEMORY.md fence
    bundle.memories.append(
        MemoryItem(
            logical_name="walkthrough.md",
            content="Verified architecture invariants.",
            sha256="a" * 64,
            kind="walkthrough",
            scope="session",
        )
    )

    env_res = adapter.write_environment(bundle, dst_roots, dst_roots.worktree_root, ids, tx, opts)
    assert len(env_res.manifest_items) > 0
    # Tier-4 must be clamped down to Tier-3 OS sandbox because allow_dangerous_permissions=False
    assert "WARN_DANGEROUS_PERMISSIONS_CLAMPED" in {w.code for w in env_res.warnings}
    assert "--permission-mode" in env_res.cli_flags
    assert "auto" in env_res.cli_flags
    assert "--append-system-prompt-file" in env_res.cli_flags
    assert (dst_repo / ".mcp.json").is_file()
    assert (dst_repo / ".claude" / "settings.local.json").is_file()
    assert (claude_dir / "tasks" / ids.target_session_id / "1.json").is_file()
    assert (claude_dir / "plans" / f"{ids.port_id}-plan.md").is_file()

    # Verify M-R2-1: opts.no_env=True fast-path still runs non-escalating Tier-4 permission clamp!
    no_env_opts = opts.model_copy(update={"no_env": True})
    tx_no_env = _make_tx(tmp_path / "arch_no_env", ids, dst_roots.worktree_root)
    no_env_res = adapter.write_environment(bundle, dst_roots, dst_roots.worktree_root, ids, tx_no_env, no_env_opts)
    assert "WARN_DANGEROUS_PERMISSIONS_CLAMPED" in {w.code for w in no_env_res.warnings}
    assert no_env_res.manifest_items == []


def test_claude_write_session_validates_dag_bijection_and_long_path_bootstrap(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]
    adapter = ClaudeAdapter()

    # Create >200-char target workspace CWD with NO pre-existing hashed dir in ~/.claude/projects/
    deep_seg = "enterprise_platform_monorepo_" * 8
    long_wt = tmp_path / deep_seg / "services" / "payments"
    dst_roots = _init_git_repo(long_wt)
    long_cwd = dst_roots.worktree_root
    assert len(encode_claude_project_slug(long_cwd)) > 200

    ids = derive_port_ids(dst_roots, "claude", None, codex_dir, gemini_dir / "config")
    archive_dir = tmp_path / "archives" / ids.port_uuid
    tx = _make_tx(archive_dir, ids, long_cwd)

    ir = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id=generate_uuid4(),
        source_cwd_realpath=long_cwd,
        title="Payments idempotency key fix",
        turns=[
            # Turn 0: reasoning-only step (must NOT emit empty content: []) + builtin_self_contained tool + trailing tool bridge
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:00:00Z",
                user_kind="human",
                user_text="Search stripe idempotency docs and run pytest.",
                steps=[
                    IRAssistantStep(thinking=["Foreign codex reasoning only"], text="", tool_pairs=[]),
                    IRAssistantStep(
                        thinking=["Now searching web and running pytest"],
                        text="Checking docs and running tests.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="ws_01",
                                call_kind="builtin_self_contained",
                                tool_name="web_search_call",
                                arguments={"query": "stripe idempotency v2"},
                                output_text="",
                                status="ok",
                            ),
                            IRToolPair(
                                call_id="call_abc123",
                                call_kind="function",
                                tool_name="Bash",
                                arguments={"command": "pytest -q"},
                                output_text="4 passed",
                                status="ok",
                            ),
                        ],
                    ),
                ],
            ),
            # Turn 1: clean final prose turn
            IRTurn(
                turn_index=1,
                timestamp="2026-12-11T19:01:00Z",
                user_kind="human",
                user_text="Summarize next step.",
                steps=[
                    IRAssistantStep(
                        thinking=["Foreign thinking must be stripped"],
                        text="Next step is wiring retry middleware.",
                        tool_pairs=[],
                    )
                ],
            ),
        ],
    )

    capsule_path = Path(long_cwd) / ".port_session" / ids.port_id / "capsule.md"
    capsule_md = f"# Ported Session Context Capsule (`{ids.port_id}`)\n\n## 1. Session Lineage\nReady.\n"
    opts = PortOptions(source_vendor="codex", target_vendor="claude", cwd_realpath=long_cwd, no_launch=True)

    # Simulate ephemeral global-memory `--append-system-prompt-file` already present in env_res.cli_flags!
    eph_global_mem = archive_dir / "global-memory.md"
    eph_global_mem.write_text("Global user rule: never force-push main.\n", encoding="utf-8")
    os.chmod(eph_global_mem, 0o600)

    bundle_empty = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id=ir.session_id,
        source_cwd_realpath=long_cwd,
    )
    env_bundle, _ = adapter.read_environment(bundle_empty, dst_roots, opts)
    env_res = adapter.write_environment(env_bundle, dst_roots, long_cwd, ids, tx, opts.model_copy(update={"no_env": True}))
    env_res.cli_flags.extend(["--append-system-prompt-file", str(eph_global_mem)])
    env_res.ephemeral_paths.append(str(eph_global_mem))

    res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, long_cwd, long_cwd, ids, tx, opts)
    adapter.validate_target(res, env_res, capsule_path, long_cwd, long_cwd)

    assert res.strategy_executed == "hybrid"
    assert res.ledger_abs_path is not None
    assert "claude-bootstrap" in res.ledger_abs_path
    assert "INFO_CLAUDE_LONG_PATH_DIRECT_RESUME" in {w.code for w in res.warnings}
    assert stat.S_IMODE(Path(res.ledger_abs_path).stat().st_mode) == 0o600

    # Inspect synthesized JSONL invariants directly
    lines = [json.loads(ln) for ln in Path(res.ledger_abs_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    msg_lines = [r for r in lines if r["type"] in ("user", "assistant")]
    assert msg_lines[0]["parentUuid"] is None
    for idx in range(1, len(msg_lines)):
        assert msg_lines[idx]["parentUuid"] == msg_lines[idx - 1]["uuid"]
        assert msg_lines[idx]["type"] != msg_lines[idx - 1]["type"]
    assert msg_lines[-1]["type"] == "assistant"
    # Zero thinking blocks anywhere in synthesized JSONL
    for r in msg_lines:
        content = r["message"]["content"]
        assert content != [] and content != ""
        if isinstance(content, list):
            assert not any(b.get("type") in ("thinking", "redacted_thinking") for b in content)

    argv = adapter.build_launch_command(ir, res, env_res, capsule_path, long_cwd, ids, opts)
    assert argv[:3] == ["claude", "--resume", res.ledger_abs_path]
    # Must emit EXACTLY ONE --append-system-prompt-file (merging global-memory.md + capsule.md into a 0600 file!)
    assert argv.count("--append-system-prompt-file") == 1
    merged_idx = argv.index("--append-system-prompt-file") + 1
    merged_prompt_file = Path(argv[merged_idx])
    assert merged_prompt_file.is_file()
    assert stat.S_IMODE(merged_prompt_file.stat().st_mode) == 0o600
    merged_txt = merged_prompt_file.read_text(encoding="utf-8")
    assert "never force-push main" in merged_txt
    assert "Ported Session Context Capsule" in merged_txt


def test_claude_write_session_auto_downgrades_hybrid_to_capsule_on_validator_mismatch(
    tmp_path: Path, hermetic_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]
    adapter = ClaudeAdapter()

    wt = tmp_path / "short_repo"
    dst_roots = _init_git_repo(wt)
    real_cwd = dst_roots.worktree_root
    slug = encode_claude_project_slug(real_cwd)
    assert len(slug) <= 200

    # Pre-populate sessions-index.json with an existing session to ensure fallback reverts it cleanly!
    proj_dir = claude_dir / "projects" / slug
    proj_dir.mkdir(parents=True, exist_ok=True)
    idx_path = proj_dir / "sessions-index.json"
    orig_idx_text = json.dumps({"version": 1, "entries": [{"sessionId": "existing-1", "fileMtime": 123}]}, indent=2) + "\n"
    idx_path.write_text(orig_idx_text, encoding="utf-8")

    ids = derive_port_ids(dst_roots, "claude", None, codex_dir, gemini_dir / "config")
    tx = _make_tx(tmp_path / "arch_fb", ids, real_cwd)
    capsule_path = Path(real_cwd) / ".port_session" / ids.port_id / "capsule.md"
    capsule_md = f"# Ported Session Context Capsule (`{ids.port_id}`)\nBody.\n"
    opts = PortOptions(source_vendor="codex", target_vendor="claude", cwd_realpath=real_cwd)

    ir = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id=generate_uuid4(),
        source_cwd_realpath=real_cwd,
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:00:00Z",
                user_kind="human",
                user_text="Hello",
                steps=[IRAssistantStep(text="World")],
            )
        ],
    )

    # First verify normal <=200-char hybrid write succeeds and updates sessions-index.json
    ok_res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, real_cwd, real_cwd, ids, tx, opts)
    assert ok_res.strategy_executed == "hybrid"
    assert (proj_dir / f"{ids.target_session_id}.jsonl").is_file()
    idx_after_ok = json.loads(idx_path.read_text(encoding="utf-8"))
    assert any(e["sessionId"] == ids.target_session_id for e in idx_after_ok["entries"])

    # Now reset index and inject an invalid unsigned `thinking` block into synthesized records to trigger read-back fallback!
    (proj_dir / f"{ids.target_session_id}.jsonl").unlink()
    idx_path.write_text(orig_idx_text, encoding="utf-8")

    orig_synth = adapter._synthesize_jsonl_records

    def _corrupt_synth(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        recs = orig_synth(*args, **kwargs)
        for r in recs:
            if r.get("type") == "assistant":
                r["message"]["content"].insert(0, {"type": "thinking", "thinking": "unsigned!"})
                break
        return recs

    monkeypatch.setattr(adapter, "_synthesize_jsonl_records", _corrupt_synth)

    fb_res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, real_cwd, real_cwd, ids, tx, opts)
    assert fb_res.strategy_executed == "capsule"
    assert fb_res.fallback_reason is not None and "thinking" in fb_res.fallback_reason.lower()
    assert not (proj_dir / f"{ids.target_session_id}.jsonl").exists()
    assert idx_path.read_text(encoding="utf-8") == orig_idx_text

    env_bundle, _ = adapter.read_environment(ir, dst_roots, opts)
    env_res = adapter.write_environment(env_bundle, dst_roots, real_cwd, ids, tx, opts.model_copy(update={"no_env": True}))
    adapter.validate_target(fb_res, env_res, capsule_path, real_cwd, real_cwd)

    argv_fb = adapter.build_launch_command(ir, fb_res, env_res, capsule_path, real_cwd, ids, opts)
    assert argv_fb[:3] == ["claude", "--session-id", ids.target_session_id]
    assert "--append-system-prompt-file" in argv_fb
    assert f"Session ported ({ids.port_id})" in argv_fb[-1]

    # Verify validate_target rejects URL MCP server missing mandatory "type" in .mcp.json (Exit 3)
    (wt / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"bad-http": {"url": "https://example.com/mcp"}}}), encoding="utf-8"
    )
    with pytest.raises(PortSessionError) as exc_info:
        adapter.validate_target(fb_res, env_res, capsule_path, real_cwd, real_cwd)
    assert exc_info.value.code == "ERR_TARGET_VALIDATION_FAILED"
    assert exc_info.value.exit_code == ExitCode.AUTO_ROLLED_BACK


def test_claude_dispose_archive_delete_restore_and_long_path_target_cleanup(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    claude_dir = hermetic_env["claude_dir"]
    port_home = hermetic_env["port_home"]
    adapter = ClaudeAdapter()

    ws = tmp_path / "disp_repo"
    roots = _init_git_repo(ws)
    real_ws = roots.worktree_root
    slug = encode_claude_project_slug(real_ws)
    proj_dir = claude_dir / "projects" / slug

    sid = generate_uuid4()
    u1, a1 = generate_uuid4(), generate_uuid4()
    ledger = proj_dir / f"{sid}.jsonl"
    _write_jsonl(
        ledger,
        [
            {
                "parentUuid": None,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "type": "user",
                "message": {"role": "user", "content": "Archive me safely"},
                "uuid": u1,
                "timestamp": "2026-12-11T12:00:00Z",
            },
            {
                "parentUuid": u1,
                "isSidechain": False,
                "cwd": real_ws,
                "sessionId": sid,
                "type": "assistant",
                "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "Ack."}]},
                "uuid": a1,
                "timestamp": "2026-12-11T12:00:02Z",
            },
        ],
    )
    # Companion artifacts + shared repo Auto Memory (MUST NEVER be deleted!)
    sub_f = proj_dir / sid / "subagents" / "agent-x1.jsonl"
    sub_f.parent.mkdir(parents=True)
    sub_f.write_text('{"isSidechain": true}\n', encoding="utf-8")

    mem_f = proj_dir / "memory" / "MEMORY.md"
    mem_f.parent.mkdir(parents=True)
    mem_f.write_text("# Shared Repo Memory\nKeep forever!\n", encoding="utf-8")

    task_f = claude_dir / "tasks" / sid / "1.json"
    task_f.parent.mkdir(parents=True)
    task_f.write_text('{"id": "1", "subject": "T1", "status": "pending"}\n', encoding="utf-8")

    fh_f = claude_dir / "file-history" / sid / "snap1.bak"
    fh_f.parent.mkdir(parents=True)
    fh_f.write_text("backup content\n", encoding="utf-8")

    todo_f = claude_dir / "todos" / f"{sid}-agent-1.json"
    todo_f.parent.mkdir(parents=True)
    todo_f.write_text("[]\n", encoding="utf-8")

    idx_f = proj_dir / "sessions-index.json"
    idx_f.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {"sessionId": sid, "projectPath": real_ws, "fileMtime": 1000, "customTitle": "orig-title"},
                    {"sessionId": "other-session", "projectPath": real_ws, "fileMtime": 2000},
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    opts = PortOptions(cwd_realpath=real_ws)
    archived_root = port_home / "archived-sources"
    backup_dir = port_home / "archives" / "0193b5e2-0000-7000-8000-000000000001" / "backup" / "source"
    adapter.backup_source(sid, backup_dir, allow_active=False)

    # 1. keep mode -> no-op
    arch_dir_keep, w_keep = adapter.dispose_source(sid, "keep", archived_root, opts)
    assert arch_dir_keep is None and w_keep == []
    assert ledger.is_file()

    # 2. archive mode -> moves artifacts, keeps MEMORY.md & other-session index entry
    arch_dir_str, w_arch = adapter.dispose_source(sid, "archive", archived_root, opts.model_copy(update={"on_source": "archive"}))
    assert arch_dir_str is not None and w_arch == []
    assert not ledger.exists()
    assert not sub_f.exists()
    assert not task_f.exists()
    assert not fh_f.exists()
    assert not todo_f.exists()
    assert mem_f.is_file()  # Shared repo memory preserved!
    idx_entries = json.loads(idx_f.read_text(encoding="utf-8"))["entries"]
    assert [e["sessionId"] for e in idx_entries] == ["other-session"]

    # Restore from archived_source_dir
    disp_arch = SourceDispositionJournal(
        session_id=sid,
        source_cwd_realpath=real_ws,
        mode="archive",
        backup_dir=str(backup_dir),
        archived_source_dir=arch_dir_str,
        target_session_id=generate_uuid4(),
    )
    r_warns = adapter.restore_source(disp_arch)
    assert r_warns == []
    assert ledger.is_file() and sub_f.is_file() and task_f.is_file() and fh_f.is_file() and todo_f.is_file()
    restored_ids = {e["sessionId"] for e in json.loads(idx_f.read_text(encoding="utf-8"))["entries"]}
    assert restored_ids == {sid, "other-session"}

    # 3. delete mode -> unlinks artifacts, keeps MEMORY.md; restore_source recovers from backup_dir!
    del_dir, w_del = adapter.dispose_source(sid, "delete", archived_root, opts.model_copy(update={"on_source": "delete"}))
    assert del_dir is None and w_del == []
    assert not ledger.exists() and not task_f.exists()
    assert mem_f.is_file()

    disp_del = SourceDispositionJournal(
        session_id=sid,
        source_cwd_realpath=real_ws,
        mode="delete",
        backup_dir=str(backup_dir),
        archived_source_dir=None,
        target_session_id=generate_uuid4(),
    )
    r_del_warns = adapter.restore_source(disp_del)
    assert r_del_warns == []
    assert ledger.is_file() and sub_f.is_file() and task_f.is_file() and fh_f.is_file() and todo_f.is_file()

    # 4. cleanup_target_session on >200-char path: globs projects/<sanitized[:200]>-*/<target_session_id>.jsonl
    long_target = tmp_path / ("very_long_monorepo_segment_" * 9) / "app"
    long_target.mkdir(parents=True)
    real_long = canonical_path(long_target)
    long_slug = encode_claude_project_slug(real_long)
    assert len(long_slug) > 200

    target_sid = generate_uuid4()
    claude_hashed_dir = claude_dir / "projects" / f"{long_slug[:200]}-deadbeef"
    target_jsonl = claude_hashed_dir / f"{target_sid}.jsonl"
    tu1, ta1, tu2, ta2 = generate_uuid4(), generate_uuid4(), generate_uuid4(), generate_uuid4()
    _write_jsonl(
        target_jsonl,
        [
            {
                "parentUuid": None,
                "isSidechain": False,
                "cwd": real_long,
                "sessionId": target_sid,
                "type": "user",
                "message": {"role": "user", "content": "Injected turn 1"},
                "uuid": tu1,
                "timestamp": "2026-12-11T20:00:00Z",
            },
            {
                "parentUuid": tu1,
                "isSidechain": False,
                "cwd": real_long,
                "sessionId": target_sid,
                "type": "assistant",
                "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "Reply 1"}]},
                "uuid": ta1,
                "timestamp": "2026-12-11T20:00:01Z",
            },
            {
                "parentUuid": ta1,
                "isSidechain": False,
                "cwd": real_long,
                "sessionId": target_sid,
                "type": "user",
                "message": {"role": "user", "content": "User post-port turn 2"},
                "uuid": tu2,
                "timestamp": "2026-12-11T20:05:00Z",
            },
            {
                "parentUuid": ta1,
                "isSidechain": False,
                "cwd": real_long,
                "sessionId": target_sid,
                "type": "assistant",
                "message": {"id": "m2", "role": "assistant", "content": [{"type": "text", "text": "Reply 2"}]},
                "uuid": ta2,
                "timestamp": "2026-12-11T20:05:02Z",
            },
        ],
    )

    cleanup_journal = RollbackJournalV2(
        port_uuid="0193b5e2-0000-7000-8000-000000000099",
        port_id="ps-0099",
        lifecycle_state="COMPLETED",
        created_at="2026-12-11T20:00:00Z",
        source_vendor="codex",
        target_vendor="claude",
        workdir_realpath=real_long,
        git_worktree=WorktreeJournal(mode="in-place", is_git=False),
        source_disposition=SourceDispositionJournal(
            session_id=sid,
            source_cwd_realpath=real_ws,
            mode="keep",
            backup_dir=str(backup_dir),
            target_session_id=target_sid,
            target_injected_turns=1,  # Only 1 turn was injected, now has 2!
        ),
    )

    # Without force, modified target session (>1 turn) is preserved with a warning
    c_warns_preserve = adapter.cleanup_target_session(cleanup_journal, force=False)
    assert target_jsonl.is_file()
    assert len(c_warns_preserve) >= 1

    # With force=True (or when unmodified), globbed >200-char hashed ledger is unlinked cleanly!
    c_warns_force = adapter.cleanup_target_session(cleanup_journal, force=True)
    assert c_warns_force == []
    assert not target_jsonl.exists()
