"""Comprehensive TDD tests for Google Antigravity (`agy` v1.5.29) adapter (`adapters/agy.py`)."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from port_session.adapters.agy import AgyAdapter
from port_session.adapters.base import VendorAdapter
from port_session.models import (
    EnvironmentBundle,
    ExitCode,
    HookItem,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    PluginItem,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
    RuleItem,
    SkillItem,
    SourceDispositionJournal,
    SubagentItem,
    WorktreeJournal,
)
from port_session.transactions import TransactionManager
from port_session.utils.paths import canonical_path, derive_port_ids, resolve_git_roots
try:
    from tests.conftest import git_run
except ModuleNotFoundError:
    from conftest import git_run  # type: ignore[no-redef]


def _sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def _ls_http_harness(handler_cls: type[BaseHTTPRequestHandler]) -> Iterator[tuple[str, AgyAdapter]]:
    """Serve real HTTP/1.1 BaseHTTPRequestHandler over loopback TCP, or kernel socketpair under Seatbelt."""
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_allowed = False
    try:
        probe.settimeout(0.2)
        probe.connect(("127.0.0.1", server.server_port))
        tcp_allowed = True
    except PermissionError:
        tcp_allowed = False
    finally:
        probe.close()

    if tcp_allowed:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"127.0.0.1:{server.server_port}", AgyAdapter()
        finally:
            server.shutdown()
            server.server_close()
    else:
        server.server_close()
        threads: list[threading.Thread] = []

        def _pair_factory(host: str, port: int, timeout: float) -> socket.socket:
            c_sock, s_sock = socket.socketpair()
            c_sock.settimeout(timeout)
            s_sock.settimeout(timeout)

            def _serve() -> None:
                try:
                    handler_cls(s_sock, (host, port), None)  # type: ignore[arg-type]
                finally:
                    s_sock.close()

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            threads.append(t)
            return c_sock

        try:
            yield "127.0.0.1:42100", AgyAdapter(socket_factory=_pair_factory)
        finally:
            for t in threads:
                t.join(timeout=1.0)


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    git_run(repo, "add", "README.md")
    git_run(repo, "commit", "-m", "init")
    return Path(canonical_path(repo))


def _seed_summaries_db(db_path: Path, rows: list[dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                step_count INTEGER,
                last_modified_time TEXT,
                workspace_uris TEXT,
                status TEXT,
                source TEXT,
                project_id TEXT,
                agent_name TEXT,
                parent_conversation_id TEXT,
                nesting_depth INTEGER,
                not_fully_idle INTEGER,
                killed INTEGER,
                last_user_input_time TEXT,
                last_user_input_step_index INTEGER,
                app_data_dir TEXT,
                group_id TEXT
            )
            """
        )
        for r in rows:
            conn.execute(
                """
                INSERT OR REPLACE INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, status, source, project_id, agent_name,
                    parent_conversation_id, nesting_depth, not_fully_idle, killed,
                    last_user_input_time, last_user_input_step_index, app_data_dir, group_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["conversation_id"],
                    r.get("title", "Session Title"),
                    r.get("preview", "Preview text"),
                    r.get("step_count", 4),
                    r.get("last_modified_time", "2026-12-11T17:35:00Z"),
                    json.dumps(r.get("workspace_uris", [])),
                    r.get("status", "IDLE"),
                    r.get("source", "CLI"),
                    r.get("project_id", "default-cli-project"),
                    r.get("agent_name", ""),
                    r.get("parent_conversation_id", ""),
                    r.get("nesting_depth", 0),
                    r.get("not_fully_idle", 0),
                    r.get("killed", 0),
                    r.get("last_user_input_time", "2026-12-11T17:33:46Z"),
                    r.get("last_user_input_step_index", 0),
                    r["app_data_dir"],
                    r.get("group_id", ""),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_conv_sqlite_with_wal(conv_db: Path, conv_id: str, keep_wal: bool = False) -> sqlite3.Connection | None:
    conv_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(conv_db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, payload TEXT)")
    conn.execute("INSERT OR REPLACE INTO steps (idx, payload) VALUES (0, ?)", (f"step0-{conv_id}",))
    conn.commit()
    if keep_wal:
        conn.execute("INSERT OR REPLACE INTO steps (idx, payload) VALUES (1, ?)", ("wal-frame-live",))
        conn.commit()
        return conn
    conn.close()
    return None


def _write_transcript_lines(log_file: Path, steps: list[dict[str, Any]], age_sec: float = 10.0) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(json.dumps(s) for s in steps) + "\n"
    log_file.write_text(payload, encoding="utf-8")
    if age_sec > 0:
        ts = time.time() - age_sec
        os.utime(log_file, (ts, ts))


def test_agy_protocol_conformance_and_detect_cli_version(
    hermetic_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = AgyAdapter()
    assert isinstance(adapter, VendorAdapter)
    assert adapter.vendor == "agy"
    assert adapter.detect_cli_version() == "1.5.29"

    monkeypatch.setenv("PATH", "/nonexistent")
    assert adapter.detect_cli_version() is None


def test_agy_discovery_uri_filter_prefix_disambiguation_and_eperm_guard(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    ws_repo = _init_git_repo(tmp_path / "ws_main")
    other_repo = _init_git_repo(tmp_path / "ws_other")
    gemini_dir = hermetic_env["gemini_dir"]
    app_data = gemini_dir / "antigravity-cli"

    cli_conv_id = "7b401ce9-10e1-4ea0-baa2-678179370b4b"
    ambig_conv_id = "7b409999-2222-4ea0-baa2-111111111111"
    subagent_id = "sub00001-10e1-4ea0-baa2-678179370b4b"
    killed_id = "dead0001-10e1-4ea0-baa2-678179370b4b"
    ide_id = "ide00001-10e1-4ea0-baa2-678179370b4b"

    for cid in (cli_conv_id, ambig_conv_id, subagent_id, killed_id, ide_id):
        _write_transcript_lines(
            app_data / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl",
            [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T17:33:46Z", "content": "hi"}],
        )

    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [
            {
                "conversation_id": cli_conv_id,
                "title": "Main CLI Task",
                "preview": "Implement AgyAdapter",
                "last_modified_time": "2026-12-11T18:00:00Z",
                "workspace_uris": [ws_repo.as_uri()],
                "app_data_dir": str(app_data),
                "parent_conversation_id": "",
                "killed": 0,
            },
            {
                "conversation_id": ambig_conv_id,
                "title": "Other Workspace CLI Task",
                "last_modified_time": "2026-12-11T17:00:00Z",
                "workspace_uris": [other_repo.as_uri()],
                "app_data_dir": str(app_data),
                "parent_conversation_id": "",
                "killed": 0,
            },
            {
                "conversation_id": subagent_id,
                "title": "Spawned Subagent",
                "workspace_uris": [ws_repo.as_uri()],
                "app_data_dir": str(app_data),
                "parent_conversation_id": cli_conv_id,
                "killed": 0,
            },
            {
                "conversation_id": killed_id,
                "title": "Deleted Thread",
                "workspace_uris": [ws_repo.as_uri()],
                "app_data_dir": str(app_data),
                "parent_conversation_id": "",
                "killed": 1,
            },
            {
                "conversation_id": ide_id,
                "title": "IDE Surface Thread",
                "workspace_uris": [ws_repo.as_uri()],
                "app_data_dir": str(gemini_dir / "antigravity-ide"),
                "parent_conversation_id": "",
                "killed": 0,
            },
        ],
    )

    adapter = AgyAdapter()
    sessions = adapter.discover_sessions(cwd_realpath=str(ws_repo))
    assert len(sessions) == 1
    assert sessions[0].session_id == cli_conv_id
    assert sessions[0].title == "Main CLI Task"
    assert sessions[0].cwd_realpath == str(ws_repo)

    all_sessions = adapter.discover_sessions(cwd_realpath=None, include_all=True)
    assert [s.session_id for s in all_sessions] == [cli_conv_id, ambig_conv_id]

    # Ambiguous prefix '7b40' matches both cli_conv_id and ambig_conv_id -> ERR_AMBIGUOUS_SESSION_PREFIX
    with pytest.raises(PortSessionError) as exc_ambig:
        adapter.read_session("7b40")
    assert exc_ambig.value.code == "ERR_AMBIGUOUS_SESSION_PREFIX"
    assert exc_ambig.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # Unambiguous prefix '7b401c' resolves cleanly to cli_conv_id
    ir_pref, _ = adapter.read_session("7b401c")
    assert ir_pref.session_id == cli_conv_id

    # Fallback path heuristic when conversation_summaries.db is absent
    (gemini_dir / "config" / "conversation_summaries.db").unlink()
    heur_id = "ca257b46-aca0-482d-ba60-452e0caccf77"
    _write_transcript_lines(
        app_data / "brain" / heur_id / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T19:00:00Z", "content": "check repo"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-11T19:00:01Z",
                "tool_calls": [{"name": "read_file", "args": {"Path": str(ws_repo / "README.md")}}],
            },
            {"step_index": 2, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-11T19:00:02Z", "content": "# Test Repo"},
        ],
    )
    fallback_sessions = adapter.discover_sessions(cwd_realpath=str(ws_repo))
    assert any(s.session_id == heur_id for s in fallback_sessions)

    # Inside-agy sandbox EPERM guard -> ERR_SANDBOX_HOST_REQUIRED
    db_file = gemini_dir / "config" / "conversation_summaries.db"
    _seed_summaries_db(db_file, [])
    db_file.chmod(0o000)
    try:
        if os.geteuid() != 0:
            with pytest.raises(PortSessionError) as exc_eperm:
                adapter.discover_sessions(cwd_realpath=str(ws_repo))
            assert exc_eperm.value.code == "ERR_SANDBOX_HOST_REQUIRED"
            assert exc_eperm.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    finally:
        db_file.chmod(0o600)


def test_agy_check_liveness_ls_http_db_tasks_and_active_gate(
    tmp_path: Path, hermetic_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_repo = _init_git_repo(tmp_path / "ws_live")
    gemini_dir = hermetic_env["gemini_dir"]
    app_data = gemini_dir / "antigravity-cli"
    conv_id = "11112222-3333-4444-8555-666677778888"

    log_path = app_data / "brain" / conv_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    _write_transcript_lines(
        log_path,
        [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T17:00:00Z", "content": "ping"}],
    )
    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [{"conversation_id": conv_id, "workspace_uris": [ws_repo.as_uri()], "app_data_dir": str(app_data), "status": "IDLE"}],
    )

    adapter = AgyAdapter()
    assert adapter.check_liveness(conv_id).status == "IDLE"

    # 1. Live LS GetConversation returning RUN_STATE_RUNNING -> LIVE_FOREGROUND
    ls_state = {"runState": "RUN_STATE_RUNNING"}

    class _LSHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            assert self.headers.get("x-antigravity-csrf-token") == "secret-csrf"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"state": ls_state}).encode("utf-8"))

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    with _ls_http_harness(_LSHandler) as (ls_addr, ls_adapter):
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", ls_addr)
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "secret-csrf")
        rep_ls = ls_adapter.check_liveness(conv_id)
        assert rep_ls.status == "LIVE_FOREGROUND"

        with pytest.raises(PortSessionError) as exc_active:
            ls_adapter.read_session(conv_id, allow_active=False)
        assert exc_active.value.code == "ERR_SOURCE_SESSION_ACTIVE"
        assert exc_active.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "")

    # 2. Active background task file in brain/<id>/.system_generated/tasks/ -> LIVE_BACKGROUND_TASK
    task_log = app_data / "brain" / conv_id / ".system_generated" / "tasks" / "task-2.log"
    task_log.parent.mkdir(parents=True, exist_ok=True)
    task_log.write_text("running background build...\n", encoding="utf-8")

    rep_bg = adapter.check_liveness(conv_id)
    assert rep_bg.status == "LIVE_BACKGROUND_TASK"
    assert rep_bg.has_background_tasks is True

    ir_live, warns_live = adapter.read_session(conv_id, allow_active=True)
    warn_codes = {w.code for w in warns_live}
    assert "WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT" in warn_codes
    assert "WARN_ORPHAN_BACKGROUND_TASK" in warn_codes
    assert ir_live.session_id == conv_id


def test_agy_transcript_reader_dereferences_step_overflow_and_preserves_system_messages(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    ws_repo = _init_git_repo(tmp_path / "ws_reader")
    gemini_dir = hermetic_env["gemini_dir"]
    app_data = gemini_dir / "antigravity-cli"
    cli_conv_id = "7b401ce9-10e1-4ea0-baa2-678179370b4b"
    brain_dir = app_data / "brain" / cli_conv_id

    # Seed WAL-backed SQLite conversation DB so backup_source checkpoints WAL into clean single-file .db
    wal_conn = _seed_conv_sqlite_with_wal(app_data / "conversations" / f"{cli_conv_id}.db", cli_conv_id, keep_wal=True)
    try:
        # Backdate WAL mtime so idle session check passes cleanly while WAL still holds step 1 frame
        wal_file = app_data / "conversations" / f"{cli_conv_id}.db-wal"
        if wal_file.is_file():
            old_ts = os.path.getmtime(wal_file) - 30.0
            os.utime(wal_file, (old_ts, old_ts))

        # Seed step overflow file for step 2
        overflow_file = brain_dir / ".system_generated" / "steps" / "2" / "output.txt"
        overflow_file.parent.mkdir(parents=True, exist_ok=True)
        full_overflow_text = "FULL_OVERFLOW_HEADER\n" + ("line-detail\n" * 40) + "FULL_OVERFLOW_FOOTER"
        overflow_file.write_text(full_overflow_text, encoding="utf-8")

        steps = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-11T17:33:46Z",
                "content": (
                    "<USER_REQUEST>\nAudit workspace and run async suite.\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-11T09:33:46-08:00.\n</ADDITIONAL_METADATA>\n"
                    "<USER_SETTINGS_CHANGE>\nMode changed\n</USER_SETTINGS_CHANGE>"
                ),
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-11T17:33:47Z",
                "model": "gemini-4-carbon-medium",
                "thinking": "Checking files, backgrounding tests, and testing error/cleared handling.",
                "content": "Running inspection tools now.",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": str(ws_repo / "README.md")}},
                    {"name": "run_command", "args": {"CommandLine": "pytest -q", "WaitMsBeforeAsync": 500}},
                    {"name": "run_command", "args": {"CommandLine": "false", "WaitMsBeforeAsync": 500}},
                    {"name": "view_file", "args": {"Path": "old.txt"}},
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-11T17:33:48Z",
                "content": f"The tool's output was truncated due to being too long. You can find the full output in a file at {overflow_file.as_uri()}",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-11T17:33:49Z",
                "content": f"Tool is running as a background task with task id: {cli_conv_id}/task-3",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "ERROR",
                "created_at": "2026-12-11T17:33:50Z",
                "content": "Command exited with code 1.",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "CLEARED",
                "created_at": "2026-12-11T17:33:51Z",
            },
            {
                "step_index": 6,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-11T17:34:10Z",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                    f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T17:34:10Z sender={cli_conv_id}/task-3 "
                    "priority=MESSAGE_PRIORITY_HIGH content=Background pytest passed (18 passed)\n</SYSTEM_MESSAGE>"
                ),
            },
            {
                "step_index": 7,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-11T17:34:12Z",
                "model": "gemini-4-carbon-medium",
                "thought": "Summarizing task completion.",
                "content": "All 18 tests passed.",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": "dangling.py", "Target": "a", "Replacement": "b"}}
                ],
            },
        ]
        _write_transcript_lines(brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl", steps)

        # Seed brain artifacts: task.md, implementation_plan.md, walkthrough.md
        (brain_dir / "task.md").write_text(
            "# Tasks\n- [x] Seed DB\n- [/] Parse transcript *(blockedBy: 1)*\n- [ ] Ship release\n",
            encoding="utf-8",
        )
        (brain_dir / "implementation_plan.md").write_text("# Plan\nStep 1: TDD\n", encoding="utf-8")
        (brain_dir / "walkthrough.md").write_text("# Walkthrough\nVerified overflow dereferencing.\n", encoding="utf-8")

        _seed_summaries_db(
            gemini_dir / "config" / "conversation_summaries.db",
            [
                {
                    "conversation_id": cli_conv_id,
                    "title": "Overflow & System Msg Session",
                    "workspace_uris": [ws_repo.as_uri()],
                    "app_data_dir": str(app_data),
                    "status": "IDLE",
                }
            ],
        )

        backup_dir = tmp_path / "backup_source"
        adapter = AgyAdapter()
        ir, warns = adapter.read_session(cli_conv_id, backup_dir=backup_dir, allow_active=False)
    finally:
        if wal_conn is not None:
            wal_conn.close()

    # Verify USER_INPUT unwrapping (no wrapper XML tags leaked)
    assert ir.turns[0].user_kind == "human"
    assert ir.turns[0].user_text == "Audit workspace and run async suite."
    assert "<ADDITIONAL_METADATA>" not in ir.turns[0].user_text

    # Verify 4 positional GENERIC tool results + dereferenced overflow output
    step0 = ir.turns[0].steps[0]
    assert len(step0.tool_pairs) == 4
    assert "FULL_OVERFLOW_HEADER" in step0.tool_pairs[0].output_text
    assert "FULL_OVERFLOW_FOOTER" in step0.tool_pairs[0].output_text
    assert step0.tool_pairs[0].status == "ok"
    assert step0.tool_pairs[1].status == "running_detached"
    assert step0.tool_pairs[2].status == "error"
    assert step0.tool_pairs[3].status == "cleared"

    # Verify SYSTEM_MESSAGE preserved as system_notification turn & dangling tool repaired
    assert any(t.user_kind == "system_notification" and "18 passed" in t.user_text for t in ir.turns)
    assert ir.turns[-1].steps[0].tool_pairs[0].status == "interrupted_repaired"
    w_codes = {w.code for w in warns}
    assert "WARN_CLEARED_TOOL_OUTPUT" in w_codes
    assert "WARN_DANGLING_TOOL_REPAIRED" in w_codes

    # Verify task.md & implementation_plan.md parsed into IR
    assert [t.status for t in ir.tasks] == ["completed", "in_progress", "pending"]
    assert ir.tasks[1].blocked_by == ["1"]
    assert ir.plan_markdown is not None and "Step 1: TDD" in ir.plan_markdown

    # Verify WAL-checkpointed single-file SQLite backup contains WAL frame step 1
    bak_db = backup_dir / "conversations" / f"{cli_conv_id}.db"
    assert bak_db.is_file()
    chk_conn = sqlite3.connect(str(bak_db))
    try:
        rows = chk_conn.execute("SELECT idx, payload FROM steps ORDER BY idx").fetchall()
        assert rows == [(0, f"step0-{cli_conv_id}"), (1, "wal-frame-live")]
    finally:
        chk_conn.close()
    assert (backup_dir / "conversation_summary.json").is_file()
    assert (backup_dir / "brain" / cli_conv_id / "walkthrough.md").is_file()

    # Verify fallback to truncated transcript.jsonl with JSONDecodeError guard
    trunc_id = "22223333-4444-4555-8666-777788889999"
    _write_transcript_lines(
        app_data / "brain" / trunc_id / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T18:00:00Z", "content": "test trunc"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-11T18:00:01Z",
                "truncated_fields": ["tool_calls"],
                "tool_calls": [
                    {
                        "name": "write_file",
                        "args": {
                            "Path": '"/tmp/a.txt"',
                            "ArtifactMetadata": '{"Summary": "abc\n<truncated 400 bytes>\n',
                        },
                    }
                ],
            },
            {"step_index": 2, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-11T18:00:02Z", "content": "ok"},
        ],
    )
    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [{"conversation_id": trunc_id, "workspace_uris": [ws_repo.as_uri()], "app_data_dir": str(app_data)}],
    )
    ir_trunc, warns_trunc = adapter.read_session(trunc_id)
    assert any(w.code == "WARN_SOURCE_TRANSCRIPT_TRUNCATED" for w in warns_trunc)
    parsed_args = ir_trunc.turns[0].steps[0].tool_calls if hasattr(ir_trunc.turns[0].steps[0], "tool_calls") else ir_trunc.turns[0].steps[0].tool_pairs[0].arguments
    assert parsed_args["Path"] == "/tmp/a.txt"
    assert "_truncated_raw" in parsed_args["ArtifactMetadata"]


def test_agy_read_environment_write_session_and_validate_target_64char_mcp_zero_ps_variables(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    src_repo = _init_git_repo(tmp_path / "src_ws")
    dst_repo = _init_git_repo(tmp_path / "dst_ws")
    gemini_dir = hermetic_env["gemini_dir"]
    app_data = gemini_dir / "antigravity-cli"
    conv_id = "7b401ce9-10e1-4ea0-baa2-678179370b4b"

    # Seed source workspace rules, skills, subagents, plugins (.agents/plugins & .antigravity-plugin), hooks
    (src_repo / "GEMINI.md").write_text("# Workspace Gemini Rule\nAlways run pytest.\n", encoding="utf-8")
    (src_repo / "AGENTS.md").write_text("# Workspace Agents Rule\nKeep functions typed.\n", encoding="utf-8")
    rules_dir = src_repo / ".agents" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "ts-style.md").write_text(
        '---\ntrigger: glob\nglobs: "**/*.ts, **/*.tsx"\ndescription: "TS style"\n---\nUse strict types.\n',
        encoding="utf-8",
    )
    # Invalid rule missing trigger frontmatter should be skipped per Antigravity loader contract
    (rules_dir / "broken-no-trigger.md").write_text("No frontmatter trigger here.\n", encoding="utf-8")

    sk_dir = src_repo / ".agents" / "skills" / "deploy-check"
    sk_dir.mkdir(parents=True, exist_ok=True)
    (sk_dir / "SKILL.md").write_text(
        '---\nname: deploy-check\ndescription: "Verify deployment readiness."\n---\nRun smoke suite.\n',
        encoding="utf-8",
    )

    ag_dir = src_repo / ".agents" / "agents"
    ag_dir.mkdir(parents=True, exist_ok=True)
    (ag_dir / "reviewer.md").write_text(
        '---\nname: reviewer\ndescription: "Code reviewer"\nsubagent: true\nmainAgent: false\nmodel: inherit\ntools:\n  - read_file\n---\nReview diffs.\n',
        encoding="utf-8",
    )

    # Workspace plugin 1: standard .agents/plugins/team-kit/plugin.json + mcp_config.json + hooks.json
    p1_dir = src_repo / ".agents" / "plugins" / "team-kit"
    p1_dir.mkdir(parents=True, exist_ok=True)
    (p1_dir / "plugin.json").write_text(
        '// JSONC comment\n{"name": "team-kit", "version": "1.0.0", "description": "Team plugin"}\n',
        encoding="utf-8",
    )
    (p1_dir / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "atlassian-jira-enterprise-server": {
                        "command": "npx",
                        "args": ["-y", "@acme/jira-mcp"],
                        "env": {"JIRA_HOST": "${JIRA_HOST}"},
                    },
                    "remote-sentry-enterprise": {
                        "url": "https://mcp.sentry.io/mcp",
                        "headers": {"Authorization": "Bearer ${SENTRY_AUTH_TOKEN}"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (p1_dir / "hooks.json").write_text(
        json.dumps(
            {
                "team-guard": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [{"type": "command", "command": "echo '{\"decision\":\"allow\"}'"}],
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    # Alternate Agent Plugins 1.1.0 layout (.antigravity-plugin/plugin.json + mcp.json)
    p2_dir = src_repo / ".agents" / "plugins" / "alt-plug"
    (p2_dir / ".antigravity-plugin").mkdir(parents=True, exist_ok=True)
    (p2_dir / ".antigravity-plugin" / "plugin.json").write_text(
        json.dumps({"name": "alt-plug", "version": "1.1.0", "description": "Alt layout"}),
        encoding="utf-8",
    )
    (p2_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"docs-http": {"url": "https://docs.example.com/mcp"}}}),
        encoding="utf-8",
    )

    # Workspace .agents/hooks.json
    (src_repo / ".agents" / "hooks.json").write_text(
        json.dumps(
            {
                "ws-hooks": {
                    "enabled": True,
                    "SessionStart": [{"type": "command", "command": "echo '{}'"}],
                }
            }
        ),
        encoding="utf-8",
    )

    # Global memory, user MCP, & settings.json (Tier 1 default prompt-before-edit)
    (gemini_dir / "GEMINI.md").write_text(
        "# Global Rules\nBe terse.\n\n## Gemini Added Memories\n- Ticket prefix is APPS.\n",
        encoding="utf-8",
    )
    (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
    (gemini_dir / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"user-personal-mcp": {"command": "npx", "args": ["-y", "personal-mcp"]}}}),
        encoding="utf-8",
    )
    app_data.mkdir(parents=True, exist_ok=True)
    (app_data / "settings.json").write_text(
        json.dumps(
            {
                "agentMode": "",
                "permissions": {
                    "allow": ["command(git status)", "read_url(docs.python.org)"],
                    "deny": ["command(rm -rf)"],
                },
            }
        ),
        encoding="utf-8",
    )

    # Brain walkthrough + scratch + transcript
    brain_dir = app_data / "brain" / conv_id
    (brain_dir / "scratch").mkdir(parents=True, exist_ok=True)
    (brain_dir / "walkthrough.md").write_text("# Walkthrough\nArchitecture verified.\n", encoding="utf-8")
    (brain_dir / "scratch" / "notes.md").write_text("Scratch finding 1.\n", encoding="utf-8")
    _write_transcript_lines(
        brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl",
        [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T17:33:46Z", "content": "port env"}],
    )
    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [{"conversation_id": conv_id, "workspace_uris": [src_repo.as_uri()], "app_data_dir": str(app_data)}],
    )

    adapter = AgyAdapter()
    ir, _ = adapter.read_session(conv_id)
    src_roots = resolve_git_roots(str(src_repo))
    dst_roots = resolve_git_roots(str(dst_repo))

    opts = PortOptions(
        source_vendor="agy",
        target_vendor="agy",
        cwd_realpath=str(dst_repo),
        include_global_memory="ephemeral",
        include_user_mcp=True,
        yes=True,
    )
    src_bundle, _ = adapter.read_environment(ir, src_roots, opts)
    assert len(src_bundle.memories) >= 3  # walkthrough + scratch + global memory
    assert len(src_bundle.rules) >= 3  # GEMINI.md + AGENTS.md + ts-style.md (+ global rule)
    assert not any("broken-no-trigger" in r.logical_name for r in src_bundle.rules)
    assert len(src_bundle.skills) == 1
    assert len(src_bundle.subagents) == 1
    assert len(src_bundle.plugins) == 2
    assert src_bundle.permissions.tier == 1

    # Materialize into dst_repo via AgyAdapter.write_environment + write_session + validate_target
    ids = derive_port_ids(dst_roots, "agy", None, hermetic_env["codex_dir"], gemini_dir / "config")
    archive_root = hermetic_env["port_home"] / "archives" / ids.port_uuid
    tx = TransactionManager(archive_root, ids)
    tx.initialize(
        RollbackJournalV2(
            port_uuid=ids.port_uuid,
            port_id=ids.port_id,
            created_at="2026-12-12T00:00:00Z",
            source_vendor="agy",
            target_vendor="agy",
            workdir_realpath=str(dst_repo),
            git_worktree=WorktreeJournal(mode="in-place", is_git=True, main_checkout_root=str(dst_repo)),
            source_disposition=SourceDispositionJournal(
                session_id=conv_id,
                source_cwd_realpath=str(src_repo),
                mode="keep",
                backup_dir=str(archive_root / "backup" / "source"),
                target_session_id=ids.target_session_id,
            ),
        )
    )

    env_res = adapter.write_environment(src_bundle, dst_roots, str(dst_repo), ids, tx, opts)
    capsule_path = dst_repo / ".port_session" / ids.port_id / "capsule.md"
    capsule_md = f"# Ported Session Context Capsule (`{ids.port_id}`)\n\n## 1. Session Lineage\n- ok\n"
    ses_res = adapter.write_session(
        ir, ir.turns, capsule_md, capsule_path, str(dst_repo), str(dst_repo), ids, tx, opts
    )

    assert ses_res.strategy_executed == "capsule"
    assert ses_res.target_session_id == ids.target_session_id
    assert not (app_data / "conversations" / f"{ids.target_session_id}.db").exists()

    # Validate 3-plugin partition: ps-<hex> (zero variables!), pv-<hex> (variables HTTP MCP), pu-<hex> (user MCP + ephemeral global mem)
    assert set(env_res.agy_plugin_ids) == {ids.port_id, ids.agy_pv_id, ids.agy_pu_id}
    ps_mcp = json.loads((dst_repo / ".agents" / "plugins" / ids.port_id / "mcp_config.json").read_text(encoding="utf-8"))
    for srv_key, srv_val in ps_mcp["mcpServers"].items():
        assert len(srv_key) <= 14
        assert "variables" not in srv_val

    pv_mcp = json.loads((dst_repo / ".agents" / "plugins" / ids.agy_pv_id / "mcp_config.json").read_text(encoding="utf-8"))
    assert any("variables" in v for v in pv_mcp["mcpServers"].values())

    pu_dir = gemini_dir / "config" / "plugins" / ids.agy_pu_id
    assert pu_dir.is_dir()
    assert (pu_dir / "rules" / "AGENTS.md").is_file()

    # Pure-Python offline validate_target succeeds
    adapter.validate_target(ses_res, env_res, capsule_path, str(dst_repo), str(dst_repo))

    # Launch command includes -i referencing capsule.md and 0600 --settings with "agentMode": "" (no silent auto escalation!)
    argv = adapter.build_launch_command(ir, ses_res, env_res, capsule_path, str(dst_repo), ids, opts)
    assert argv[0] == "agy"
    assert argv[1] == "-i"
    assert f".port_session/{ids.port_id}/capsule.md" in argv[2]
    assert "--mode" not in argv  # Tier 1 must use agentMode:"" in --settings instead of --mode auto!
    assert "--sandbox" in argv
    settings_idx = argv.index("--settings")
    settings_path = Path(argv[settings_idx + 1])
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o600
    settings_json = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings_json["agentMode"] == ""

    # Negative validation check: injecting `variables` into ps-<hex> MUST fail with ERR_TARGET_VALIDATION_FAILED (Exit 3)
    bad_ps_mcp = dict(ps_mcp)
    first_srv = next(iter(bad_ps_mcp["mcpServers"]))
    bad_ps_mcp["mcpServers"][first_srv] = {
        **bad_ps_mcp["mcpServers"][first_srv],
        "variables": [{"name": "LEAKED_VAR", "title": "bad"}],
    }
    (dst_repo / ".agents" / "plugins" / ids.port_id / "mcp_config.json").write_text(
        json.dumps(bad_ps_mcp), encoding="utf-8"
    )
    with pytest.raises(PortSessionError) as exc_val:
        adapter.validate_target(ses_res, env_res, capsule_path, str(dst_repo), str(dst_repo))
    assert exc_val.value.code == "ERR_TARGET_VALIDATION_FAILED"
    assert exc_val.value.exit_code == ExitCode.AUTO_ROLLED_BACK


def test_agy_validate_target_catches_rule_skill_and_64char_mcp_violations(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    dst_repo = _init_git_repo(tmp_path / "dst_invalid")
    dst_roots = resolve_git_roots(str(dst_repo))
    ids = derive_port_ids(dst_roots, "agy", None, hermetic_env["codex_dir"], hermetic_env["gemini_dir"] / "config")
    archive_root = hermetic_env["port_home"] / "archives" / ids.port_uuid
    tx = TransactionManager(archive_root, ids)
    tx.initialize(
        RollbackJournalV2(
            port_uuid=ids.port_uuid,
            port_id=ids.port_id,
            created_at="2026-12-12T00:00:00Z",
            source_vendor="claude",
            target_vendor="agy",
            workdir_realpath=str(dst_repo),
            git_worktree=WorktreeJournal(mode="in-place", is_git=True, main_checkout_root=str(dst_repo)),
            source_disposition=SourceDispositionJournal(
                session_id="31f3f224-f440-41ac-9244-b27ff054116d",
                source_cwd_realpath=str(dst_repo),
                mode="keep",
                backup_dir=str(archive_root / "backup" / "source"),
                target_session_id=ids.target_session_id,
            ),
        )
    )
    opts = PortOptions(
        source_vendor="claude",
        target_vendor="agy",
        cwd_realpath=str(dst_repo),
        target_model="gemini-4-carbon-medium",
        target_effort="high",
        yes=True,
    )
    bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        src_roots=dst_roots,
        permissions=PermissionProfile(tier=0),
    )
    adapter = AgyAdapter()
    env_res = adapter.write_environment(bundle, dst_roots, str(dst_repo), ids, tx, opts)
    cap_path = dst_repo / ".port_session" / ids.port_id / "capsule.md"
    from port_session.models import SessionIR

    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        source_cwd_realpath=str(dst_repo),
    )
    ses_res = adapter.write_session(ir, [], "# Capsule\nok\n", cap_path, str(dst_repo), str(dst_repo), ids, tx, opts)
    adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))

    argv_plan = adapter.build_launch_command(ir, ses_res, env_res, cap_path, str(dst_repo), ids, opts)
    assert "--mode" in argv_plan and argv_plan[argv_plan.index("--mode") + 1] == "plan"
    assert "--model" in argv_plan and "gemini-4-carbon-medium" in argv_plan
    assert "--effort" in argv_plan and "high" in argv_plan

    # 1. SKILL.md name != folder.name fails validation
    bad_skill = dst_repo / ".agents" / "skills" / "folder-a"
    bad_skill.mkdir(parents=True, exist_ok=True)
    (bad_skill / "SKILL.md").write_text('---\nname: folder-b\ndescription: "mismatch"\n---\nhi\n', encoding="utf-8")
    with pytest.raises(PortSessionError) as exc_sk:
        adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))
    assert exc_sk.value.code == "ERR_TARGET_VALIDATION_FAILED"
    (bad_skill / "SKILL.md").unlink()
    bad_skill.rmdir()

    # 2. .agents/rules/ps-*.md > 24,000 bytes fails validation
    rules_dir = dst_repo / ".agents" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    oversized_rule = rules_dir / f"{ids.port_id}-huge.md"
    oversized_rule.write_text("---\ntrigger: always_on\ndescription: x\n---\n" + ("A" * 24_500), encoding="utf-8")
    with pytest.raises(PortSessionError) as exc_rl:
        adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))
    assert exc_rl.value.code == "ERR_TARGET_VALIDATION_FAILED"
    oversized_rule.unlink()

    # 3. MCP server key > 14 chars inside ps-<hex> fails 64-char prefix budget validation
    ps_dir = dst_repo / ".agents" / "plugins" / ids.port_id
    ps_dir.mkdir(parents=True, exist_ok=True)
    (ps_dir / "plugin.json").write_text(json.dumps({"name": ids.port_id, "version": "0.1.0"}), encoding="utf-8")
    (ps_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"overly-long-mcp-server-identifier": {"command": "echo"}}}),
        encoding="utf-8",
    )
    env_res.agy_plugin_ids.append(ids.port_id)
    with pytest.raises(PortSessionError) as exc_mcp:
        adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))
    assert exc_mcp.value.code == "ERR_TARGET_VALIDATION_FAILED"


def test_agy_dispose_and_restore_source_ls_vs_offline_and_db_busy_guard(
    tmp_path: Path, hermetic_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_repo = _init_git_repo(tmp_path / "ws_disp")
    gemini_dir = hermetic_env["gemini_dir"]
    app_data = gemini_dir / "antigravity-cli"
    conv_id = "99998888-7777-4666-8555-444433332222"

    conv_db = app_data / "conversations" / f"{conv_id}.db"
    _seed_conv_sqlite_with_wal(conv_db, conv_id, keep_wal=False)
    brain_dir = app_data / "brain" / conv_id
    _write_transcript_lines(
        brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl",
        [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T17:00:00Z", "content": "dispose test"}],
    )
    summary_db = gemini_dir / "config" / "conversation_summaries.db"
    _seed_summaries_db(
        summary_db,
        [{"conversation_id": conv_id, "workspace_uris": [ws_repo.as_uri()], "app_data_dir": str(app_data)}],
    )

    adapter = AgyAdapter()
    backup_dir = tmp_path / "phase1a_backup"
    adapter.backup_source(conv_id, backup_dir)
    arch_root = hermetic_env["port_home"] / "archived-sources"

    # 1. Live LS archive & unarchive via Connect HTTP+JSON UpdateConversation
    ls_calls: list[dict[str, Any]] = []

    class _UpdateLSHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            ls_calls.append({"path": self.path, "body": body})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    with _ls_http_harness(_UpdateLSHandler) as (ls_addr, ls_adapter):
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", ls_addr)
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-tok")
        opts_ls = PortOptions(cwd_realpath=str(ws_repo), on_source="archive", yes=True)
        arch_dir_ls, warns_ls = ls_adapter.dispose_source(conv_id, "archive", arch_root, opts_ls)
        assert arch_dir_ls is None and warns_ls == []
        assert ls_calls[-1]["path"].endswith("/UpdateConversation")
        assert ls_calls[-1]["body"] == {"conversationId": conv_id, "annotations": {"archived": True}}

        disp_ls = SourceDispositionJournal(
            session_id=conv_id,
            source_cwd_realpath=str(ws_repo),
            mode="archive",
            backup_dir=str(backup_dir),
            archived_source_dir=None,
            target_session_id="0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
        )
        ls_adapter.restore_source(disp_ls)
        assert ls_calls[-1]["body"] == {"conversationId": conv_id, "annotations": {"archived": False}}

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "")

    # 2. Offline unconfirmed headless archive -> safely downgraded to keep with WARN_AGY_OFFLINE_ARCHIVE_KEPT
    opts_unconfirmed = PortOptions(
        cwd_realpath=str(ws_repo),
        on_source="archive",
        confirm_offline_agy_archive=False,
        interactive_tty=False,
        yes=True,
    )
    arch_dir_kept, warns_kept = adapter.dispose_source(conv_id, "archive", arch_root, opts_unconfirmed)
    assert arch_dir_kept is None
    assert any(w.code == "WARN_AGY_OFFLINE_ARCHIVE_KEPT" for w in warns_kept)
    assert conv_db.is_file() and brain_dir.is_dir()

    # 3. Offline confirmed archive (--confirm-offline-agy-archive) -> snapshots to archived-sources/agy/<id> & cleans source
    opts_confirmed = PortOptions(
        cwd_realpath=str(ws_repo),
        on_source="archive",
        confirm_offline_agy_archive=True,
        yes=True,
    )
    arch_dir_off, warns_off = adapter.dispose_source(conv_id, "archive", arch_root, opts_confirmed)
    assert warns_off == []
    assert arch_dir_off is not None
    assert Path(arch_dir_off).is_dir()
    assert stat.S_IMODE(Path(arch_dir_off).stat().st_mode) == 0o700
    assert not conv_db.exists()
    assert not brain_dir.exists()
    assert adapter.discover_sessions(cwd_realpath=str(ws_repo)) == []

    disp_off = SourceDispositionJournal(
        session_id=conv_id,
        source_cwd_realpath=str(ws_repo),
        mode="archive",
        backup_dir=str(backup_dir),
        archived_source_dir=arch_dir_off,
        target_session_id="0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
    )

    # 4. ERR_AGY_DB_BUSY guard when live write lock is held on conversation_summaries.db
    lock_conn = sqlite3.connect(str(summary_db))
    lock_conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(PortSessionError) as exc_busy:
            adapter.restore_source(disp_off)
        assert exc_busy.value.code == "ERR_AGY_DB_BUSY"
        assert exc_busy.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    finally:
        lock_conn.rollback()
        lock_conn.close()

    # 5. Once DB lock is released, restore_source restores .db, brain/<id>/, and summary row cleanly
    restore_warns = adapter.restore_source(disp_off)
    assert restore_warns == []
    assert conv_db.is_file()
    assert (brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl").is_file()
    assert not Path(arch_dir_off).exists()
    restored_sessions = adapter.discover_sessions(cwd_realpath=str(ws_repo))
    assert len(restored_sessions) == 1 and restored_sessions[0].session_id == conv_id


def test_agy_c1_c2_i1_no_env_rollback_active_disposition_dry_run_and_expose_archive(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    dst_repo = _init_git_repo(tmp_path / "dst_no_env")
    dst_roots = resolve_git_roots(str(dst_repo))
    gemini_dir = hermetic_env["gemini_dir"]
    app_data = gemini_dir / "antigravity-cli"
    conv_id = "aaaa1111-2222-4333-8444-555566667777"

    conv_db = app_data / "conversations" / f"{conv_id}.db"
    _seed_conv_sqlite_with_wal(conv_db, conv_id, keep_wal=False)
    brain_dir = app_data / "brain" / conv_id
    _write_transcript_lines(
        brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl",
        [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T17:00:00Z", "content": "hi"}],
    )
    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [{"conversation_id": conv_id, "workspace_uris": [dst_repo.as_uri()], "app_data_dir": str(app_data)}],
    )

    adapter = AgyAdapter()
    ir, _ = adapter.read_session(conv_id)
    ids = derive_port_ids(dst_roots, "agy", None, hermetic_env["codex_dir"], gemini_dir / "config")
    archive_root = hermetic_env["port_home"] / "archives" / ids.port_uuid
    tx = TransactionManager(archive_root, ids)
    tx.initialize(
        RollbackJournalV2(
            port_uuid=ids.port_uuid,
            port_id=ids.port_id,
            created_at="2026-12-12T00:00:00Z",
            source_vendor="agy",
            target_vendor="agy",
            workdir_realpath=str(dst_repo),
            git_worktree=WorktreeJournal(mode="in-place", is_git=True, main_checkout_root=str(dst_repo)),
            source_disposition=SourceDispositionJournal(
                session_id=conv_id,
                source_cwd_realpath=str(dst_repo),
                mode="keep",
                backup_dir=str(archive_root / "backup" / "source"),
                target_session_id=ids.target_session_id,
            ),
        )
    )

    # C1 + I1: --no-env with --expose-archive emits --add-dir + warning, AND rollback removes .port_session/ 100%!
    opts_no_env = PortOptions(
        source_vendor="agy",
        target_vendor="agy",
        cwd_realpath=str(dst_repo),
        no_env=True,
        expose_archive=True,
        yes=True,
    )
    bundle = EnvironmentBundle(source_vendor="agy", source_session_id=conv_id, src_roots=dst_roots)
    env_res = adapter.write_environment(bundle, dst_roots, str(dst_repo), ids, tx, opts_no_env)
    assert any(w.code == "WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX" for w in env_res.warnings)

    cap_path = dst_repo / ".port_session" / ids.port_id / "capsule.md"
    ses_res = adapter.write_session(ir, [], "# Capsule\nok\n", cap_path, str(dst_repo), str(dst_repo), ids, tx, opts_no_env)
    argv = adapter.build_launch_command(ir, ses_res, env_res, cap_path, str(dst_repo), ids, opts_no_env)
    assert "--add-dir" in argv and canonical_path(archive_root) in argv
    assert cap_path.is_file()

    tx.transition("COMPLETED")
    TransactionManager.execute_rollback(ids.port_id, {"agy": adapter}, hermetic_env["port_home"])
    assert not (dst_repo / ".port_session").exists()

    # C2: allow_active rejects archive & delete with ERR_ACTIVE_DISPOSITION_FORBIDDEN, and dry_run never mutates disk
    arch_root = hermetic_env["port_home"] / "archived-sources"
    for bad_mode in ("archive", "delete"):
        with pytest.raises(PortSessionError) as exc_forbid:
            adapter.dispose_source(
                conv_id,
                bad_mode,  # type: ignore[arg-type]
                arch_root,
                PortOptions(cwd_realpath=str(dst_repo), on_source=bad_mode, allow_active=True, yes=True),  # type: ignore[arg-type]
            )
        assert exc_forbid.value.code == "ERR_ACTIVE_DISPOSITION_FORBIDDEN"
        assert exc_forbid.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    dry_arch, dry_warns = adapter.dispose_source(
        conv_id,
        "delete",
        arch_root,
        PortOptions(cwd_realpath=str(dst_repo), on_source="delete", dry_run=True, yes=True),
    )
    assert dry_arch is None and dry_warns == []
    assert conv_db.is_file() and brain_dir.is_dir()


def test_agy_i2_validate_target_plugin_cli_concrete_64char_mcp_and_ws_hooks_json(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    dst_repo = _init_git_repo(tmp_path / "dst_i2")
    dst_roots = resolve_git_roots(str(dst_repo))
    ids = derive_port_ids(dst_roots, "agy", None, hermetic_env["codex_dir"], hermetic_env["gemini_dir"] / "config")
    archive_root = hermetic_env["port_home"] / "archives" / ids.port_uuid
    tx = TransactionManager(archive_root, ids)
    tx.initialize(
        RollbackJournalV2(
            port_uuid=ids.port_uuid,
            port_id=ids.port_id,
            created_at="2026-12-12T00:00:00Z",
            source_vendor="claude",
            target_vendor="agy",
            workdir_realpath=str(dst_repo),
            git_worktree=WorktreeJournal(mode="in-place", is_git=True, main_checkout_root=str(dst_repo)),
            source_disposition=SourceDispositionJournal(
                session_id="31f3f224-f440-41ac-9244-b27ff054116d",
                source_cwd_realpath=str(dst_repo),
                mode="keep",
                backup_dir=str(archive_root / "backup" / "source"),
                target_session_id=ids.target_session_id,
            ),
        )
    )
    opts = PortOptions(source_vendor="claude", target_vendor="agy", cwd_realpath=str(dst_repo), yes=True)
    bundle = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        src_roots=dst_roots,
        mcp_servers=[MCPServerItem(name="srv1", scope="workspace", transport="stdio", command="echo", sha256="a" * 64)],
        permissions=PermissionProfile(
            tier=1,
            rules=[
                PermissionRule(
                    decision="allow",
                    kind="mcp_tool",
                    target_expr="srv1/extremely_long_concrete_mcp_tool_identifier_exceeding_sixty_four_chars",
                )
            ],
        ),
    )
    adapter = AgyAdapter()
    env_res = adapter.write_environment(bundle, dst_roots, str(dst_repo), ids, tx, opts)
    cap_path = dst_repo / ".port_session" / ids.port_id / "capsule.md"
    from port_session.models import SessionIR

    ir = SessionIR(source_vendor="claude", source_cli_version="2.1.7", session_id="31f3f224-f440-41ac-9244-b27ff054116d", source_cwd_realpath=str(dst_repo))
    ses_res = adapter.write_session(ir, [], "# Capsule\nok\n", cap_path, str(dst_repo), str(dst_repo), ids, tx, opts)

    # 1. Concrete mcp(...) tool exceeding 64-char limit fails validate_target
    with pytest.raises(PortSessionError) as exc_tool64:
        adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))
    assert exc_tool64.value.code == "ERR_TARGET_VALIDATION_FAILED"

    # Fix --settings permissions to short tool name so baseline passes
    settings_p = Path(env_res.cli_flags[env_res.cli_flags.index("--settings") + 1])
    settings_p.write_text(json.dumps({"agentMode": "", "permissions": {"allow": ["mcp(srv1/ping)"]}}), encoding="utf-8")
    os.chmod(settings_p, 0o600)
    adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))

    # 2. Malformed .agents/hooks.json fails validate_target
    ws_hooks = dst_repo / ".agents" / "hooks.json"
    ws_hooks.write_text("{broken json", encoding="utf-8")
    with pytest.raises(PortSessionError) as exc_wh:
        adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))
    assert exc_wh.value.code == "ERR_TARGET_VALIDATION_FAILED"
    ws_hooks.unlink()

    # 3. agy plugin validate --strict --json returning error finding fails validate_target (note finding passes!)
    agy_shim = hermetic_env["mock_bin"] / "agy"
    agy_shim.write_text(
        '#!/bin/sh\nif [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then\n'
        '  echo \'{"findings": [{"severity": "note", "message": "no logo"}]}\'\n  exit 0\nfi\necho "agy 1.5.29"\n',
        encoding="utf-8",
    )
    agy_shim.chmod(0o755)
    adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))

    agy_shim.write_text(
        '#!/bin/sh\nif [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then\n'
        '  echo \'{"findings": [{"severity": "error", "message": "bad plugin schema"}]}\'\n  exit 0\nfi\necho "agy 1.5.29"\n',
        encoding="utf-8",
    )
    agy_shim.chmod(0o755)
    with pytest.raises(PortSessionError) as exc_pv:
        adapter.validate_target(ses_res, env_res, cap_path, str(dst_repo), str(dst_repo))
    assert exc_pv.value.code == "ERR_TARGET_VALIDATION_FAILED"


def test_agy_i3_i4_liveness_lsof_mtime_overflow_gate_custom_env_and_restore_integrity(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    ws_repo = _init_git_repo(tmp_path / "ws_i3_i4")
    gemini_dir = hermetic_env["gemini_dir"]
    custom_app_data = tmp_path / "custom_root" / "antigravity-cli"
    conv_id = "bbbb2222-3333-4444-8555-666677778888"
    brain_dir = custom_app_data / "brain" / conv_id
    conv_db = custom_app_data / "conversations" / f"{conv_id}.db"
    _seed_conv_sqlite_with_wal(conv_db, conv_id, keep_wal=False)

    # Seed step 2 overflow + step 4 reading a doc that merely mentions step 2's overflow URI
    ov2 = brain_dir / ".system_generated" / "steps" / "2" / "output.txt"
    ov2.parent.mkdir(parents=True, exist_ok=True)
    ov2.write_text("STEP2_OVERFLOW_ONLY", encoding="utf-8")

    log_file = brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl"
    _write_transcript_lines(
        log_file,
        [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-11T17:00:00Z", "content": "audit"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-11T17:00:01Z",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": f"pytest {ws_repo}/tests"}},
                    {"name": "read_file", "args": {"Path": "report.md"}},
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-11T17:00:02Z",
                "content": f"The tool's output was truncated due to being too long. See {ov2.as_uri()}",
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-11T17:00:03Z",
                "content": f"# Report\nPreviously inspected {ov2.as_uri()} in step 2.",
            },
        ],
        age_sec=0.0,
    )
    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [{"conversation_id": conv_id, "workspace_uris": [], "app_data_dir": str(custom_app_data), "status": "RUNNING"}],
    )

    adapter = AgyAdapter()
    # M1 + CommandLine CWD fallback
    disc = adapter.discover_sessions(cwd_realpath=str(ws_repo))
    assert len(disc) == 1 and disc[0].liveness == "LIVE_FOREGROUND"

    # Reset DB status to IDLE; fresh transcript mtime < 3.0s -> RECENT_WRITE_LOCK
    _seed_summaries_db(
        gemini_dir / "config" / "conversation_summaries.db",
        [{"conversation_id": conv_id, "workspace_uris": [ws_repo.as_uri()], "app_data_dir": str(custom_app_data), "status": "IDLE"}],
    )
    assert adapter.check_liveness(conv_id).status == "RECENT_WRITE_LOCK"

    # Backdate transcript mtime -> IDLE; then hold open write FD via child process -> LIVE_FOREGROUND via lsof
    old_t = time.time() - 15.0
    os.utime(log_file, (old_t, old_t))
    assert adapter.check_liveness(conv_id).status == "IDLE"

    writer_proc = subprocess.Popen(
        [sys.executable, "-c", f"import time; fh = open({str(conv_db)!r}, 'a'); time.sleep(10)"]
    )
    try:
        time.sleep(0.25)
        assert adapter.check_liveness(conv_id).status == "LIVE_FOREGROUND"
    finally:
        writer_proc.terminate()
        writer_proc.wait(timeout=3)

    # Verify I4.1: step 3 output mentioning ov2 URI is NOT clobbered with STEP2_OVERFLOW_ONLY
    ir, _ = adapter.read_session(conv_id)
    assert ir.turns[0].steps[0].tool_pairs[0].output_text == "STEP2_OVERFLOW_ONLY"
    assert ir.turns[0].steps[0].tool_pairs[1].output_text.startswith("# Report\nPreviously inspected")

    # Verify I4.2: custom app_data_dir walkthrough/settings, import_user_plugins, & global skill fallbacks
    (brain_dir / "walkthrough.md").write_text("# Custom AppData Walkthrough\n", encoding="utf-8")
    (custom_app_data / "settings.json").write_text(json.dumps({"agentMode": "plan"}), encoding="utf-8")
    u_plug = gemini_dir / "config" / "plugins" / "global-helper"
    u_plug.mkdir(parents=True, exist_ok=True)
    (u_plug / "plugin.json").write_text(json.dumps({"name": "global-helper", "version": "1.0.0"}), encoding="utf-8")
    g_sk1 = gemini_dir / "skills" / "shared-sk"
    g_sk1.mkdir(parents=True, exist_ok=True)
    (g_sk1 / "SKILL.md").write_text('---\nname: shared-sk\ndescription: "Gemini wins"\n---\ngemini\n', encoding="utf-8")
    g_sk2 = hermetic_env["home"] / ".agents" / "skills" / "shared-sk"
    g_sk2.mkdir(parents=True, exist_ok=True)
    (g_sk2 / "SKILL.md").write_text('---\nname: shared-sk\ndescription: "Agents loses"\n---\nagents\n', encoding="utf-8")

    env_b, _ = adapter.read_environment(
        ir,
        resolve_git_roots(str(ws_repo)),
        PortOptions(
            cwd_realpath=str(ws_repo),
            import_user_plugins=True,
            include_global_skills=True,
            yes=True,
        ),
    )
    assert env_b.permissions.tier == 0
    assert any(m.kind == "walkthrough" for m in env_b.memories)
    assert any(p.name == "global-helper" and p.scope == "global" for p in env_b.plugins)
    assert [s.description for s in env_b.skills if s.name == "shared-sk"] == ["Gemini wins"]

    # Verify I4.3: restore_source verifies source-state.json SHA-256 & filters unknown summary columns
    bak_d = tmp_path / "bak_i4"
    adapter.backup_source(conv_id, bak_d)
    # Tamper with backed-up walkthrough.md -> checksum mismatch before mutating target
    (bak_d / "brain" / conv_id / "walkthrough.md").write_text("tampered!", encoding="utf-8")
    disp_tampered = SourceDispositionJournal(
        session_id=conv_id,
        source_cwd_realpath=str(ws_repo),
        mode="delete",
        backup_dir=str(bak_d),
        target_session_id="0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
    )
    with pytest.raises(PortSessionError) as exc_chk:
        adapter.restore_source(disp_tampered)
    assert exc_chk.value.code == "ERR_RESTORE_CHECKSUM_MISMATCH"

    # Re-backup clean state, inject extra column into summary JSON + recompute digest -> PRAGMA table_info filters safely
    bak_schema = tmp_path / "bak_schema"
    state_s = adapter.backup_source(conv_id, bak_schema)
    sum_json_p = bak_schema / "conversation_summary.json"
    sum_obj = json.loads(sum_json_p.read_text(encoding="utf-8"))
    sum_obj["future_unknown_col"] = "ignored_on_existing_schema"
    sum_raw = json.dumps(sum_obj, indent=2, sort_keys=True) + "\n"
    sum_json_p.write_text(sum_raw, encoding="utf-8")
    state_s["files"]["conversation_summary.json"] = _sha256_str(sum_raw)
    (bak_schema / "source-state.json").write_text(json.dumps(state_s, indent=2) + "\n", encoding="utf-8")
    assert adapter.restore_source(
        SourceDispositionJournal(
            session_id=conv_id,
            source_cwd_realpath=str(ws_repo),
            mode="delete",
            backup_dir=str(bak_schema),
            target_session_id="0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
        )
    ) == []


def test_agy_relative_app_data_dir_and_blob_raw_summary_roundtrip(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    """Real agy 1.5.29 stores app_data_dir='antigravity-cli' (relative to ~/.gemini) and raw_summary BLOB bytes."""
    ws_repo = _init_git_repo(tmp_path / "live_agy_repo")
    conv_id = "2955a669-740a-434a-9eb0-8fc5a9bec6be"
    gdir = hermetic_env["gemini_dir"]
    app_data = gdir / "antigravity-cli"
    logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_f = logs_dir / "transcript_full.jsonl"
    log_f.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Remember NEBULA-6154"}) + "\n"
        + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "RECORDED NEBULA-6154"}) + "\n",
        encoding="utf-8",
    )
    past = time.time() - 30.0
    os.utime(log_f, (past, past))

    sum_db = app_data / "conversation_summaries.db"
    conn = sqlite3.connect(str(sum_db))
    raw_blob = b"\n\x12Remember NEBULA-6154\x10\x02"
    try:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                last_modified_time TEXT,
                workspace_uris TEXT,
                status TEXT,
                parent_conversation_id TEXT,
                not_fully_idle INTEGER,
                killed INTEGER,
                app_data_dir TEXT,
                raw_summary BLOB
            )
            """
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conv_id,
                "",
                "Remember NEBULA-6154",
                "2026-12-12 06:42:33.570207+00:00",
                json.dumps([ws_repo.as_uri()]),
                "CASCADE_RUN_STATUS_IDLE",
                "",
                0,
                0,
                "antigravity-cli",
                raw_blob,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    adapter = AgyAdapter()
    found = adapter.discover_sessions(str(ws_repo))
    assert [s.session_id for s in found] == [conv_id]

    bak_dir = tmp_path / "bak_blob"
    ir, _ = adapter.read_session(conv_id, backup_dir=bak_dir)
    assert len(ir.turns) == 1
    assert "NEBULA-6154" in ir.turns[0].steps[0].text

    # Delete row and brain dir, then restore_source -> app_data_dir resolves under ~/.gemini and raw_summary stays bytes!
    shutil.rmtree(app_data / "brain" / conv_id)
    conn2 = sqlite3.connect(str(sum_db))
    conn2.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (conv_id,))
    conn2.commit()
    conn2.close()

    disp = SourceDispositionJournal(
        session_id=conv_id,
        source_cwd_realpath=str(ws_repo),
        mode="delete",
        backup_dir=str(bak_dir),
        target_session_id="0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
    )
    assert adapter.restore_source(disp) == []
    assert (app_data / "brain" / conv_id / ".system_generated" / "logs" / "transcript_full.jsonl").is_file()
    conn3 = sqlite3.connect(str(sum_db))
    restored_row = conn3.execute(
        "SELECT app_data_dir, raw_summary FROM conversation_summaries WHERE conversation_id = ?", (conv_id,)
    ).fetchone()
    conn3.close()
    assert restored_row is not None
    assert restored_row[0] == "antigravity-cli"
    assert restored_row[1] == raw_blob

    # Verify CASCADE_RUN_STATUS_RUNNING liveness, coexisting config/ DB restore routing, and doctor() summary DB check!
    from port_session.orchestrator import Orchestrator
    doc_rep = Orchestrator().doctor(str(ws_repo))
    assert doc_rep["sqlite_ro"].get("agy_summaries") is True

    # Create a decoy config/conversation_summaries.db alongside antigravity-cli/conversation_summaries.db
    decoy_db = gdir / "config" / "conversation_summaries.db"
    _seed_summaries_db(decoy_db, [])
    bak_coexist = tmp_path / "bak_coexist"
    adapter.backup_source(conv_id, bak_coexist)

    conn_run = sqlite3.connect(str(sum_db))
    conn_run.execute("UPDATE conversation_summaries SET status = 'CASCADE_RUN_STATUS_RUNNING' WHERE conversation_id = ?", (conv_id,))
    conn_run.commit()
    conn_run.close()
    assert adapter.check_liveness(conv_id).status == "LIVE_FOREGROUND"
    assert adapter.discover_sessions(str(ws_repo))[0].liveness == "LIVE_FOREGROUND"

    # Delete from antigravity-cli/conversation_summaries.db and restore -> restores to originating antigravity-cli DB, not decoy!
    conn_del = sqlite3.connect(str(sum_db))
    conn_del.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (conv_id,))
    conn_del.commit()
    conn_del.close()
    adapter.restore_source(
        SourceDispositionJournal(
            session_id=conv_id,
            source_cwd_realpath=str(ws_repo),
            mode="delete",
            backup_dir=str(bak_coexist),
            target_session_id="0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
        )
    )
    conn_chk = sqlite3.connect(str(sum_db))
    assert conn_chk.execute("SELECT COUNT(*) FROM conversation_summaries WHERE conversation_id = ?", (conv_id,)).fetchone()[0] == 1
    conn_chk.close()
