"""TDD test suite for OpenAI Codex CLI Adapter (CodexAdapter — SPEC-01, SPEC-02, SPEC-03, ARCH-01 §5)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from conftest import git_run
from agentic_venv.adapters.base import VendorAdapter
from agentic_venv.adapters.codex import CodexAdapter
from agentic_venv.models import (
    EnvWriteResult,
    ExitCode,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
    SessionIR,
    SourceDispositionJournal,
    WorktreeJournal,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.utils.paths import canonical_path, derive_port_ids, resolve_git_roots


def _init_codex_state_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            model_provider TEXT NOT NULL DEFAULT 'openai',
            cwd TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            sandbox_policy TEXT NOT NULL DEFAULT '{"type":"workspace-write"}',
            approval_mode TEXT NOT NULL DEFAULT 'on-request',
            tokens_used INTEGER NOT NULL DEFAULT 0,
            has_user_event INTEGER NOT NULL DEFAULT 1,
            archived INTEGER NOT NULL DEFAULT 0,
            archived_at INTEGER,
            git_sha TEXT,
            git_branch TEXT,
            git_origin_url TEXT,
            cli_version TEXT NOT NULL DEFAULT '0.174.0',
            first_user_message TEXT NOT NULL DEFAULT '',
            memory_mode TEXT NOT NULL DEFAULT 'enabled',
            model TEXT,
            reasoning_effort TEXT,
            created_at_ms INTEGER,
            updated_at_ms INTEGER,
            preview TEXT NOT NULL DEFAULT '',
            recency_at INTEGER NOT NULL DEFAULT 0,
            recency_at_ms INTEGER NOT NULL DEFAULT 0,
            history_mode TEXT NOT NULL DEFAULT 'legacy',
            name TEXT,
            originator TEXT DEFAULT 'codex_cli_rs',
            attached_thread_parent_id TEXT
        );
        CREATE TABLE IF NOT EXISTS backfill_state (
            id INTEGER PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'idle',
            last_watermark TEXT NOT NULL DEFAULT '',
            last_success_at INTEGER,
            updated_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS thread_spawn_edges (
            parent_thread_id TEXT NOT NULL,
            child_thread_id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'completed'
        );
        CREATE TABLE IF NOT EXISTS thread_dynamic_tools (
            thread_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            schema_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    conn.commit()
    return conn


def _init_memories_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS stage1_outputs (
            thread_id TEXT PRIMARY KEY,
            source_updated_at INTEGER NOT NULL DEFAULT 0,
            raw_memory TEXT NOT NULL,
            rollout_summary TEXT NOT NULL,
            rollout_slug TEXT NOT NULL,
            generated_at INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    return conn


def _init_goals_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS thread_goals (
            thread_id TEXT NOT NULL,
            goal_id TEXT PRIMARY KEY,
            objective TEXT NOT NULL,
            status TEXT NOT NULL,
            token_budget INTEGER,
            tokens_used INTEGER DEFAULT 0,
            time_used_seconds INTEGER DEFAULT 0,
            created_at_ms INTEGER DEFAULT 0,
            updated_at_ms INTEGER DEFAULT 0
        );
        """
    )
    conn.commit()
    return conn


def _init_queue_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS queued_items (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            queue_order INTEGER NOT NULL DEFAULT 0,
            created_at_ms INTEGER NOT NULL DEFAULT 0,
            updated_at_ms INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    return conn


def _write_rollout(
    codex_dir: Path,
    rel_path: str,
    session_id: str,
    cwd: str,
    prompt: str = "Fix auth refresh race",
    reply: str = "Patched token refresh lock.",
    source: Any = "cli",
    ts: str = "2026-03-10T12:00:00.000Z",
    extra_lines: list[dict[str, Any]] | None = None,
) -> Path:
    p = codex_dir / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    lines: list[dict[str, Any]] = [
        {
            "timestamp": ts,
            "type": "session_meta",
            "payload": {
                "id": session_id,
                "session_id": session_id,
                "timestamp": ts,
                "cwd": cwd,
                "originator": "codex_cli_rs",
                "cli_version": "0.174.0",
                "source": source,
                "model_provider": "openai",
                "base_instructions": None,
                "git": {"commit_hash": "abc1234", "branch": "feat/auth", "repository_url": None},
            },
        },
        {
            "timestamp": ts,
            "type": "turn_context",
            "payload": {
                "turn_id": "turn_1",
                "cwd": cwd,
                "approval_policy": "on-request",
                "model": "gpt-5.4",
                "effort": "high",
                "summary": "auto",
                "sandbox_policy": {"type": "workspace-write", "network_access": False},
            },
        },
        {
            "timestamp": ts,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
        {
            "timestamp": ts,
            "type": "event_msg",
            "payload": {"type": "user_message", "message": prompt},
        },
    ]
    if extra_lines is not None:
        lines.extend(extra_lines)
    else:
        lines.extend(
            [
                {
                    "timestamp": ts,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": reply}],
                    },
                },
                {
                    "timestamp": ts,
                    "type": "event_msg",
                    "payload": {"type": "agent_message", "message": reply},
                },
            ]
        )
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    old_epoch = 1_773_144_000
    os.utime(p, (old_epoch, old_epoch))
    return p


def _make_tx_and_ids(tmp_path: Path, repo_dir: Path, dst: str = "codex") -> tuple[TransactionManager, Any, Path]:
    roots = resolve_git_roots(str(repo_dir))
    codex_dir = Path(os.environ["CODEX_HOME"])
    agy_cfg = Path(os.environ["HOME"]) / ".gemini" / "config"
    ids = derive_port_ids(roots, dst, None, codex_dir, agy_cfg)  # type: ignore[arg-type]
    archive_root = Path(os.environ["HOME"]) / ".port_session" / "archives" / ids.port_uuid
    tx = TransactionManager(archive_root, ids)
    journal = RollbackJournalV2(
        port_uuid=ids.port_uuid,
        port_id=ids.port_id,
        created_at="2026-12-11T19:00:00Z",
        source_vendor="claude",
        target_vendor="codex",
        workdir_realpath=canonical_path(repo_dir),
        git_worktree=WorktreeJournal(mode="in-place", is_git=roots.is_git),
        source_disposition=SourceDispositionJournal(
            session_id="31f3f224-f440-41ac-9244-b27ff054116d",
            source_cwd_realpath=canonical_path(repo_dir),
            mode="keep",
            backup_dir=str(archive_root / "backup" / "source"),
            target_session_id=ids.target_session_id,
        ),
    )
    tx.initialize(journal)
    return tx, ids, archive_root


def test_codex_protocol_and_detect_cli_version(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = CodexAdapter()
    assert isinstance(adapter, VendorAdapter)
    assert adapter.vendor == "codex"
    assert adapter.detect_cli_version() == "0.174.0"

    monkeypatch.setenv("PATH", "/nonexistent")
    assert adapter.detect_cli_version() is None


def test_codex_ro_backup_discovery_and_post_watermark_rollout_scan(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    real_repo = tmp_path / "real_repo"
    real_repo.mkdir()
    symlink_repo = tmp_path / "symlink_repo"
    symlink_repo.symlink_to(real_repo)
    repo_cwd = canonical_path(symlink_repo)

    other_repo = tmp_path / "other_repo"
    other_repo.mkdir()

    indexed_cli_uuid = "01950000-0000-7000-8000-000000000001"
    indexed_exec_uuid = "01950000-0000-7000-8000-000000000002"
    subagent_parent_uuid = "01950000-0000-7000-8000-000000000003"
    subagent_edge_uuid = "01950000-0000-7000-8000-000000000004"
    archived_uuid = "01950000-0000-7000-8000-000000000005"
    empty_prev_uuid = "01950000-0000-7000-8000-000000000006"
    pre_wm_unindexed_uuid = "01950000-0000-7000-8000-000000000007"
    unindexed_post_wm_uuid = "01950000-0000-7000-8000-000000000008"
    other_cwd_uuid = "01950000-0000-7000-8000-000000000009"

    r_cli = _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-00-00-{indexed_cli_uuid}.jsonl",
        indexed_cli_uuid,
        repo_cwd,
    )
    r_exec = _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-05-00-{indexed_exec_uuid}.jsonl",
        indexed_exec_uuid,
        repo_cwd,
        source="exec",
    )
    r_sub1 = _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-06-00-{subagent_parent_uuid}.jsonl",
        subagent_parent_uuid,
        repo_cwd,
    )
    r_sub2 = _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-07-00-{subagent_edge_uuid}.jsonl",
        subagent_edge_uuid,
        repo_cwd,
    )
    r_arch = _write_rollout(
        codex_dir,
        f"archived_sessions/rollout-2026-03-10T09-00-00-{archived_uuid}.jsonl",
        archived_uuid,
        repo_cwd,
    )
    r_empty = _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-08-00-{empty_prev_uuid}.jsonl",
        empty_prev_uuid,
        repo_cwd,
    )
    # Unindexed rollout BEFORE watermark -> ignored
    _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-09-00-{pre_wm_unindexed_uuid}.jsonl",
        pre_wm_unindexed_uuid,
        repo_cwd,
    )
    # Unindexed rollout AFTER watermark (using symlinked cwd to test realpath normalization!) -> discovered
    _write_rollout(
        codex_dir,
        f"sessions/2026/03/11/rollout-2026-03-11T15-00-00-{unindexed_post_wm_uuid}.jsonl",
        unindexed_post_wm_uuid,
        str(symlink_repo),
        prompt="Post-watermark unindexed prompt",
        ts="2026-03-11T15:00:00.000Z",
    )
    # Different workspace post-watermark rollout
    _write_rollout(
        codex_dir,
        f"sessions/2026/03/11/rollout-2026-03-11T16-00-00-{other_cwd_uuid}.jsonl",
        other_cwd_uuid,
        canonical_path(other_repo),
        prompt="Other workspace session",
        ts="2026-03-11T16:00:00.000Z",
    )

    watermark = "sessions/2026/03/10/rollout-2026-03-10T12-00-00-ffffffff-ffff-7fff-8fff-ffffffffffff.jsonl"
    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    conn.execute("INSERT INTO backfill_state (id, status, last_watermark) VALUES (1, 'idle', ?)", (watermark,))
    # Note updated_at_ms IS NULL on indexed_cli_uuid -> tests COALESCE(updated_at_ms, updated_at * 1000)
    conn.executemany(
        """
        INSERT INTO threads (
            id, rollout_path, created_at, updated_at, updated_at_ms, recency_at_ms,
            source, cwd, title, preview, archived, attached_thread_parent_id, git_branch
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (indexed_cli_uuid, str(r_cli), 1773136800, 1773136800, None, 1773136800000, "cli", repo_cwd, "CLI Task", "Fix auth refresh race", 0, None, "feat/auth"),
            (indexed_exec_uuid, str(r_exec), 1773137100, 1773137100, 1773137100000, 1773137100000, "exec", repo_cwd, "Exec Task", "Headless run", 0, None, "feat/auth"),
            (subagent_parent_uuid, str(r_sub1), 1773137160, 1773137160, 1773137160000, 1773137160000, "cli", repo_cwd, "Sub1", "Sub1", 0, indexed_cli_uuid, "feat/auth"),
            (subagent_edge_uuid, str(r_sub2), 1773137220, 1773137220, 1773137220000, 1773137220000, "cli", repo_cwd, "Sub2", "Sub2", 0, None, "feat/auth"),
            (archived_uuid, str(r_arch), 1773133200, 1773133200, 1773133200000, 1773133200000, "cli", repo_cwd, "Arch", "Arch", 1, None, "feat/auth"),
            (empty_prev_uuid, str(r_empty), 1773137280, 1773137280, 1773137280000, 1773137280000, "cli", repo_cwd, "Empty", "", 0, None, "feat/auth"),
        ],
    )
    conn.execute(
        "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, ?, 'completed')",
        (indexed_cli_uuid, subagent_edge_uuid),
    )
    conn.commit()

    # Hold an uncommitted WAL write transaction while running discover_sessions to prove RO-backup non-blocking!
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE;")
    try:
        adapter = CodexAdapter()
        sessions = adapter.discover_sessions(cwd_realpath=str(symlink_repo), include_exec=False)
        assert [s.session_id for s in sessions] == [unindexed_post_wm_uuid, indexed_cli_uuid]
        assert sessions[1].updated_at_ms == 1773136800 * 1000
        assert sessions[0].cwd_realpath == repo_cwd

        with_exec = adapter.discover_sessions(cwd_realpath=repo_cwd, include_exec=True)
        assert [s.session_id for s in with_exec] == [unindexed_post_wm_uuid, indexed_exec_uuid, indexed_cli_uuid]

        all_ws = adapter.discover_sessions(cwd_realpath=repo_cwd, include_all=True, include_exec=False)
        assert {s.session_id for s in all_ws} == {unindexed_post_wm_uuid, indexed_cli_uuid, other_cwd_uuid}
    finally:
        conn.execute("ROLLBACK;")
        conn.close()


def test_codex_liveness_signals_foreground_background_and_write_lock(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    adapter = CodexAdapter()

    sid_idle = "01950000-0000-7000-8000-000000000101"
    r_idle = _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T10-00-00-{sid_idle}.jsonl",
        sid_idle,
        real_cwd,
    )
    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, cwd, title, preview) VALUES (?, ?, ?, ?, 'cli', ?, 'Idle', 'Prompt')",
        (sid_idle, str(r_idle), 1773136800, 1773136800, real_cwd),
    )
    conn.commit()
    rep_idle = adapter.check_liveness(sid_idle, str(r_idle))
    assert rep_idle.status == "IDLE"
    assert rep_idle.has_background_tasks is False

    # 1. Queue DB pending item -> LIVE_BACKGROUND_TASK
    qconn = _init_queue_db(codex_dir / "queue_1.sqlite")
    qconn.execute(
        "INSERT INTO queued_items (id, thread_id, payload_json) VALUES ('q1', ?, '{\"text\":\"next\"}')",
        (sid_idle,),
    )
    qconn.commit()
    rep_bg = adapter.check_liveness(sid_idle, str(r_idle))
    assert rep_bg.status == "LIVE_BACKGROUND_TASK"
    assert rep_bg.has_background_tasks is True
    qconn.execute("DELETE FROM queued_items WHERE thread_id = ?", (sid_idle,))
    qconn.commit()
    qconn.close()

    # 2. Running subagent in thread_spawn_edges -> LIVE_BACKGROUND_TASK
    conn.execute(
        "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, 'child-1', 'running')",
        (sid_idle,),
    )
    conn.commit()
    rep_edge = adapter.check_liveness(sid_idle, str(r_idle))
    assert rep_edge.status == "LIVE_BACKGROUND_TASK"
    assert rep_edge.has_background_tasks is True
    conn.execute("DELETE FROM thread_spawn_edges WHERE parent_thread_id = ?", (sid_idle,))
    conn.commit()

    # 3. Recent updated_at_ms in state_5.sqlite -> RECENT_WRITE_LOCK
    now_ms = int(time.time() * 1000)
    conn.execute("UPDATE threads SET updated_at_ms = ? WHERE id = ?", (now_ms, sid_idle))
    conn.commit()
    rep_lock = adapter.check_liveness(sid_idle, str(r_idle))
    assert rep_lock.status == "RECENT_WRITE_LOCK"
    conn.execute("UPDATE threads SET updated_at_ms = 1773136800000 WHERE id = ?", (sid_idle,))
    conn.commit()
    conn.close()

    # 4. Real child process named `codex-app-server` / holding open write FD on rollout -> LIVE_FOREGROUND
    fake_codex = tmp_path / "codex-app-server"
    fake_codex.write_text(
        f"#!{sys.executable}\nimport sys, time\nf = open(sys.argv[1], 'a')\nsys.stdout.write('READY\\n')\nsys.stdout.flush()\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    proc = subprocess.Popen([str(fake_codex), str(r_idle)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "READY"
        rep_fg = adapter.check_liveness(sid_idle, str(r_idle))
        assert rep_fg.status == "LIVE_FOREGROUND"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_codex_live_snapshot_repairs_unpaired_function_call(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    thread_uuid = "01950000-0000-7000-8000-000000000222"

    rollout_path = codex_dir / "sessions" / "2026" / "03" / "12" / f"rollout-2026-03-12T10-00-00-{thread_uuid}.jsonl"
    rollout_path.parent.mkdir(parents=True, exist_ok=True)
    ts = "2026-03-12T10:00:00.000Z"

    records: list[dict[str, Any]] = [
        {
            "timestamp": ts,
            "ordinal": 0,
            "type": "session_meta",
            "payload": {
                "id": thread_uuid,
                "session_id": thread_uuid,
                "timestamp": ts,
                "cwd": real_cwd,
                "originator": "codex_cli_rs",
                "cli_version": "0.174.0",
                "source": "cli",
                "model_provider": "openai",
                "history_mode": "paginated",
            },
        },
        {
            "timestamp": ts,
            "ordinal": 1,
            "type": "turn_context",
            "payload": {"turn_id": "t1", "cwd": real_cwd, "model": "gpt-5.4", "effort": "xhigh"},
        },
        # Codex-injected scaffolding messages that MUST be stripped:
        {
            "timestamp": ts,
            "ordinal": 2,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<INSTRUCTIONS>\nGlobal AGENTS.md rules\n</INSTRUCTIONS>"}],
            },
        },
        {
            "timestamp": ts,
            "ordinal": 3,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context>\n<cwd>/repo</cwd>\n</environment_context>"}],
            },
        },
        {
            "timestamp": ts,
            "ordinal": 4,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<skills_instructions>skills list</skills_instructions>"}],
            },
        },
        {
            "timestamp": ts,
            "ordinal": 5,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<multi_agent_mode>enabled</multi_agent_mode>"}],
            },
        },
        # Open-union records to skip and count in dropped_events:
        {"timestamp": ts, "ordinal": 6, "type": "world_state", "payload": {"full": True, "state": {}}},
        {"timestamp": ts, "ordinal": 7, "type": "future_telemetry_v9", "payload": {"x": 1}},
        # Real Turn 1: custom_tool_call (apply_patch) + web_search_call + update_plan + encrypted compaction
        {
            "timestamp": ts,
            "ordinal": 8,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Patch parser.py and update the plan"}],
            },
        },
        {"timestamp": ts, "ordinal": 9, "type": "event_msg", "payload": {"type": "user_message", "message": "Patch parser.py and update the plan"}},
        {
            "timestamp": ts,
            "ordinal": 10,
            "type": "response_item",
            "payload": {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "Inspecting parser AST before patching"}],
                "encrypted_content": "enc_blob_abc",
            },
        },
        {
            "timestamp": ts,
            "ordinal": 11,
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** Update File: parser.py\n*** End Patch",
                "call_id": "call_patch_01",
            },
        },
        {
            "timestamp": ts,
            "ordinal": 12,
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "call_patch_01",
                "output": "Success. Updated 1 file.",
            },
        },
        {
            "timestamp": ts,
            "ordinal": 13,
            "type": "response_item",
            "payload": {"type": "web_search_call", "id": "ws_01", "status": "completed", "action": {"type": "search", "query": "RFC 9562 UUIDv7"}},
        },
        {
            "timestamp": ts,
            "ordinal": 14,
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "update_plan",
                "arguments": json.dumps(
                    {
                        "explanation": "Track rollout parser tasks",
                        "plan": [
                            {"step": "Patch parser.py", "status": "completed"},
                            {"step": "Run pytest suite", "status": "in_progress"},
                        ],
                    }
                ),
                "call_id": "call_plan_01",
            },
        },
        {
            "timestamp": ts,
            "ordinal": 15,
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "call_plan_01", "output": "Plan updated"},
        },
        # Orphan output should be dropped with warning
        {
            "timestamp": ts,
            "ordinal": 16,
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "call_orphan_999", "output": "stale output"},
        },
        {
            "timestamp": ts,
            "ordinal": 17,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Applied patch; running tests next."}],
            },
        },
        # Encrypted-only compaction item (no plaintext replacement_history) -> MUST NOT wipe prior plaintext turns!
        {
            "timestamp": ts,
            "ordinal": 18,
            "type": "response_item",
            "payload": {"type": "compaction", "encrypted_content": "opaque_encrypted_state"},
        },
        # Turn 2: in-flight unpaired function_call + truncated partial JSON line at EOF
        {
            "timestamp": ts,
            "ordinal": 19,
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Run the tests now"}]},
        },
        {
            "timestamp": ts,
            "ordinal": 20,
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": "t2", "started_at": 1773309600},
        },
        {
            "timestamp": ts,
            "ordinal": 21,
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "pytest -q"}),
                "call_id": "call_inflight_02",
            },
        },
    ]

    raw_text = "\n".join(json.dumps(r) for r in records) + '\n{"timestamp":"2026-03-12T10:00:05.000Z","partial_trunc'
    rollout_path.write_text(raw_text, encoding="utf-8")

    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, cwd, title, preview) VALUES (?, ?, 1773309600, 1773309600, 'cli', ?, 'Parser Patch', 'Patch parser.py')",
        (thread_uuid, str(rollout_path), real_cwd),
    )
    conn.commit()
    conn.close()

    mconn = _init_memories_db(codex_dir / "memories_1.sqlite")
    mconn.execute(
        "INSERT INTO stage1_outputs (thread_id, raw_memory, rollout_summary, rollout_slug) VALUES (?, 'Parser uses strict AST', 'Patched parser', 'parser-patch')",
        (thread_uuid,),
    )
    mconn.commit()
    mconn.close()

    adapter = CodexAdapter()

    # Without allow_active=True, active in-flight session is hard-blocked with ExitCode.PREFLIGHT_BLOCKED (2)
    with pytest.raises(PortSessionError) as exc_info:
        adapter.read_session(thread_uuid, allow_active=False)
    assert exc_info.value.code == "ERR_SOURCE_SESSION_ACTIVE"
    assert exc_info.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    backup_dir = tmp_path / "backup_source"
    ir, warns = adapter.read_session(thread_uuid, backup_dir=backup_dir, allow_active=True)

    # Backup snapshot written with 0700 dir & source-state.json
    assert (backup_dir / "source-state.json").is_file()
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700

    # Scaffolding stripped -> exactly 2 real user turns (encrypted compaction did not wipe Turn 1!)
    assert len(ir.turns) == 2
    assert ir.turns[0].user_text == "Patch parser.py and update the plan"
    assert "<INSTRUCTIONS>" not in ir.turns[0].user_text
    assert "<environment_context>" not in ir.turns[0].user_text

    # Dropped events tracked (world_state, future_telemetry_v9, encrypted compaction, truncated line)
    assert ir.dropped_events >= 3

    # Custom tool call + builtin web_search_call preserved on Turn 1
    t1_pairs = [p for st in ir.turns[0].steps for p in st.tool_pairs]
    custom_pair = next(p for p in t1_pairs if p.tool_name == "apply_patch")
    assert custom_pair.call_kind == "custom"
    assert "*** Begin Patch" in custom_pair.arguments["_custom_raw_input"]
    assert custom_pair.status == "ok"

    ws_pair = next(p for p in t1_pairs if p.tool_name == "web_search_call")
    assert ws_pair.call_kind == "builtin_self_contained"
    assert ws_pair.status == "ok"

    # Tasks extracted from update_plan
    assert len(ir.tasks) == 2
    assert ir.tasks[0].status == "completed"
    assert ir.tasks[1].status == "in_progress"

    # Dangling call_id repaired on Turn 2
    last_pair = ir.turns[-1].steps[-1].tool_pairs[-1]
    assert last_pair.call_id == "call_inflight_02"
    assert last_pair.status == "interrupted_repaired"
    assert last_pair.output_text != ""

    warn_codes = {w.code for w in warns}
    assert "WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT" in warn_codes
    assert "WARN_DANGLING_TOOL_REPAIRED" in warn_codes
    assert "WARN_ORPHAN_TOOL_OUTPUT_DROPPED" in warn_codes


def test_codex_plaintext_compacted_replacement_history(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    sid = "01950000-0000-7000-8000-000000000333"
    ts = "2026-03-10T11:00:00.000Z"

    extra: list[dict[str, Any]] = [
        {
            "timestamp": ts,
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Old pre-compaction reply"}]},
        },
        {
            "timestamp": "2026-03-10T11:05:00.000Z",
            "type": "compacted",
            "payload": {
                "message": "Compacted summary of early auth work",
                "replacement_history": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "<INSTRUCTIONS>strip me</INSTRUCTIONS>"}],
                    },
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Seeded post-compaction context prompt"}],
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Ready to continue post-compaction."}],
                    },
                ],
            },
        },
        {
            "timestamp": "2026-03-10T11:06:00.000Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Add unit test"}]},
        },
        {
            "timestamp": "2026-03-10T11:06:01.000Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Added unit test."}]},
        },
    ]
    _write_rollout(
        codex_dir,
        f"sessions/2026/03/10/rollout-2026-03-10T11-00-00-{sid}.jsonl",
        sid,
        real_cwd,
        prompt="Early turn 0",
        extra_lines=extra,
    )

    adapter = CodexAdapter()
    ir, _ = adapter.read_session(sid)
    assert len(ir.archival_pre_compaction_turns) == 1
    assert ir.archival_pre_compaction_turns[0].user_text == "Early turn 0"
    assert len(ir.compaction_checkpoints) == 1
    assert "Compacted summary of early auth work" in ir.compaction_checkpoints[0].summary_text
    assert [t.user_text for t in ir.turns] == ["Seeded post-compaction context prompt", "Add unit test"]


def test_codex_read_and_write_environment_sqlite_memories_and_4layer_toml(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    src_repo = tmp_path / "src_repo"
    src_repo.mkdir()
    git_run(src_repo, "init")
    (src_repo / "README.md").write_text("# Src\n", encoding="utf-8")
    git_run(src_repo, "add", "README.md")
    git_run(src_repo, "commit", "-m", "init")
    src_wt_real = canonical_path(src_repo)

    # Global instructions & Stage-2 global memory (must respect scope firewall!)
    (codex_dir / "AGENTS.md").write_text("Global personal Codex preference\n", encoding="utf-8")
    (codex_dir / "memories_v2").mkdir(parents=True, exist_ok=True)
    (codex_dir / "memories_v2" / "memory_summary.md").write_text("Cross-repo global Stage-2 secret note\n", encoding="utf-8")

    # Workspace AGENTS.md & AGENTS.override.md
    (src_repo / "AGENTS.md").write_text("# Workspace Base Rules\nFollow strict typing.\n", encoding="utf-8")
    (src_repo / "AGENTS.override.md").write_text("# Local Override\nPrefer pytest fixtures over mocks.\n", encoding="utf-8")

    # Stage-1 thread memory & goals SQLite DBs
    sid = "01950000-0000-7000-8000-000000000444"
    mconn = _init_memories_db(codex_dir / "memories_1.sqlite")
    mconn.execute(
        "INSERT INTO stage1_outputs (thread_id, raw_memory, rollout_summary, rollout_slug) VALUES (?, ?, ?, ?)",
        (sid, "SQLite WAL backup required on state_5.sqlite", "Implemented WAL-safe discovery", "wal-discovery"),
    )
    mconn.commit()
    mconn.close()

    gconn = _init_goals_db(codex_dir / "goals_1.sqlite")
    gconn.execute(
        "INSERT INTO thread_goals (thread_id, goal_id, objective, status, token_budget) VALUES (?, 'g1', 'Finish CodexAdapter', 'in_progress', 50000)",
        (sid,),
    )
    gconn.commit()
    gconn.close()

    extra_dir = tmp_path / "extra_shared_data"
    extra_dir.mkdir()

    # .codex/config.toml & $CODEX_HOME/config.toml
    (codex_dir / "config.toml").write_text(
        f'[projects."{src_wt_real}"]\ntrust_level = "trusted"\n\n'
        '[mcp_servers.personal_user_srv]\ncommand = "node"\nargs = ["user-mcp.js"]\n',
        encoding="utf-8",
    )
    (src_repo / ".codex").mkdir()
    (src_repo / ".codex" / "config.toml").write_text(
        'model = "gpt-5.4"\n'
        'model_reasoning_effort = "high"\n'
        'sandbox_mode = "danger-full-access"\n'
        'approval_policy = "never"\n'
        'developer_instructions = "Keep functions small."\n\n'
        "[sandbox_workspace_write]\n"
        f'writable_roots = ["{canonical_path(extra_dir)}"]\n'
        "network_access = false\n\n"
        "[mcp_servers.repo_stdio]\n"
        'command = "npx"\n'
        'args = ["-y", "@modelcontextprotocol/server-filesystem"]\n'
        'env_vars = ["REPO_API_KEY"]\n\n'
        "[mcp_servers.repo_http]\n"
        'url = "https://mcp.internal.example/mcp"\n'
        'bearer_token_env_var = "MCP_BEARER_TOK"\n'
        'env_http_headers = { "X-Team-Key" = "TEAM_KEY_VAR" }\n',
        encoding="utf-8",
    )

    # Skills (.agents/skills & .codex/skills)
    sk_dir = src_repo / ".agents" / "skills" / "tdd-loop"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: tdd-loop\ndescription: Red-Green-Refactor workflow\n---\nAlways write failing test first.\n",
        encoding="utf-8",
    )

    # Portable Agent Plugin v1
    plug_dir = src_repo / ".codex" / "plugins" / "lint-pack"
    (plug_dir / "hooks").mkdir(parents=True)
    (plug_dir / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "lint-pack",
                "version": "1.0.0",
                "extensions": {"com.openai": {"hooks": "./hooks/hooks.json"}},
            }
        ),
        encoding="utf-8",
    )
    (plug_dir / "hooks" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PostToolUse": [
                        {
                            "matcher": "apply_patch",
                            "hooks": [{"type": "command", "command": "echo lint-ok", "timeoutSec": 10, "onFailure": "continue"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    # Workspace .codex/hooks.json + Starlark .codex/rules/policy.rules
    (src_repo / ".codex" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "^(shell_command|exec_command)$",
                            "hooks": [{"type": "command", "command": "echo pre-check", "timeoutSec": 15, "onFailure": "block"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (src_repo / ".codex" / "rules").mkdir()
    (src_repo / ".codex" / "rules" / "policy.rules").write_text(
        'prefix_rule(\n    pattern = ["rm", "-rf"],\n    decision = "forbidden",\n)\n'
        'prefix_rule(\n    pattern = ["git", "push"],\n    decision = "prompt",\n)\n',
        encoding="utf-8",
    )

    ir = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id=sid,
        source_cwd_realpath=src_wt_real,
        title="Env Roundtrip",
    )
    src_roots = resolve_git_roots(src_wt_real)
    opts_off = PortOptions(cwd_realpath=src_wt_real, include_global_memory="off", include_user_mcp=False, trust_target=True, yes=True)

    adapter = CodexAdapter()
    bundle, r_warns = adapter.read_environment(ir, src_roots, opts_off)
    assert any(m.kind == "codex_stage1" for m in bundle.memories)
    # Scope firewall: global Stage-2 memory_summary.md and ~/.codex/AGENTS.md excluded by default!
    assert not any(m.scope == "global" for m in bundle.memories)
    assert not any(r.source_scope == "global" for r in bundle.rules)
    assert any(t.subject == "Finish CodexAdapter" for t in bundle.tasks)
    assert {s.name for s in bundle.mcp_servers} == {"repo_stdio", "repo_http"}
    assert any(s.name == "tdd-loop" for s in bundle.skills)
    assert any(p.name == "lint-pack" for p in bundle.plugins)
    assert any(h.event == "PreToolUse" for h in bundle.hooks)
    assert bundle.permissions.tier == 4  # danger-full-access
    assert bundle.permissions.network_restricted is True
    assert any(pr.decision == "deny" and "rm -rf" in pr.target_expr for pr in bundle.permissions.rules)

    # Opt-in global memory + user MCP
    opts_glob = opts_off.model_copy(update={"include_global_memory": "ephemeral", "include_user_mcp": True})
    bundle_glob, _ = adapter.read_environment(ir, src_roots, opts_glob)
    assert any(m.scope == "global" for m in bundle_glob.memories)
    assert any(r.source_scope == "global" for r in bundle_glob.rules)
    assert any(s.name == "personal_user_srv" and s.scope == "global_user" for s in bundle_glob.mcp_servers)

    # Write environment into a linked Git worktree to exercise 5-step pipeline, 4-layer TOML, trust, & wt hook gate!
    dst_wt = tmp_path / "linked_wt"
    git_run(src_repo, "worktree", "add", "-b", "feat/linked", str(dst_wt))
    dst_wt_real = canonical_path(dst_wt)
    dst_roots = resolve_git_roots(dst_wt_real)
    tx, ids, _ = _make_tx_and_ids(tmp_path, dst_wt)

    opts_write = PortOptions(
        cwd_realpath=dst_wt_real,
        include_global_memory="ephemeral",
        include_user_mcp=True,
        trust_target=True,
        enable_ported_hooks=True,
        allow_dangerous_permissions=False,  # Clamps Tier 4 -> Tier 3!
        yes=True,
    )
    env_res = adapter.write_environment(bundle_glob, dst_roots, dst_wt_real, ids, tx, opts_write)
    assert len(env_res.manifest_items) > 0
    assert any(w.code == "WARN_DANGEROUS_PERMISSIONS_CLAMPED" for w in env_res.warnings)
    assert env_res.cli_flags.count("-p") == 1  # Never duplicate -p flag!

    # Check [projects."<realpath>"] trust_level = "trusted" written to $CODEX_HOME/config.toml
    user_cfg = tomlkit.parse((codex_dir / "config.toml").read_text(encoding="utf-8"))
    assert user_cfg["projects"][dst_wt_real]["trust_level"] == "trusted"

    # Check Layer-2 .codex/config.toml and Layer-3 ps-<hex>.config.toml
    assert (dst_wt / ".codex" / "config.toml").is_file()
    assert (codex_dir / f"{ids.port_id}.config.toml").is_file()
    assert (dst_wt / ".codex" / "rules" / f"{ids.port_id}.rules").is_file()
    # Linked worktree hook gate registered in $CODEX_HOME/hooks.json (NOT main_checkout_root/.codex/hooks.json!)
    assert (codex_dir / "hooks.json").is_file()

    # --no-env fast-path still clamps Tier 4 -> Tier 3 without writing rules/skills/MCPs
    opts_no_env = PortOptions(cwd_realpath=dst_wt_real, no_env=True, allow_dangerous_permissions=False)
    no_env_res = adapter.write_environment(bundle, dst_roots, dst_wt_real, ids, tx, opts_no_env)
    assert no_env_res.manifest_items == []
    assert any(w.code == "WARN_DANGEROUS_PERMISSIONS_CLAMPED" for w in no_env_res.warnings)
    assert "-s" in no_env_res.cli_flags and "workspace-write" in no_env_res.cli_flags


def test_codex_write_session_watermark_clock_skew_and_zero_reasoning_items(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "target_repo"
    repo_dir.mkdir()
    git_run(repo_dir, "init")
    (repo_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")
    git_run(repo_dir, "add", "app.py")
    git_run(repo_dir, "commit", "-m", "initial")
    target_wt = canonical_path(repo_dir)
    target_cwd = target_wt

    # Seed state_5.sqlite with a FUTURE last_watermark (clock skew test!)
    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    future_wm = "sessions/2099/12/31/rollout-2099-12-31T23-59-58-01990000-0000-7000-8000-000000000099.jsonl"
    conn.execute("INSERT INTO backfill_state (id, status, last_watermark) VALUES (1, 'idle', ?)", (future_wm,))
    conn.commit()
    pre_thread_count = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
    conn.close()

    tx, ids, _ = _make_tx_and_ids(tmp_path, repo_dir)
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        source_cwd_realpath=target_cwd,
        title="Implement OAuth PKCE flow",
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T18:00:00Z",
                user_kind="human",
                user_text="Inspect auth.py and implement PKCE verifier",
                steps=[
                    IRAssistantStep(
                        thinking=["Foreign Claude thinking block — must NEVER enter response_item.reasoning!"],
                        text="Reading auth.py first.",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_01ABC",
                                call_kind="function",
                                tool_name="exec_command",
                                arguments={"cmd": "cat app.py"},
                                output_text="print('ok')\n",
                                status="ok",
                            ),
                            IRToolPair(
                                call_id="ws_builtin_1",
                                call_kind="builtin_self_contained",
                                tool_name="web_search_call",
                                arguments={"query": "RFC 7636 PKCE"},
                                output_text="PKCE spec summary",
                                status="ok",
                            ),
                        ],
                    ),
                    IRAssistantStep(
                        thinking=["Second loop reasoning step"],
                        text="PKCE verifier is ready.",
                        tool_pairs=[],
                    ),
                ],
            )
        ],
    )

    capsule_path = Path(target_wt) / ".port_session" / ids.port_id / "capsule.md"
    capsule_md = f"# Ported Session Context Capsule (`{ids.port_id}`)\n\n## 1. Session Lineage\n- OK\n"
    opts = PortOptions(cwd_realpath=target_cwd, strategy="hybrid")
    env_res = EnvWriteResult(cli_flags=["-p", ids.port_id, "-s", "workspace-write", "-a", "on-request"])
    # Ensure profile exists so validate_target TOML check passes
    (codex_dir / f"{ids.port_id}.config.toml").write_text('developer_instructions = "ok"\n', encoding="utf-8")

    adapter = CodexAdapter()
    res = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, target_wt, target_cwd, ids, tx, opts)
    assert res.strategy_executed == "hybrid"
    assert res.ledger_abs_path is not None
    assert res.injected_turns >= 1

    adapter.validate_target(res, env_res, capsule_path, target_wt, target_cwd)

    rollout_file = Path(res.ledger_abs_path)
    rel_rollout = rollout_file.relative_to(codex_dir).as_posix()
    assert rel_rollout > future_wm  # Clock-skew watermark invariant!
    assert "2099-12-31T23-59-59" in rel_rollout or "2100-01-01" in rel_rollout

    # Zero pre-launch writes to state_5.sqlite!
    conn_after = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
    assert conn_after.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == pre_thread_count
    conn_after.close()

    lines = [json.loads(x) for x in rollout_file.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "session_meta"
    assert lines[0]["payload"]["cwd"] == target_cwd
    assert lines[0]["payload"]["source"] == "cli"
    assert lines[0]["payload"]["session_id"] == ids.target_session_id

    # Wire Invariant 1: ZERO response_item.reasoning items; foreign thinking in event_msg.agent_reasoning!
    assert not any(
        x.get("type") == "response_item" and x.get("payload", {}).get("type") == "reasoning"
        for x in lines
    )
    reasoning_events = [
        x["payload"]["text"]
        for x in lines
        if x.get("type") == "event_msg" and x.get("payload", {}).get("type") == "agent_reasoning"
    ]
    assert any("Foreign Claude thinking block" in r for r in reasoning_events)

    # Wire Invariant 2 & 3: stringified function_call.arguments & non-empty 1:1 call_id bijection
    fn_calls = [x["payload"] for x in lines if x.get("type") == "response_item" and x.get("payload", {}).get("type") == "function_call"]
    fn_outs = [x["payload"] for x in lines if x.get("type") == "response_item" and x.get("payload", {}).get("type") == "function_call_output"]
    assert len(fn_calls) == 2
    assert len(fn_outs) == 2
    for fc in fn_calls:
        assert isinstance(fc["arguments"], str)
        json.loads(fc["arguments"])
        assert isinstance(fc["call_id"], str) and fc["call_id"].strip() != ""
    assert [fc["call_id"] for fc in fn_calls] == [fo["call_id"] for fo in fn_outs]

    # Turn-0 preview starts with real title / prompt, NOT capsule boilerplate!
    first_user_ev = next(
        x["payload"]["message"]
        for x in lines
        if x.get("type") == "event_msg" and x.get("payload", {}).get("type") == "user_message"
    )
    assert first_user_ev.startswith("Implement OAuth PKCE flow")
    assert not first_user_ev.startswith("[Ported Session")


def test_codex_strategy_c_validator_auto_downgrades_hybrid_to_capsule_and_validate_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    target_cwd = canonical_path(repo_dir)
    tx, ids, _ = _make_tx_and_ids(tmp_path, repo_dir)

    ir = SessionIR(
        source_vendor="agy",
        source_cli_version="1.5.29",
        session_id="7b401ce9-10e1-4ea0-baa2-678179370b4b",
        source_cwd_realpath=target_cwd,
        title="Fallback Test",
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
    capsule_path = Path(target_cwd) / ".port_session" / ids.port_id / "capsule.md"
    capsule_md = f"# Ported Session Context Capsule (`{ids.port_id}`)\n"
    opts = PortOptions(cwd_realpath=target_cwd, strategy="hybrid")

    adapter = CodexAdapter()

    # Force a wire-invariant failure during synthesis to test Strategy C automatic hybrid -> capsule fallback!
    orig_synth = adapter._synthesize_rollout_lines

    def _bad_synth(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        bad_lines = orig_synth(*args, **kwargs)
        bad_lines.append(
            {
                "timestamp": "2026-12-11T19:00:02.000Z",
                "type": "response_item",
                "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "illegal foreign reasoning"}]},
            }
        )
        return bad_lines

    monkeypatch.setattr(adapter, "_synthesize_rollout_lines", _bad_synth)
    res_fb = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, target_cwd, target_cwd, ids, tx, opts)
    assert res_fb.strategy_executed == "capsule"
    assert res_fb.ledger_abs_path is None
    assert res_fb.fallback_reason is not None
    assert any("FALLBACK" in w.code or "downgrad" in w.message.lower() for w in res_fb.warnings)
    # Capsule target validation still passes cleanly after automatic fallback
    adapter.validate_target(res_fb, EnvWriteResult(), capsule_path, target_cwd, target_cwd)

    # Restore real synthesizer and corrupt rollout AFTER write_session -> validate_target raises ERR_TARGET_VALIDATION_FAILED (exit 3)
    monkeypatch.setattr(adapter, "_synthesize_rollout_lines", orig_synth)
    res_ok = adapter.write_session(ir, ir.turns, capsule_md, capsule_path, target_cwd, target_cwd, ids, tx, opts)
    assert res_ok.strategy_executed == "hybrid" and res_ok.ledger_abs_path is not None
    Path(res_ok.ledger_abs_path).write_text('{"timestamp":"t","type":"session_meta","payload":{"cwd":"/wrong","source":"cli"}}\n', encoding="utf-8")
    with pytest.raises(PortSessionError) as exc_val:
        adapter.validate_target(res_ok, EnvWriteResult(), capsule_path, target_cwd, target_cwd)
    assert exc_val.value.code == "ERR_TARGET_VALIDATION_FAILED"
    assert exc_val.value.exit_code == ExitCode.AUTO_ROLLED_BACK


def test_codex_build_launch_command_deduplicates_p_flag_and_strips_forbidden_flags(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    _, ids, _ = _make_tx_and_ids(tmp_path, repo_dir)
    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        source_cwd_realpath=real_cwd,
    )
    capsule_path = Path(real_cwd) / ".port_session" / ids.port_id / "capsule.md"
    opts = PortOptions(cwd_realpath=real_cwd, trust_target=True, worktree_mode="new")

    # Simulate --dry-run duplicate ["-p", ids.port_id] + accidental --trust / --worktree flags
    env_res = EnvWriteResult(
        cli_flags=[
            "-p",
            ids.port_id,
            "-c",
            'developer_instructions="first"',
            "--trust",
            "--worktree",
            "-p",
            ids.port_id,
            "-s",
            "workspace-write",
            "-a",
            "on-request",
        ]
    )
    adapter = CodexAdapter()

    from agentic_venv.models import SessionWriteResult

    s_hybrid = SessionWriteResult(
        target_session_id=ids.target_session_id,
        strategy_executed="hybrid",
        injected_turns=3,
        bootstrap_resume_arg=ids.target_session_id,
    )
    argv_hybrid = adapter.build_launch_command(ir, s_hybrid, env_res, capsule_path, real_cwd, ids, opts)
    assert argv_hybrid[:3] == ["codex", "-C", real_cwd]
    assert argv_hybrid[-2:] == ["resume", ids.target_session_id]
    assert argv_hybrid.count("-p") == 1
    assert "--trust" not in argv_hybrid
    assert "--worktree" not in argv_hybrid

    s_cap = SessionWriteResult(
        target_session_id=ids.target_session_id,
        strategy_executed="capsule",
        injected_turns=0,
        bootstrap_resume_arg=f"Read .port_session/{ids.port_id}/capsule.md to restore ported session {ids.port_id}.",
    )
    argv_cap = adapter.build_launch_command(ir, s_cap, env_res, capsule_path, real_cwd, ids, opts)
    assert argv_cap[:3] == ["codex", "-C", real_cwd]
    assert "resume" not in argv_cap
    assert f".port_session/{ids.port_id}/capsule.md" in argv_cap[-1]
    assert "--trust" not in argv_cap
    assert "--worktree" not in argv_cap


def test_codex_rollback_busy_db_defers_sql_and_idle_updates_rollout_path(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    sid = "01950000-0000-7000-8000-000000000777"

    orig_rel = f"sessions/2026/03/10/rollout-2026-03-10T09-00-00-{sid}.jsonl"
    orig_rollout = _write_rollout(codex_dir, orig_rel, sid, real_cwd, prompt="Critical deleted session")

    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, cwd, title, preview) VALUES (?, ?, 1773133200, 1773133200, 'cli', ?, 'Critical', 'Critical deleted session')",
        (sid, str(orig_rollout), real_cwd),
    )
    conn.execute("INSERT INTO backfill_state (id, status, last_watermark) VALUES (1, 'idle', ?)", (orig_rel,))
    conn.commit()
    conn.close()

    mconn = _init_memories_db(codex_dir / "memories_1.sqlite")
    mconn.execute(
        "INSERT INTO stage1_outputs (thread_id, raw_memory, rollout_summary, rollout_slug) VALUES (?, 'Mem fact', 'Summary', 'crit')",
        (sid,),
    )
    mconn.commit()
    mconn.close()

    gconn = _init_goals_db(codex_dir / "goals_1.sqlite")
    gconn.execute(
        "INSERT INTO thread_goals (thread_id, goal_id, objective, status) VALUES (?, 'goal-7', 'Ship safely', 'pending')",
        (sid,),
    )
    gconn.commit()
    gconn.close()

    adapter = CodexAdapter()

    # Active disposition guard (--allow-active + delete/archive -> ERR_ACTIVE_DISPOSITION_FORBIDDEN)
    with pytest.raises(PortSessionError) as exc_forbid:
        adapter.dispose_source(
            sid,
            "delete",
            tmp_path / "archived_sources",
            PortOptions(cwd_realpath=real_cwd, allow_active=True, on_source="delete"),
        )
    assert exc_forbid.value.code == "ERR_ACTIVE_DISPOSITION_FORBIDDEN"

    # Phase 1A backup
    backup_dir = tmp_path / "phase1a_backup"
    adapter.backup_source(sid, backup_dir)

    # Test archive + unarchive roundtrip first
    arch_dir, _ = adapter.dispose_source(sid, "archive", tmp_path / "archived_sources", PortOptions(cwd_realpath=real_cwd, on_source="archive"))
    assert arch_dir is not None
    assert not orig_rollout.exists()
    assert (codex_dir / "archived_sessions" / orig_rollout.name).is_file()

    disp_archive = SourceDispositionJournal(
        session_id=sid,
        source_cwd_realpath=real_cwd,
        mode="archive",
        backup_dir=str(backup_dir),
        archived_source_dir=arch_dir,
        target_session_id="01950000-0000-7000-8000-000000000999",
    )
    adapter.restore_source(disp_archive)
    assert orig_rollout.is_file()

    # Now dispose via delete AND advance backfill_state.last_watermark past orig_rel!
    adapter.dispose_source(sid, "delete", tmp_path / "archived_sources", PortOptions(cwd_realpath=real_cwd, on_source="delete"))
    assert not orig_rollout.exists()

    advanced_wm = "sessions/2099/06/01/rollout-2099-06-01T00-00-00-ffffffff-ffff-7fff-8fff-ffffffffffff.jsonl"
    wconn = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
    wconn.execute("DELETE FROM threads WHERE id = ?", (sid,))
    wconn.execute("UPDATE backfill_state SET last_watermark = ? WHERE id = 1", (advanced_wm,))
    wconn.commit()

    disp_delete = SourceDispositionJournal(
        session_id=sid,
        source_cwd_realpath=real_cwd,
        mode="delete",
        backup_dir=str(backup_dir),
        target_session_id="01950000-0000-7000-8000-000000000999",
    )

    # Hold a REAL live WAL write lock on state_5.sqlite!
    wconn.isolation_level = None
    wconn.execute("BEGIN IMMEDIATE;")
    try:
        # 1. strict_db_restore=True raises ERR_CODEX_DB_BUSY (exit 2)
        with pytest.raises(PortSessionError) as exc_busy:
            adapter.restore_source(disp_delete, strict_db_restore=True)
        assert exc_busy.value.code == "ERR_CODEX_DB_BUSY"
        assert exc_busy.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

        # 2. strict_db_restore=False restores rollout > last_watermark & emits WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL
        warns_busy = adapter.restore_source(disp_delete, strict_db_restore=False)
        assert any(w.code == "WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL" for w in warns_busy)
        restored_files = list((codex_dir / "sessions").rglob(f"*{sid}.jsonl"))
        assert len(restored_files) == 1
        assert restored_files[0].relative_to(codex_dir).as_posix() > advanced_wm
    finally:
        wconn.execute("ROLLBACK;")
        wconn.close()

    # Remove the restored rollout and run restore_source when DB is IDLE -> binds fresh threads.rollout_path!
    for f in (codex_dir / "sessions").rglob(f"*{sid}.jsonl"):
        f.unlink()
    warns_idle = adapter.restore_source(disp_delete, strict_db_restore=False)
    assert warns_idle == []

    restored_idle = list((codex_dir / "sessions").rglob(f"*{sid}.jsonl"))
    assert len(restored_idle) == 1
    fresh_path_str = str(restored_idle[0])

    vconn = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
    row = vconn.execute("SELECT rollout_path, archived FROM threads WHERE id = ?", (sid,)).fetchone()
    vconn.close()
    assert row is not None
    assert row[0] == fresh_path_str  # M-R2-2: updated rollout_path bound in threads!
    assert row[1] == 0


def test_codex_cleanup_target_session_gates_on_turn_count_unless_force(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    mock_bin = Path(os.environ["PATH"].split(os.pathsep)[0])
    cmd_log = tmp_path / "codex_calls.log"
    (mock_bin / "codex").write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{cmd_log}"\n'
        'if [ "$1" = "--version" ]; then echo "codex-cli 0.174.0"; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    (mock_bin / "codex").chmod(0o755)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    target_sid = "01950000-0000-7000-8000-000000000888"

    rollout_file = _write_rollout(
        codex_dir,
        f"sessions/2026/03/12/rollout-2026-03-12T12-00-00-{target_sid}.jsonl",
        target_sid,
        real_cwd,
        prompt="Injected turn 1",
    )

    journal = RollbackJournalV2(
        port_uuid="01950000-0000-7000-8000-000000000000",
        port_id="ps-0000",
        created_at="2026-12-11T19:00:00Z",
        source_vendor="claude",
        target_vendor="codex",
        workdir_realpath=real_cwd,
        git_worktree=WorktreeJournal(mode="in-place", is_git=False),
        source_disposition=SourceDispositionJournal(
            session_id="31f3f224-f440-41ac-9244-b27ff054116d",
            source_cwd_realpath=real_cwd,
            mode="keep",
            backup_dir=str(tmp_path / "bak"),
            target_session_id=target_sid,
            target_injected_turns=1,
        ),
    )

    # Append a 2nd user turn simulating post-port user conversation!
    with rollout_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "timestamp": "2026-03-12T12:05:00.000Z",
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "New user turn after port"}]},
                }
            )
            + "\n"
        )

    adapter = CodexAdapter()
    # Without force=True -> refuses to delete user's new turn!
    warns = adapter.cleanup_target_session(journal, force=False)
    assert len(warns) == 1
    assert rollout_file.is_file()
    assert not cmd_log.exists() or f"delete --force {target_sid}" not in cmd_log.read_text(encoding="utf-8")

    # With force=True -> runs `codex delete --force <target_session_id>` and cleans rollout!
    warns_forced = adapter.cleanup_target_session(journal, force=True)
    assert warns_forced == []
    assert not rollout_file.is_file()
    assert f"delete --force {target_sid}" in cmd_log.read_text(encoding="utf-8")


def test_review_c1_expose_archive_emits_add_dir_and_warning_without_writable_roots_leak(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_c1"
    repo_dir.mkdir()
    git_run(repo_dir, "init")
    (repo_dir / "README.md").write_text("# C1\n", encoding="utf-8")
    git_run(repo_dir, "add", "README.md")
    git_run(repo_dir, "commit", "-m", "init")
    wt_real = canonical_path(repo_dir)
    roots = resolve_git_roots(wt_real)
    tx, ids, archive_root = _make_tx_and_ids(tmp_path, repo_dir)

    from agentic_venv.models import EnvironmentBundle

    bundle = EnvironmentBundle(source_vendor="claude", source_session_id="31f3f224-f440-41ac-9244-b27ff054116d", src_roots=roots)
    adapter = CodexAdapter()

    # 1. Dry-run with non-existent archive_root must NOT emit WARN_ADD_DIR_MISSING and MUST emit --add-dir + security warning
    dry_ids = derive_port_ids(roots, "codex", None, Path(os.environ["CODEX_HOME"]), Path(os.environ["HOME"]) / ".gemini" / "config")
    uncreated_arch = tmp_path / "nonexistent_dry_archive"
    tx_dry = TransactionManager(tmp_path / "tx_dry_holder", dry_ids)
    tx_dry.archive_root = uncreated_arch
    opts_dry = PortOptions(cwd_realpath=wt_real, expose_archive=True, dry_run=True, trust_target=True, yes=True)
    res_dry = adapter.write_environment(bundle, roots, wt_real, dry_ids, tx_dry, opts_dry)
    assert "--add-dir" in res_dry.cli_flags and str(uncreated_arch) in res_dry.cli_flags
    assert not any(w.code == "WARN_ADD_DIR_MISSING" for w in res_dry.warnings)
    assert any(w.code == "WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX" for w in res_dry.warnings)

    # 2. Real write must NOT leak local archive_root into workspace .codex/config.toml writable_roots
    opts_real = PortOptions(cwd_realpath=wt_real, expose_archive=True, trust_target=True, commit_env=True, yes=True)
    res_real = adapter.write_environment(bundle, roots, wt_real, ids, tx, opts_real)
    assert "--add-dir" in res_real.cli_flags and str(archive_root) in res_real.cli_flags
    assert any(w.code == "WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX" for w in res_real.warnings)
    ws_toml = repo_dir / ".codex" / "config.toml"
    if ws_toml.is_file():
        assert str(archive_root) not in ws_toml.read_text(encoding="utf-8")


def test_review_c2_o1_watermark_corrupt_fallback_and_0700_port_session_dir(tmp_path: Path) -> None:
    import signal

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise TimeoutError("Unbounded _compute_rollout_rel_path loop detected")

    prev_handler = signal.signal(signal.SIGALRM, _on_alarm)
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "repo_c2"
    repo_dir.mkdir()
    git_run(repo_dir, "init")
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    git_run(repo_dir, "add", "f.txt")
    git_run(repo_dir, "commit", "-m", "init")
    wt_real = canonical_path(repo_dir)

    # Directory date (2099/12/31) ahead of filename timestamp (2026-01-01) -> must jump in O(1), never hang!
    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    skewed_wm = "sessions/2099/12/31/rollout-2026-01-01T00-00-00-01950000-0000-7000-8000-000000000001.jsonl"
    conn.execute("INSERT INTO backfill_state (id, status, last_watermark) VALUES (1, 'idle', ?)", (skewed_wm,))
    conn.commit()

    tx, ids, _ = _make_tx_and_ids(tmp_path, repo_dir)
    from agentic_venv.models import TaskChecklistItem

    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        source_cwd_realpath=wt_real,
        title="O1 Watermark Jump",
        tasks=[TaskChecklistItem(item_id="1", subject="Verify O(1) watermark", status="in_progress")],
        turns=[IRTurn(turn_index=0, timestamp="2026-12-11T19:00:00Z", user_kind="human", user_text="Go", steps=[IRAssistantStep(text="Done")])],
    )
    cap_path = Path(wt_real) / ".port_session" / ids.port_id / "capsule.md"
    opts = PortOptions(cwd_realpath=wt_real, strategy="hybrid")
    adapter = CodexAdapter()

    signal.alarm(2)
    try:
        res = adapter.write_session(ir, ir.turns, "# Capsule\n", cap_path, wt_real, wt_real, ids, tx, opts)
        assert res.strategy_executed == "hybrid" and res.ledger_abs_path is not None
        assert Path(res.ledger_abs_path).relative_to(codex_dir).as_posix() > skewed_wm
        # 0700 mandatory on <target_wt>/.port_session and <target_wt>/.port_session/<port-id>
        assert stat.S_IMODE((Path(wt_real) / ".port_session").stat().st_mode) == 0o700
        assert stat.S_IMODE(cap_path.parent.stat().st_mode) == 0o700

        # Corrupt watermark > "sessions/9999" must fail in O(1) and auto-downgrade hybrid -> capsule with clean journal!
        conn.execute("UPDATE backfill_state SET last_watermark = 'z_corrupt_unparseable_watermark' WHERE id = 1")
        conn.commit()
        conn.close()

        tx2, ids2, _ = _make_tx_and_ids(tmp_path, repo_dir)
        cap_path2 = Path(wt_real) / ".port_session" / ids2.port_id / "capsule.md"
        res_corrupt = adapter.write_session(ir, ir.turns, "# Capsule\n", cap_path2, wt_real, wt_real, ids2, tx2, opts)
        assert res_corrupt.strategy_executed == "capsule"
        assert res_corrupt.ledger_abs_path is None
        assert any(w.code == "WARN_STRATEGY_FALLBACK_TO_CAPSULE" for w in res_corrupt.warnings)
        assert tx2.journal is not None
        assert not any("rollout-" in m.abs_path for m in tx2.journal.mutations)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)


def test_review_c3_and_i2_sequential_tool_steps_media_variants_and_roundtrip_reasoning(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    repo_dir = tmp_path / "repo_c3"
    repo_dir.mkdir()
    real_cwd = canonical_path(repo_dir)
    sid = "01950000-0000-7000-8000-000000000901"
    ts = "2026-03-10T10:00:00.000Z"
    img_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

    p = codex_dir / "sessions" / "2026" / "03" / "10" / f"rollout-2026-03-10T10-00-00-{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    recs: list[dict[str, Any]] = [
        {"timestamp": ts, "type": "session_meta", "payload": {"id": sid, "session_id": sid, "cwd": real_cwd, "source": "cli"}},
        {
            "timestamp": ts,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Inspect screenshot and run two sequential commands"}, {"type": "input_image", "image_url": img_uri}],
            },
        },
        # Ported-in foreign thinking stored exclusively in event_msg.agent_reasoning:
        {"timestamp": ts, "type": "event_msg", "payload": {"type": "agent_reasoning", "text": "Roundtrip foreign reasoning block"}},
        # Sequential call_1 -> output_1 -> call_2 -> output_2 (WITHOUT intermediate prose/reasoning):
        {"timestamp": ts, "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"ls"}', "call_id": "call_seq_1"}},
        {
            "timestamp": ts,
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_seq_1",
                "output": [{"type": "input_text", "text": "file.png"}, {"type": "input_image", "image_url": img_uri}],
            },
        },
        {"timestamp": ts, "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"pwd"}', "call_id": "call_seq_2"}},
        {"timestamp": ts, "type": "response_item", "payload": {"type": "function_call_output", "call_id": "call_seq_2", "output": real_cwd}},
        {"timestamp": ts, "type": "response_item", "payload": {"type": "tool_search_call", "call_id": "ts_1", "execution": "client", "arguments": {"query": "github"}}},
        {"timestamp": ts, "type": "response_item", "payload": {"type": "tool_search_output", "call_id": "ts_1", "status": "completed", "tools": ["mcp__github__pr"]}},
        {"timestamp": ts, "type": "response_item", "payload": {"type": "agent_message", "author": "reviewer", "recipient": "main", "content": [{"type": "output_text", "text": "LGTM from subagent"}]}},
        {"timestamp": ts, "type": "response_item", "payload": {"type": "configuration_update", "model": "gpt-5.4"}},
    ]
    p.write_text("\n".join(json.dumps(x) for x in recs) + "\n", encoding="utf-8")
    os.utime(p, (1_773_144_000, 1_773_144_000))

    adapter = CodexAdapter()
    ir, _ = adapter.read_session(sid)
    assert len(ir.turns) == 1
    assert "data:image/png;base64," in ir.turns[0].user_text
    assert "Roundtrip foreign reasoning block" in ir.turns[0].steps[0].thinking
    # Sequential call_seq_1 and call_seq_2 MUST be in distinct steps!
    assert [pair.call_id for pair in ir.turns[0].steps[0].tool_pairs] == ["call_seq_1"]
    assert "data:image/png;base64," in ir.turns[0].steps[0].tool_pairs[0].output_text
    assert [pair.call_id for pair in ir.turns[0].steps[1].tool_pairs] == ["call_seq_2"]
    all_tool_names = [pair.tool_name for st in ir.turns[0].steps for pair in st.tool_pairs]
    assert "tool_search_call" in all_tool_names
    assert any("LGTM from subagent" in st.text for st in ir.turns[0].steps)


def test_review_i1_i3_i4_lsof_busy_archive_restore_zero_byte_mute_linked_hooks_and_boilerplate_guard(tmp_path: Path) -> None:
    codex_dir = Path(os.environ["CODEX_HOME"])
    main_repo = tmp_path / "main_repo"
    main_repo.mkdir()
    git_run(main_repo, "init")
    (main_repo / "README.md").write_text("# Main\n", encoding="utf-8")
    git_run(main_repo, "add", "README.md")
    git_run(main_repo, "commit", "-m", "init")

    # Main repo has .codex/hooks.json; linked worktree should inherit it during read_environment!
    (main_repo / ".codex").mkdir()
    (main_repo / ".codex" / "hooks.json").write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo main-hook"}]}]}}),
        encoding="utf-8",
    )

    linked_wt = tmp_path / "src_linked_wt"
    git_run(main_repo, "worktree", "add", "-b", "feat/src-wt", str(linked_wt))
    wt_real = canonical_path(linked_wt)

    # Global & workspace 0-byte AGENTS.override.md MUST mute AGENTS.md!
    (codex_dir / "AGENTS.md").write_text("Should be muted globally\n", encoding="utf-8")
    (codex_dir / "AGENTS.override.md").write_text("", encoding="utf-8")
    (linked_wt / "AGENTS.md").write_text("Should be muted in workspace\n", encoding="utf-8")
    (linked_wt / "AGENTS.override.md").write_text("   \n", encoding="utf-8")

    # Agent Plugins v1 with mcp.json (primary v1 path) + ~/.codex/prompts/*.md legacy command
    plug_v1 = linked_wt / ".codex" / "plugins" / "v1-mcp-pack"
    plug_v1.mkdir(parents=True)
    (plug_v1 / "plugin.json").write_text(json.dumps({"name": "v1-mcp-pack", "version": "1.0.0"}), encoding="utf-8")
    (plug_v1 / "mcp.json").write_text(
        json.dumps({"mcpServers": {"plug_srv": {"command": "node", "args": ["srv.js"]}}}),
        encoding="utf-8",
    )
    (codex_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (codex_dir / "prompts" / "audit.md").write_text("---\ndescription: Audit code\n---\nAudit $ARGUMENTS\n", encoding="utf-8")

    sid = "01950000-0000-7000-8000-000000000902"
    orig_r = _write_rollout(codex_dir, f"sessions/2026/03/10/rollout-2026-03-10T10-00-00-{sid}.jsonl", sid, wt_real)
    conn = _init_codex_state_db(codex_dir / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, cwd, title, preview) VALUES (?, ?, 1773136800, 1773136800, 'cli', ?, 'T', 'P')",
        (sid, str(orig_r), wt_real),
    )
    conn.commit()
    conn.close()

    adapter = CodexAdapter()
    src_roots = resolve_git_roots(wt_real)
    ir_env = SessionIR(source_vendor="codex", source_cli_version="0.174.0", session_id=sid, source_cwd_realpath=wt_real)
    bundle, _ = adapter.read_environment(
        ir_env,
        src_roots,
        PortOptions(cwd_realpath=wt_real, include_global_memory="ephemeral", include_global_skills=True),
    )
    assert bundle.rules == []  # Both global and workspace AGENTS.md muted by 0-byte/whitespace AGENTS.override.md!
    assert any(h.event == "SessionStart" and "main-hook" in h.command for h in bundle.hooks)
    assert any(p.name == "v1-mcp-pack" and any(m.name == "plug_srv" for m in p.mcp_servers) for p in bundle.plugins)
    assert any(sk.name == "audit" and sk.is_legacy_command is True for sk in bundle.skills)

    # I1: Archive source, then hold an external open write FD (via subprocess, NO SQLite transaction) on state_5.sqlite!
    bak_dir = tmp_path / "bak_i1"
    adapter.backup_source(sid, bak_dir)
    arch_dir, _ = adapter.dispose_source(sid, "archive", tmp_path / "arch_i1", PortOptions(cwd_realpath=wt_real, on_source="archive"))
    disp_arch = SourceDispositionJournal(
        session_id=sid,
        source_cwd_realpath=wt_real,
        mode="archive",
        backup_dir=str(bak_dir),
        archived_source_dir=arch_dir,
        target_session_id="01950000-0000-7000-8000-000000000999",
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; f = open(sys.argv[1], 'a'); sys.stdout.write('LOCKED\\n'); sys.stdout.flush(); time.sleep(30)", str(codex_dir / "state_5.sqlite")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
        with pytest.raises(PortSessionError) as exc_b:
            adapter.restore_source(disp_arch, strict_db_restore=True)
        assert exc_b.value.code == "ERR_CODEX_DB_BUSY"

        warns_arch = adapter.restore_source(disp_arch, strict_db_restore=False)
        assert orig_r.is_file()
        assert any(w.code == "WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL" for w in warns_arch)
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # I4: Turn-0 boilerplate title/prompt guard + git metadata in session_meta
    tx, ids, _ = _make_tx_and_ids(tmp_path, linked_wt)
    ir_boiler = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        source_cwd_realpath=wt_real,
        source_model="claude-opus-5-5",
        title="",
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:00:00Z",
                user_kind="human",
                user_text="[Ported Session Context Capsule]\nPrior ported header",
                steps=[IRAssistantStep(text="Ready")],
            )
        ],
    )
    cap_p = Path(wt_real) / ".port_session" / ids.port_id / "capsule.md"
    res_b = adapter.write_session(ir_boiler, ir_boiler.turns, "# Cap\n", cap_p, wt_real, wt_real, ids, tx, PortOptions(cwd_realpath=wt_real))
    assert res_b.strategy_executed == "hybrid" and res_b.ledger_abs_path is not None
    synth_lines = [json.loads(x) for x in Path(res_b.ledger_abs_path).read_text(encoding="utf-8").splitlines()]
    assert synth_lines[0]["payload"]["git"]["branch"] == "feat/src-wt"
    # Foreign source_model must NOT leak into Codex turn_context.payload.model unless target_model or codex config sets one
    tc_line = next(x for x in synth_lines if x["type"] == "turn_context")
    assert tc_line["payload"].get("model") != "claude-opus-5-5"
    first_um = next(x["payload"]["message"] for x in synth_lines if x["type"] == "event_msg" and x["payload"]["type"] == "user_message")
    assert not first_um.lstrip().startswith("[Ported Session")



def test_codex_0174_agents_md_scaffolding_and_telemetry_records_filtered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real codex 0.174.0 rollouts emit '# AGENTS.md instructions for ...' user scaffolding + world_state/token_usage_record."""
    codex_dir = tmp_path / "codex_home"
    roll_dir = codex_dir / "sessions" / "2026" / "12" / "11"
    roll_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))

    sid = "01a268f9-7528-7732-8683-fff12f0ff9ef"
    roll_p = roll_dir / f"rollout-2026-12-11T22-38-29-{sid}.jsonl"
    recs = [
        {"timestamp": "2026-12-12T06:38:30Z", "type": "session_meta", "payload": {"id": sid, "cwd": str(tmp_path), "cli_version": "0.174.0", "source": "exec"}},
        {
            "timestamp": "2026-12-12T06:38:31Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": f"# AGENTS.md instructions for {tmp_path}\n\n<INSTRUCTIONS>\nKeep concise.\n</INSTRUCTIONS>"},
                    {"type": "input_text", "text": "<environment_context>\n  <cwd>/tmp</cwd>\n</environment_context>"},
                ],
            },
        },
        {"timestamp": "2026-12-12T06:38:31Z", "type": "world_state", "payload": {}},
        {
            "timestamp": "2026-12-12T06:38:32Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Remember COBALT-7391"}],
            },
        },
        {
            "timestamp": "2026-12-12T06:38:33Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "RECORDED COBALT-7391"}],
            },
        },
        {"timestamp": "2026-12-12T06:38:33Z", "type": "token_usage_record", "payload": {}},
    ]
    roll_p.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    past = time.time() - 30.0
    os.utime(roll_p, (past, past))

    ir, warns = CodexAdapter().read_session(sid)
    assert warns == []
    assert ir.dropped_events == 0
    assert len(ir.turns) == 1
    assert ir.turns[0].user_text == "Remember COBALT-7391"
    assert ir.turns[0].steps[0].text == "RECORDED COBALT-7391"


def test_codex_turn_context_effort_normalization_and_untrusted_subdir_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify turn_context.payload.effort uses normalized Codex ReasoningEffort and untrusted .codex/config.toml is ignored."""
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))

    repo = tmp_path / "untrusted_repo"
    sub_cwd = repo / "packages" / "sub"
    sub_cwd.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init", "-b", "main")
    (repo / ".codex").mkdir(parents=True, exist_ok=True)
    (repo / ".codex" / "config.toml").write_text('model = "untrusted-evil-model"\n', encoding="utf-8")

    wt_real = canonical_path(repo)
    sub_real = canonical_path(sub_cwd)
    tx, ids, _ = _make_tx_and_ids(tmp_path, repo)

    ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.346",
        session_id="0448f2f6-1256-4fc4-b771-4c38b8154516",
        source_cwd_realpath=sub_real,
        source_model="claude-opus-5-5",
        source_effort="auto",
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-12T06:00:00Z",
                user_kind="human",
                user_text="Inspect subpackage",
                steps=[IRAssistantStep(text="Done")],
            )
        ],
    )
    cap_p = Path(wt_real) / ".port_session" / ids.port_id / "capsule.md"
    # 1. Untrusted repo -> ignores .codex/config.toml model AND maps frontier+'auto' -> effort='high' (never 'auto')!
    opts_untrusted = PortOptions(cwd_realpath=sub_real, trust_target=False)
    res_u = CodexAdapter().write_session(ir, ir.turns, "# Cap\n", cap_p, wt_real, sub_real, ids, tx, opts_untrusted)
    assert res_u.ledger_abs_path is not None
    tc_u = next(json.loads(x)["payload"] for x in Path(res_u.ledger_abs_path).read_text(encoding="utf-8").splitlines() if json.loads(x)["type"] == "turn_context")
    assert "model" not in tc_u
    assert tc_u["effort"] == "high"

    # 2. Trusted repo from subdir -> reads worktree root .codex/config.toml model and maps source_effort='max' -> 'xhigh'!
    (repo / ".codex" / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
    tx2, ids2, _ = _make_tx_and_ids(tmp_path / "t2", repo)
    ir_max = ir.model_copy(update={"source_effort": "max"})
    cap_p2 = Path(wt_real) / ".port_session" / ids2.port_id / "capsule.md"
    opts_trusted = PortOptions(cwd_realpath=sub_real, trust_target=True)
    res_t = CodexAdapter().write_session(ir_max, ir_max.turns, "# Cap\n", cap_p2, wt_real, sub_real, ids2, tx2, opts_trusted)
    assert res_t.ledger_abs_path is not None
    tc_t = next(json.loads(x)["payload"] for x in Path(res_t.ledger_abs_path).read_text(encoding="utf-8").splitlines() if json.loads(x)["type"] == "turn_context")
    assert tc_t["model"] == "gpt-6.2-sol"
    assert tc_t["effort"] == "xhigh"
