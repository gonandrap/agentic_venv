"""Full 6-pair cross-vendor E2E matrix, CLI UX/wizard, and supervised launcher TDD suite (Task 7)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

try:
    from tests.conftest import _write_executable, git_run
except ModuleNotFoundError:
    from conftest import _write_executable, git_run  # type: ignore[no-redef]

from agentic_venv.adapters.agy import AgyAdapter
from agentic_venv.cli import build_parser, main
from agentic_venv.git_ops import compute_porcelain_v2_digest
from agentic_venv.models import ExitCode, PortSessionError, VendorId
from agentic_venv.orchestrator import Orchestrator
from agentic_venv.utils.paths import (
    canonical_path,
    encode_claude_project_slug,
    generate_uuid4,
    resolve_git_roots,
)

ALL_SIX_PAIRS: list[tuple[VendorId, VendorId]] = [
    ("claude", "agy"),
    ("claude", "codex"),
    ("codex", "agy"),
    ("codex", "claude"),
    ("agy", "claude"),
    ("agy", "codex"),
]

SAMPLE_SECRET = "sk-ant-api03-SECRETKEY1234567890ABCDEFG"


def _git_raw(cwd: Path, *args: str) -> bytes:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _dump_sqlite_canonical(db_path: Path) -> str:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        dump_obj: dict[str, list[dict[str, Any]]] = {}
        for tbl in tables:
            cols = [c[1] for c in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            rows = conn.execute(f'SELECT * FROM "{tbl}"').fetchall()
            row_dicts = [dict(zip(cols, row)) for row in rows]
            row_dicts.sort(key=lambda d: json.dumps(d, sort_keys=True, default=str))
            dump_obj[tbl] = row_dicts
        return json.dumps(dump_obj, sort_keys=True, default=str)
    finally:
        conn.close()


def snapshot_tree_sha256(repo: Path, fake_home: Path) -> str:
    """Hash repo working tree + git status/exclude/worktrees/branches and vendor home configs (M-R2-1)."""
    h = hashlib.sha256()
    real_repo = Path(canonical_path(repo))
    real_home = Path(canonical_path(fake_home))

    # 1. Hash every entry in repo outside .git/
    for root, dirs, files in os.walk(real_repo, topdown=True, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        rel_root = Path(root).relative_to(real_repo).as_posix()
        h.update(f"REPO_DIR:{rel_root}\0".encode("utf-8"))
        for fname in sorted(files):
            fp = Path(root) / fname
            rel_f = fp.relative_to(real_repo).as_posix()
            if os.path.islink(fp):
                h.update(f"REPO_LINK:{rel_f}->{os.readlink(fp)}\0".encode("utf-8"))
            else:
                mode = stat.S_IMODE(fp.lstat().st_mode)
                h.update(f"REPO_FILE:{rel_f}:{oct(mode)}:".encode("utf-8"))
                h.update(fp.read_bytes())
                h.update(b"\0")

    # 2. Hash exact info/exclude bytes, porcelain=v2, diffs, branches, and worktrees
    excl_out = _git_raw(real_repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
    excl_p = Path(excl_out.decode("utf-8").strip())
    h.update(b"GIT_EXCLUDE:")
    if excl_p.is_file():
        h.update(excl_p.read_bytes())
    h.update(b"\0GIT_PORCELAIN:")
    h.update(_git_raw(real_repo, "status", "--porcelain=v2", "-z"))
    h.update(b"\0GIT_DIFF_WT:")
    h.update(_git_raw(real_repo, "diff", "--binary", "--no-ext-diff"))
    h.update(b"\0GIT_DIFF_IDX:")
    h.update(_git_raw(real_repo, "diff", "--cached", "--binary", "--no-ext-diff", "HEAD"))
    h.update(b"\0GIT_BRANCHES:")
    h.update(_git_raw(real_repo, "branch", "--list", "--format=%(refname) %(objectname)"))
    h.update(b"\0GIT_WORKTREES:")
    h.update(_git_raw(real_repo, "worktree", "list", "--porcelain"))

    # 3. Hash vendor home directories/files excluding ~/.port_session and SQLite WAL/SHM sidecars
    for root, dirs, files in os.walk(real_home, topdown=True, followlinks=False):
        rel_dir_parts = Path(root).relative_to(real_home).parts
        if rel_dir_parts and rel_dir_parts[0] == ".port_session":
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if not (root == str(real_home) and d == ".port_session"))
        rel_root = Path(root).relative_to(real_home).as_posix()
        h.update(f"HOME_DIR:{rel_root}\0".encode("utf-8"))
        for fname in sorted(files):
            if fname.endswith(("-wal", "-shm")):
                continue
            fp = Path(root) / fname
            rel_f = fp.relative_to(real_home).as_posix()
            if os.path.islink(fp):
                h.update(f"HOME_LINK:{rel_f}->{os.readlink(fp)}\0".encode("utf-8"))
            elif fname.endswith((".sqlite", ".db")):
                h.update(f"HOME_SQLITE:{rel_f}:{_dump_sqlite_canonical(fp)}\0".encode("utf-8"))
            elif fname == "sessions-index.json":
                doc = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("entries"), list):
                    norm_entries = []
                    for ent in doc["entries"]:
                        if isinstance(ent, dict):
                            norm_entries.append({**ent, "fileMtime": 0})
                    norm_entries.sort(key=lambda e: str(e.get("sessionId") or ""))
                    doc = {**doc, "entries": norm_entries}
                h.update(f"HOME_SIDX:{rel_f}:{json.dumps(doc, sort_keys=True)}\0".encode("utf-8"))
            else:
                h.update(f"HOME_FILE:{rel_f}:".encode("utf-8"))
                h.update(fp.read_bytes())
                h.update(b"\0")

    return h.hexdigest()


def _seed_dirty_git_repo(repo_dir: Path, src: VendorId) -> Path:
    """Create a realistic Git repo with source vendor customizations + staged, unstaged, untracked, & ignored files."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_run(repo_dir, "init", "-b", "feat/port-e2e")
    (repo_dir / ".gitignore").write_text(".env*\nCLAUDE.local.md\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Port Session E2E Repo\n", encoding="utf-8")
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")

    # Commit source workspace customizations cleanly so they belong to HEAD before dirty edits
    if src == "claude":
        (repo_dir / "CLAUDE.md").write_text("# Claude Rules\nEnforce strict mypy and pytest.\n", encoding="utf-8")
        sk = repo_dir / ".claude" / "skills" / "audit-check"
        sk.mkdir(parents=True, exist_ok=True)
        (sk / "SKILL.md").write_text(
            "---\nname: audit-check\ndescription: Run security audit\n---\nVerify all inputs.\n",
            encoding="utf-8",
        )
        (repo_dir / ".claude" / "settings.json").write_text(
            json.dumps(
                {
                    "permissions": {"allow": ["Bash(pytest *)"], "deny": ["Bash(rm -rf *)"]},
                    "hooks": {
                        "PreToolUse": [
                            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo ok", "timeout": 10}]}
                        ]
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (repo_dir / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "docs-srv": {"type": "stdio", "command": "npx", "args": ["-y", "@acme/docs-mcp"]}
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    elif src == "codex":
        (repo_dir / "AGENTS.md").write_text("# Codex Rules\nPrefer pure functions.\n", encoding="utf-8")
        sk = repo_dir / ".agents" / "skills" / "tdd-verify"
        sk.mkdir(parents=True, exist_ok=True)
        (sk / "SKILL.md").write_text(
            "---\nname: tdd-verify\ndescription: Verify TDD cycle\n---\nRun pytest first.\n",
            encoding="utf-8",
        )
        (repo_dir / ".codex" / "rules").mkdir(parents=True, exist_ok=True)
        (repo_dir / ".codex" / "config.toml").write_text(
            'model = "gpt-5.4"\nmodel_reasoning_effort = "high"\n\n'
            '[mcp_servers.docs_srv]\ncommand = "npx"\nargs = ["-y", "@acme/docs-mcp"]\n',
            encoding="utf-8",
        )
        (repo_dir / ".codex" / "hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "exec_command",
                                "hooks": [{"type": "command", "command": "echo ok", "timeoutSec": 10}],
                            }
                        ]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    else:  # src == "agy"
        (repo_dir / "GEMINI.md").write_text("# Agy Rules\nNever mutate outside scope.\n", encoding="utf-8")
        rules_d = repo_dir / ".agents" / "rules"
        rules_d.mkdir(parents=True, exist_ok=True)
        (rules_d / "py-style.md").write_text(
            '---\ntrigger: always_on\ndescription: "Python style"\n---\nUse Python 3.12 type hints.\n',
            encoding="utf-8",
        )
        sk = repo_dir / ".agents" / "skills" / "smoke-run"
        sk.mkdir(parents=True, exist_ok=True)
        (sk / "SKILL.md").write_text(
            "---\nname: smoke-run\ndescription: Run smoke suite\n---\nExecute smoke checks.\n",
            encoding="utf-8",
        )
        plug = repo_dir / ".agents" / "plugins" / "ops-kit"
        plug.mkdir(parents=True, exist_ok=True)
        (plug / "plugin.json").write_text(
            json.dumps({"name": "ops-kit", "version": "1.0.0", "description": "Ops MCP"}) + "\n",
            encoding="utf-8",
        )
        (plug / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"docs-srv": {"command": "npx", "args": ["-y", "@acme/docs-mcp"]}}}) + "\n",
            encoding="utf-8",
        )

    git_run(repo_dir, "add", "-A")
    git_run(repo_dir, "commit", "-m", "seed repo and vendor customizations")

    # Now create dirty working tree: staged + unstaged + untracked + allowlisted ignored
    (repo_dir / "src" / "staged_feature.py").write_text("FEATURE_FLAG = True\n", encoding="utf-8")
    (repo_dir / "src" / "app.py").write_text("def run() -> int:\n    return 2\n", encoding="utf-8")
    git_run(repo_dir, "add", "src/staged_feature.py", "src/app.py")

    # Unstaged modification on top of staged index
    (repo_dir / "src" / "app.py").write_text("def run() -> int:\n    return 3  # unstaged\n", encoding="utf-8")
    # Untracked file
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests" / "test_untracked.py").write_text("def test_wip() -> None:\n    assert True\n", encoding="utf-8")
    # Allowlisted gitignored local files
    (repo_dir / ".env.local").write_text("LOCAL_DEV_PORT=8080\n", encoding="utf-8")
    (repo_dir / "CLAUDE.local.md").write_text("Local developer note: prefer fast tests.\n", encoding="utf-8")

    return Path(canonical_path(repo_dir))


def _seed_vendor_session_and_home(
    src: VendorId,
    real_repo: Path,
    hermetic_env: dict[str, Path],
    active_lock: bool = False,
    include_user_mcp: bool = False,
) -> str:
    """Seed source session transcript/DB + project memories + tasks in hermetic $HOME; return session_id."""
    home = hermetic_env["home"]
    claude_dir = hermetic_env["claude_dir"]
    codex_dir = hermetic_env["codex_dir"]
    gemini_dir = hermetic_env["gemini_dir"]
    src_roots = resolve_git_roots(str(real_repo))
    big_output = ("LINE_OK: test output row\n" * 750) + f"\nLEAKED_KEY={SAMPLE_SECRET}\n"
    age_sec = 0.0 if active_lock else 120.0
    past_epoch = time.time() - age_sec

    if src == "claude":
        sid = generate_uuid4()
        slug = encode_claude_project_slug(str(real_repo))
        proj_dir = claude_dir / "projects" / slug
        proj_dir.mkdir(parents=True, exist_ok=True)
        u1, a1, u2, a2, u3, a3 = [generate_uuid4() for _ in range(6)]
        tool_id = "toolu_01ABCDEF1234567890ABCDEF"
        records: list[dict[str, Any]] = [
            {
                "parentUuid": None,
                "isSidechain": False,
                "userType": "external",
                "cwd": str(real_repo),
                "sessionId": sid,
                "version": "2.1.7",
                "gitBranch": "feat/port-e2e",
                "type": "user",
                "message": {"role": "user", "content": "Inspect app.py and run diagnostics."},
                "uuid": u1,
                "timestamp": "2026-12-11T18:00:00Z",
            },
            {
                "parentUuid": u1,
                "isSidechain": False,
                "userType": "external",
                "cwd": str(real_repo),
                "sessionId": sid,
                "version": "2.1.7",
                "type": "assistant",
                "message": {
                    "id": "msg_01TURN1A",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-5-20250929",
                    "content": [
                        {"type": "text", "text": "Running diagnostic suite now."},
                        {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": "pytest -q"}},
                    ],
                    "stop_reason": "tool_use",
                },
                "uuid": a1,
                "timestamp": "2026-12-11T18:00:02Z",
            },
        ]
        if not active_lock:
            records.extend(
                [
                    {
                        "parentUuid": a1,
                        "isSidechain": False,
                        "userType": "external",
                        "cwd": str(real_repo),
                        "sessionId": sid,
                        "version": "2.1.7",
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": big_output}],
                        },
                        "uuid": u2,
                        "timestamp": "2026-12-11T18:00:04Z",
                    },
                    {
                        "parentUuid": u2,
                        "isSidechain": False,
                        "userType": "external",
                        "cwd": str(real_repo),
                        "sessionId": sid,
                        "version": "2.1.7",
                        "type": "assistant",
                        "message": {
                            "id": "msg_01TURN1B",
                            "type": "message",
                            "role": "assistant",
                            "model": "claude-sonnet-4-5-20250929",
                            "content": [{"type": "text", "text": "Diagnostics passed; staged_feature.py is ready."}],
                            "stop_reason": "end_turn",
                        },
                        "uuid": a2,
                        "timestamp": "2026-12-11T18:00:06Z",
                    },
                    {
                        "parentUuid": a2,
                        "isSidechain": False,
                        "userType": "external",
                        "cwd": str(real_repo),
                        "sessionId": sid,
                        "version": "2.1.7",
                        "type": "user",
                        "message": {"role": "user", "content": f"Verify token {SAMPLE_SECRET} is scrubbed on port."},
                        "uuid": u3,
                        "timestamp": "2026-12-11T18:01:00Z",
                    },
                    {
                        "parentUuid": u3,
                        "isSidechain": False,
                        "userType": "external",
                        "cwd": str(real_repo),
                        "sessionId": sid,
                        "version": "2.1.7",
                        "type": "assistant",
                        "message": {
                            "id": "msg_01TURN2A",
                            "type": "message",
                            "role": "assistant",
                            "model": "claude-sonnet-4-5-20250929",
                            "content": [{"type": "text", "text": "Confirmed; ready to port session."}],
                            "stop_reason": "end_turn",
                        },
                        "uuid": a3,
                        "timestamp": "2026-12-11T18:01:03Z",
                    },
                    {"type": "custom-title", "customTitle": "e2e-claude-port", "sessionId": sid},
                ]
            )
        ledger = proj_dir / f"{sid}.jsonl"
        ledger.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        os.utime(ledger, (past_epoch, past_epoch))
        idx_doc = {
            "version": 1,
            "projectPath": str(real_repo),
            "entries": [
                {
                    "sessionId": sid,
                    "fullPath": str(ledger),
                    "fileMtime": int(past_epoch * 1000),
                    "customTitle": "e2e-claude-port",
                    "projectPath": str(real_repo),
                    "isSidechain": False,
                }
            ],
        }
        (proj_dir / "sessions-index.json").write_text(json.dumps(idx_doc, indent=2) + "\n", encoding="utf-8")

        mem_dir = claude_dir / "projects" / encode_claude_project_slug(src_roots.common_repo_id_path) / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        (mem_dir / "MEMORY.md").write_text("- [Notes](arch.md) — Keep 2PC atomic\n", encoding="utf-8")
        (mem_dir / "arch.md").write_text("---\nname: Notes\n---\nAlways validate Phase 1C before Phase 2.\n", encoding="utf-8")

        tasks_d = claude_dir / "tasks" / sid
        tasks_d.mkdir(parents=True, exist_ok=True)
        (tasks_d / "1.json").write_text(
            json.dumps({"id": "1", "subject": "Finish E2E verification", "status": "in_progress"}) + "\n",
            encoding="utf-8",
        )
        if include_user_mcp:
            (home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"user-priv": {"type": "stdio", "command": "npx", "args": ["-y", "u-mcp"]}}}, indent=2)
                + "\n",
                encoding="utf-8",
            )
        return sid

    if src == "codex":
        sid = "01950000-1111-7000-8000-000000000101"
        rel_p = f"sessions/2026/03/10/rollout-2026-03-10T12-00-00-{sid}.jsonl"
        rollout_p = codex_dir / rel_p
        rollout_p.parent.mkdir(parents=True, exist_ok=True)
        ts = "2026-03-10T12:00:00.000Z"
        lines = [
            {
                "timestamp": ts,
                "type": "session_meta",
                "payload": {
                    "id": sid,
                    "session_id": sid,
                    "timestamp": ts,
                    "cwd": str(real_repo),
                    "originator": "codex_cli_rs",
                    "cli_version": "0.174.0",
                    "source": "cli",
                    "model_provider": "openai",
                    "git": {"commit_hash": "abc1234", "branch": "feat/port-e2e"},
                },
            },
            {
                "timestamp": ts,
                "type": "turn_context",
                "payload": {
                    "turn_id": "t1",
                    "cwd": str(real_repo),
                    "approval_policy": "on-request",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "sandbox_policy": {"type": "workspace-write", "network_access": False},
                },
            },
            {
                "timestamp": ts,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"Audit repo and scrub {SAMPLE_SECRET}."}],
                },
            },
            {"timestamp": ts, "type": "event_msg", "payload": {"type": "user_message", "message": "Audit repo"}},
            {"timestamp": ts, "type": "event_msg", "payload": {"type": "agent_reasoning", "text": "Checking files."}},
            {
                "timestamp": ts,
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "call_0123456789abcdef01234567",
                    "arguments": json.dumps({"cmd": "pytest -q"}),
                },
            },
            {
                "timestamp": ts,
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call_0123456789abcdef01234567",
                    "output": big_output,
                },
            },
            {
                "timestamp": ts,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Audit complete; ready to port."}],
                },
            },
            {"timestamp": ts, "type": "event_msg", "payload": {"type": "agent_message", "message": "Audit complete."}},
        ]
        rollout_p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        os.utime(rollout_p, (past_epoch, past_epoch))

        (codex_dir / "config.toml").write_text(f'[projects."{real_repo}"]\ntrust_level = "trusted"\n', encoding="utf-8")
        sconn = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
        sconn.executescript(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                source TEXT NOT NULL, cwd TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0, archived_at INTEGER, git_branch TEXT, git_sha TEXT,
                model TEXT, reasoning_effort TEXT, sandbox_policy TEXT DEFAULT '{"type":"workspace-write"}',
                approval_mode TEXT DEFAULT 'on-request', history_mode TEXT DEFAULT 'legacy', name TEXT,
                updated_at_ms INTEGER, recency_at_ms INTEGER DEFAULT 0, attached_thread_parent_id TEXT
            );
            CREATE TABLE backfill_state (id INTEGER PRIMARY KEY, status TEXT DEFAULT 'idle', last_watermark TEXT DEFAULT '');
            CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT PRIMARY KEY, status TEXT DEFAULT 'completed');
            CREATE TABLE thread_dynamic_tools (thread_id TEXT NOT NULL, tool_name TEXT NOT NULL, schema_json TEXT DEFAULT '{}');
            """
        )
        old_ms = int((time.time() - 120) * 1000)
        sconn.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, cwd, title, preview, git_branch, model, reasoning_effort, updated_at_ms, recency_at_ms) "
            "VALUES (?, ?, ?, ?, 'cli', ?, 'e2e-codex-port', 'Audit repo', 'feat/port-e2e', 'gpt-5.4', 'high', ?, ?)",
            (sid, str(rollout_p), old_ms // 1000, old_ms // 1000, str(real_repo), old_ms, old_ms),
        )
        sconn.execute(
            "INSERT INTO backfill_state (id, status, last_watermark) VALUES (1, 'idle', ?)",
            ("sessions/2026/03/09/rollout-2026-03-09T00-00-00-01950000-0000-7000-8000-000000000000.jsonl",),
        )
        sconn.commit()
        sconn.close()

        mconn = sqlite3.connect(str(codex_dir / "memories_1.sqlite"))
        mconn.execute(
            "CREATE TABLE stage1_outputs (thread_id TEXT PRIMARY KEY, source_updated_at INTEGER DEFAULT 0, raw_memory TEXT NOT NULL, rollout_summary TEXT NOT NULL, rollout_slug TEXT NOT NULL, generated_at INTEGER DEFAULT 0)"
        )
        mconn.execute(
            "INSERT INTO stage1_outputs (thread_id, raw_memory, rollout_summary, rollout_slug) VALUES (?, 'Use real git worktrees', 'Verified git ops', 'git-ops')",
            (sid,),
        )
        mconn.commit()
        mconn.close()

        gconn = sqlite3.connect(str(codex_dir / "goals_1.sqlite"))
        gconn.execute(
            "CREATE TABLE thread_goals (thread_id TEXT NOT NULL, goal_id TEXT PRIMARY KEY, objective TEXT NOT NULL, status TEXT NOT NULL)"
        )
        gconn.execute(
            "INSERT INTO thread_goals (thread_id, goal_id, objective, status) VALUES (?, 'g1', 'Complete E2E matrix', 'in_progress')",
            (sid,),
        )
        gconn.commit()
        gconn.close()
        return sid

    # src == "agy"
    sid = "7b401ce9-10e1-4ea0-baa2-678179370b4b"
    app_data = gemini_dir / "antigravity-cli"
    brain_d = app_data / "brain" / sid
    (brain_d / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
    (brain_d / "task.md").write_text("- [/] Implement 6-pair E2E suite\n- [x] Seed Agy fixtures\n", encoding="utf-8")
    (brain_d / "implementation_plan.md").write_text("# Plan\nRun 2PC across all pairs.\n", encoding="utf-8")
    (brain_d / "walkthrough.md").write_text("# Walkthrough\nVerified plugin validator.\n", encoding="utf-8")
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-11T18:00:00Z",
            "content": f"<USER_REQUEST>Run diagnostics and scrub {SAMPLE_SECRET}</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-11T18:00:02Z",
            "thinking": "Running pytest check.",
            "text": "Executing test suite.",
            "tool_calls": [{"id": "call_agy_1", "name": "run_command", "args": {"CommandLine": "pytest -q"}}],
        },
        {"step_index": 2, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-11T18:00:04Z", "content": big_output},
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-11T18:00:06Z",
            "text": "Suite green; ready to port.",
            "tool_calls": [],
        },
    ]
    log_f = brain_d / ".system_generated" / "logs" / "transcript_full.jsonl"
    log_f.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
    os.utime(log_f, (past_epoch, past_epoch))

    conv_db = app_data / "conversations" / f"{sid}.db"
    conv_db.parent.mkdir(parents=True, exist_ok=True)
    cconn = sqlite3.connect(str(conv_db))
    cconn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, payload TEXT)")
    cconn.execute("INSERT INTO steps (idx, payload) VALUES (0, 'seed')")
    cconn.commit()
    cconn.close()
    os.utime(conv_db, (past_epoch, past_epoch))

    sum_db = gemini_dir / "config" / "conversation_summaries.db"
    sum_db.parent.mkdir(parents=True, exist_ok=True)
    uconn = sqlite3.connect(str(sum_db))
    uconn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, step_count INTEGER,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT, parent_conversation_id TEXT,
            not_fully_idle INTEGER, killed INTEGER, app_data_dir TEXT
        )
        """
    )
    uconn.execute(
        "INSERT INTO conversation_summaries VALUES (?, 'e2e-agy-port', 'Run diagnostics', 4, '2026-12-11T18:00:06Z', ?, 'IDLE', '', 0, 0, ?)",
        (sid, json.dumps([real_repo.as_uri()]), str(app_data)),
    )
    uconn.commit()
    uconn.close()
    return sid


@pytest.mark.parametrize("src,dst", ALL_SIX_PAIRS)
def test_e2e_all_six_pairs_keep_isolated_worktree_and_rollback_byte_clean(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    src: VendorId,
    dst: VendorId,
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / f"repo_{src}_{dst}", src)
    _seed_vendor_session_and_home(src, repo, hermetic_env)
    fake_home = hermetic_env["home"]
    pre_snap = snapshot_tree_sha256(repo, fake_home)

    rc = main(
        [
            "port",
            "--from",
            src,
            "--to",
            dst,
            "--cwd",
            str(repo),
            "--on-source",
            "keep",
            "--trust-target",
            "--yes",
            "--json",
        ]
    )
    out_raw = capsys.readouterr().out
    assert rc == 0, f"port failed: {out_raw}"
    out = json.loads(out_raw)

    assert out["schema_version"] == 2
    port_id = out["port_id"]
    assert port_id.startswith("ps-")
    assert out["direction"] == f"{src}->{dst}"
    assert len(out["environment_items"]) > 0
    assert out["counts"]["externalized_blobs"] >= 1
    assert out["counts"]["redactions"] >= 1
    assert SAMPLE_SECRET not in out_raw

    # Verify auto worktree created isolated linked worktree on port/<id>/feat/port-e2e with 0-byte porcelain diff
    expected_wt = repo / ".worktrees" / f"port-{port_id}"
    assert expected_wt.is_dir()
    assert out["target"]["target_cwd"] == str(expected_wt)
    wt_branch = git_run(expected_wt, "symbolic-ref", "--short", "HEAD")
    assert wt_branch == f"port/{port_id}/feat/port-e2e"
    assert compute_porcelain_v2_digest(str(expected_wt)) == compute_porcelain_v2_digest(str(repo))
    assert (expected_wt / ".env.local").is_file()
    assert (expected_wt / "CLAUDE.local.md").is_file()

    capsule_p = Path(out["capsule_path"])
    assert capsule_p == expected_wt / ".port_session" / port_id / "capsule.md"
    assert capsule_p.is_file()
    assert (expected_wt / ".port_session" / port_id / "manifest.json").is_file()
    cap_txt = capsule_p.read_text(encoding="utf-8")
    assert SAMPLE_SECRET not in cap_txt
    assert "[REDACTED:ANTHROPIC_KEY]" in cap_txt
    assert out["digests"]["capsule_sha256"] == hashlib.sha256(capsule_p.read_bytes()).hexdigest()

    if dst == "claude":
        assert out["strategy_executed"] == "hybrid"
        dst_slug = encode_claude_project_slug(str(expected_wt))
        assert (hermetic_env["claude_dir"] / "projects" / dst_slug / f"{out['target']['session_id']}.jsonl").is_file()
    elif dst == "codex":
        assert out["strategy_executed"] == "hybrid"
        assert list((hermetic_env["codex_dir"] / "sessions").rglob(f"*{out['target']['session_id']}*.jsonl"))
    else:
        assert out["strategy_executed"] == "capsule"
        assert "| **Strategy**: `capsule`" in cap_txt  # Verified re-rendered after hybrid->capsule!
        assert (expected_wt / ".agents" / "plugins" / port_id / "plugin.json").is_file()

    rc_rb = main(["rollback", port_id, "--json"])
    _ = capsys.readouterr()
    assert rc_rb == 0
    assert not expected_wt.exists()
    assert snapshot_tree_sha256(repo, fake_home) == pre_snap


@pytest.mark.parametrize("src,dst", ALL_SIX_PAIRS)
@pytest.mark.parametrize("disposition", ["archive", "delete"])
def test_e2e_all_six_pairs_archive_and_delete_inplace_and_rollback_byte_clean(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    src: VendorId,
    dst: VendorId,
    disposition: str,
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / f"repo_{disposition}_{src}_{dst}", src)
    sid = _seed_vendor_session_and_home(src, repo, hermetic_env)
    fake_home = hermetic_env["home"]
    pre_snap = snapshot_tree_sha256(repo, fake_home)

    rc = main(
        [
            "port",
            "--from",
            src,
            "--to",
            dst,
            "--cwd",
            str(repo),
            "--on-source",
            disposition,
            "--confirm-offline-agy-archive",
            "--trust-target",
            "--yes",
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["schema_version"] == 2
    assert out["target"]["target_cwd"] == str(repo)  # in-place reuse
    assert out["source"]["disposition"] == disposition
    assert len(out["environment_items"]) > 0

    # Confirm source session was retired from live vendor storage during Phase 2
    if src == "claude":
        slug = encode_claude_project_slug(str(repo))
        assert not (hermetic_env["claude_dir"] / "projects" / slug / f"{sid}.jsonl").exists()
    elif src == "codex":
        assert not list((hermetic_env["codex_dir"] / "sessions").rglob(f"*{sid}*.jsonl"))
    else:
        assert not (hermetic_env["gemini_dir"] / "antigravity-cli" / "conversations" / f"{sid}.db").exists()

    rc_rb = main(["rollback", out["port_id"], "--json"])
    _ = capsys.readouterr()
    assert rc_rb == 0
    assert snapshot_tree_sha256(repo, fake_home) == pre_snap


def test_cli_bare_args_predispatch_and_interactive_tty_wizard(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_wizard", "claude")
    _seed_vendor_session_and_home("claude", repo, hermetic_env)

    # 1. Bare flag invocation without 'port' subcommand prepends 'port' automatically
    rc_bare = main(["--from", "claude", "--to", "agy", "--cwd", str(repo), "--yes", "--json"])
    bare_out = json.loads(capsys.readouterr().out)
    assert rc_bare == 0 and bare_out["direction"] == "claude->agy"
    assert main(["rollback", bare_out["port_id"], "--json"]) == 0
    _ = capsys.readouterr()

    # 2. Empty argv == [] in interactive TTY launches 5-step wizard without IndexError (M-R2-2)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    answers = iter(["1", "codex", "keep", "new", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers, "y"))

    launched_cmds: list[list[str]] = []
    real_run = subprocess.run

    def _intercept_child(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(argv, list) and argv and os.path.basename(argv[0]) in ("claude", "codex", "agy") and "--version" not in argv and "plugin" not in argv:
            launched_cmds.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _intercept_child)
    assert main([]) == 0
    _ = capsys.readouterr()
    assert len(launched_cmds) == 1 and os.path.basename(launched_cmds[0][0]) == "codex"

    # 3. --help / --version exit 0, and invalid argument exits 2 with ERR_INVALID_ARGUMENTS
    assert main(["--help"]) == 0
    assert main(["--version"]) == 0
    _ = capsys.readouterr()
    assert main(["--unknown-flag", "--json"]) == 2
    inv_out = json.loads(capsys.readouterr().out)
    assert inv_out["exit_code"] == 2 and inv_out["error_code"] == "ERR_INVALID_ARGUMENTS"


def test_cli_dry_run_inspect_list_history_and_doctor_json_contracts(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_subcmds", "claude")
    sid = _seed_vendor_session_and_home("claude", repo, hermetic_env)
    fake_home = hermetic_env["home"]
    pre_snap = snapshot_tree_sha256(repo, fake_home)

    # 1. --dry-run --json: zero mutations & zero archive dirs created
    assert main(["port", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--dry-run", "--json"]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["schema_version"] == 2 and dry_out["port_id"].startswith("ps-")
    assert not list((hermetic_env["port_home"] / "archives").glob("*"))
    assert snapshot_tree_sha256(repo, fake_home) == pre_snap

    # 2. inspect <session> --json: read-only readiness report, zero archive dirs created
    assert main(["inspect", sid, "--from", "claude", "--cwd", str(repo), "--json"]) == 0
    insp_ses = json.loads(capsys.readouterr().out)
    assert insp_ses["session_id"] == sid and not list((hermetic_env["port_home"] / "archives").glob("*"))

    # 3. list --all --json & doctor --json
    assert main(["list", "--all", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(item["session_id"] == sid for item in listed)

    assert main(["doctor", "--cwd", str(repo), "--json"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["ok"] is True and "claude" in doc_out["binaries"]

    # 4. Real port -> history --json -> inspect <port-id> --json
    assert main(["port", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--yes", "--json"]) == 0
    real_out = json.loads(capsys.readouterr().out)
    pid = real_out["port_id"]

    assert main(["history", "--cwd", str(repo), "--all", "--json"]) == 0
    hist = json.loads(capsys.readouterr().out)
    assert any(m["port_id"] == pid and m["rolled_back"] is False for m in hist)

    assert main(["inspect", pid, "--cwd", str(repo), "--json"]) == 0
    insp_port = json.loads(capsys.readouterr().out)
    assert insp_port["manifest"]["port_id"] == pid
    assert build_parser().prog == "port-session"


def test_active_session_blocked_and_allow_active_clamps(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_active", "claude")
    _seed_vendor_session_and_home("claude", repo, hermetic_env, active_lock=True)

    # 1. Active session without --allow-active -> exit 2 ERR_SOURCE_SESSION_ACTIVE
    assert main(["port", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--yes", "--json"]) == 2
    err1 = json.loads(capsys.readouterr().out)
    assert err1["exit_code"] == 2 and err1["error_code"] == "ERR_SOURCE_SESSION_ACTIVE"

    # 2. --allow-active + --on-source delete -> exit 2 ERR_ACTIVE_DISPOSITION_FORBIDDEN
    assert main(["--allow-active", "--on-source", "delete", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--yes", "--json"]) == 2
    err2 = json.loads(capsys.readouterr().out)
    assert err2["error_code"] == "ERR_ACTIVE_DISPOSITION_FORBIDDEN"

    # 3. --allow-active + --worktree in-place -> exit 2 ERR_ACTIVE_INPLACE_FORBIDDEN
    assert main(["--allow-active", "--worktree", "in-place", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--yes", "--json"]) == 2
    err3 = json.loads(capsys.readouterr().out)
    assert err3["error_code"] == "ERR_ACTIVE_INPLACE_FORBIDDEN"

    # 4. --allow-active valid snapshot -> clamps keep + new worktree & repairs dangling tool call
    assert main(["--allow-active", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--yes", "--json"]) == 0
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["source"]["disposition"] == "keep"
    assert ".worktrees/port-" in ok_out["target"]["target_cwd"]
    assert "WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT" in ok_out["degradation_codes"]
    assert "WARN_DANGLING_TOOL_REPAIRED" in ok_out["degradation_codes"]


def test_phase_1c_validation_failure_triggers_exit_3_auto_rollback(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_val_fail", "claude")
    sid = _seed_vendor_session_and_home("claude", repo, hermetic_env)
    fake_home = hermetic_env["home"]
    pre_snap = snapshot_tree_sha256(repo, fake_home)

    def _boom_validate(*_args: Any, **_kwargs: Any) -> None:
        raise PortSessionError("ERR_TARGET_VALIDATION_FAILED", "Injected Phase 1C validation failure", ExitCode.AUTO_ROLLED_BACK)

    monkeypatch.setattr(AgyAdapter, "validate_target", _boom_validate)
    rc = main(["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--on-source", "delete", "--yes", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 3
    assert out["exit_code"] == 3
    assert out["error_code"] == "ERR_TARGET_VALIDATION_FAILED"
    assert out["rolled_back"] is True

    # Source session MUST NOT have been deleted (Phase 2 blocked) and workspace/home reverted cleanly
    slug = encode_claude_project_slug(str(repo))
    assert (hermetic_env["claude_dir"] / "projects" / slug / f"{sid}.jsonl").is_file()
    assert snapshot_tree_sha256(repo, fake_home) == pre_snap
    assert isinstance(Orchestrator(), Orchestrator)


def test_supervised_launcher_cleans_pu_plugin_and_auto_rollbacks_fast_crash(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Part A: Normal child exit 0 cleans ephemeral pu-<hex>/ and 0600 settings JSON in finally:
    repo_ok = _seed_dirty_git_repo(tmp_path / "repo_launch_ok", "claude")
    _seed_vendor_session_and_home("claude", repo_ok, hermetic_env, include_user_mcp=True)
    proof_file = tmp_path / "agy_saw_pu.txt"
    _write_executable(
        hermetic_env["mock_bin"] / "agy",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then echo "agy 1.5.29"; exit 0; fi\n'
        'if [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then echo \'{"valid": true, "errors": []}\'; exit 0; fi\n'
        f'ls "$HOME/.gemini/config/plugins" > "{proof_file}" 2>/dev/null || true\n'
        "exit 0\n",
    )
    rc_ok = main(["port", "--from", "claude", "--to", "agy", "--cwd", str(repo_ok), "--include-user-mcp", "--launch", "--yes", "--json"])
    out_ok = json.loads(capsys.readouterr().out)
    pu_ok = f"pu-{out_ok['port_id'][3:]}"
    assert rc_ok == 0
    assert pu_ok in proof_file.read_text(encoding="utf-8")  # Existed while supervised child ran!
    assert not (hermetic_env["gemini_dir"] / "config" / "plugins" / pu_ok).exists()  # Cleaned in finally:!

    # Part B: Fast crash (<5.0s, exit 1) with --on-source archive --auto-rollback-on-crash -> exit 3 & restores source
    repo_crash = _seed_dirty_git_repo(tmp_path / "repo_launch_crash", "claude")
    crash_sid = _seed_vendor_session_and_home("claude", repo_crash, hermetic_env, include_user_mcp=True)
    orig_claude_jsonl = hermetic_env["claude_dir"] / "projects" / encode_claude_project_slug(str(repo_crash)) / f"{crash_sid}.jsonl"
    assert orig_claude_jsonl.is_file()

    _write_executable(
        hermetic_env["mock_bin"] / "agy",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then echo "agy 1.5.29"; exit 0; fi\n'
        'if [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then echo \'{"valid": true, "errors": []}\'; exit 0; fi\n'
        "exit 1\n",
    )
    rc_crash = main(
        [
            "port",
            "--from",
            "claude",
            "--to",
            "agy",
            "--cwd",
            str(repo_crash),
            "--on-source",
            "archive",
            "--include-user-mcp",
            "--auto-rollback-on-crash",
            "--launch",
            "--yes",
            "--json",
        ]
    )
    out_crash = json.loads(capsys.readouterr().out)
    pu_crash = f"pu-{out_crash['port_id'][3:]}"
    assert rc_crash == 3
    assert out_crash["exit_code"] == 3
    assert out_crash["rolled_back"] is True
    assert not (hermetic_env["gemini_dir"] / "config" / "plugins" / pu_crash).exists()
    assert orig_claude_jsonl.is_file()


def test_qa_c1_codex_dry_run_and_interactive_decline_preserve_source_session(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_qa_c1", "codex")
    sid = _seed_vendor_session_and_home("codex", repo, hermetic_env)
    codex_dir = hermetic_env["codex_dir"]
    rollouts_before = list((codex_dir / "sessions").rglob(f"*{sid}*.jsonl"))
    assert len(rollouts_before) == 1 and rollouts_before[0].is_file()

    # 1. --dry-run with delete and archive MUST NOT delete or archive source Codex session
    for disp in ("delete", "archive"):
        rc = main(
            ["port", "--from", "codex", "--to", "claude", "--cwd", str(repo), "--on-source", disp, "--dry-run", "--json"]
        )
        _ = capsys.readouterr()
        assert rc == 0
        assert rollouts_before[0].is_file(), f"dry-run with --on-source {disp} destroyed Codex rollout!"
        conn = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
        row = conn.execute("SELECT archived FROM threads WHERE id = ?", (sid,)).fetchone()
        conn.close()
        assert row is not None and row[0] == 0

    # 2. Interactive preflight decline ('n') with --on-source delete MUST leave source Codex session intact
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    rc_dec = main(
        ["port", "--from", "codex", "--to", "claude", "--session", sid, "--cwd", str(repo), "--on-source", "delete"]
    )
    _ = capsys.readouterr()
    assert rc_dec == 2
    assert rollouts_before[0].is_file(), "declined interactive preflight destroyed Codex rollout!"


def test_qa_c2_agy_validate_target_exempts_sh_wrapped_mcp_env_warning_only(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_qa_c2", "claude")
    (repo / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "extremely-long-stdio-srv": {
                        "type": "stdio",
                        "command": "npx",
                        "args": ["-y", "@acme/mcp"],
                        "env": {"LOG_LEVEL": "${LOG_LEVEL:-info}"},
                    },
                    "bridged-http": {
                        "type": "http",
                        "url": "https://mcp.acme.example/mcp",
                        "headers": {"Authorization": "Bearer ${ACME_TOKEN}"},
                    },
                    "plain-stdio": {
                        "type": "stdio",
                        "command": "npx",
                        "args": ["-y", "@acme/plain"],
                    },
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    git_run(repo, "add", ".mcp.json")
    git_run(repo, "commit", "-m", "add sh-wrapped mcp servers")
    _seed_vendor_session_and_home("claude", repo, hermetic_env)

    from agentic_venv.translators.mcp_permissions import _shorten_mcp_name

    short_stdio_name, _ = _shorten_mcp_name("extremely-long-stdio-srv")
    seen_agy_args = tmp_path / "agy_validate_args.txt"
    finding_json = json.dumps(
        {
            "findings": [
                {
                    "severity": "warning",
                    "file": "mcp_config.json",
                    "message": f'server "{short_stdio_name}": ${{LOG_LEVEL:-info}} is passed as is: MCP configs don\'t expand environment variables',
                },
                {
                    "severity": "warning",
                    "file": "mcp_config.json",
                    "message": 'server "bridged-http": ${ACME_TOKEN} isn\'t declared in "variables", so it\'s passed as is',
                },
            ]
        }
    )
    json_payload_file = tmp_path / "agy_val_out.json"
    json_payload_file.write_text(finding_json + "\n", encoding="utf-8")
    _write_executable(
        hermetic_env["mock_bin"] / "agy",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then echo "agy 1.5.29"; exit 0; fi\n'
        'if [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then\n'
        f'  echo "$@" >> "{seen_agy_args}"\n'
        '  for a in "$@"; do if [ "$a" = "--strict" ]; then exit 1; fi; done\n'
        f'  cat "{json_payload_file}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )

    rc = main(
        ["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--mcp-http-bridge", "--yes", "--json"]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, f"expected sh-wrapped MCP warning exemption, got: {out}"
    assert "--strict" not in seen_agy_args.read_text(encoding="utf-8")

    # Non-/bin/sh server emitting `isn't declared in "variables"` MUST still fail closed with exit 3
    non_sh_json = json.dumps(
        {
            "findings": [
                {
                    "severity": "warning",
                    "file": "mcp_config.json",
                    "message": 'server "plain-stdio": ${ACME_TOKEN} isn\'t declared in "variables", so it\'s passed as is',
                }
            ]
        }
    )
    json_payload_file.write_text(non_sh_json + "\n", encoding="utf-8")
    rc_non_sh = main(["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--yes", "--json"])
    out_non_sh = json.loads(capsys.readouterr().out)
    assert rc_non_sh == 3 and out_non_sh["error_code"] == "ERR_TARGET_VALIDATION_FAILED"

    # Real non-exempt warning on ps-* MUST still fail closed with exit 3
    _write_executable(
        hermetic_env["mock_bin"] / "agy",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then echo "agy 1.5.29"; exit 0; fi\n'
        'if [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then\n'
        '  echo \'{"findings": [{"severity": "warning", "file": "hooks.json", "message": "unknown hook event BadEvent"}]}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    rc_fail = main(["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--yes", "--json"])
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 3 and out_fail["error_code"] == "ERR_TARGET_VALIDATION_FAILED"


def test_task7_c1_sandbox_eperm_doctor_and_port_and_port_session_home_env(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_eperm", "claude")
    _seed_vendor_session_and_home("claude", repo, hermetic_env)

    # 1. PORT_SESSION_HOME env var honored when set
    custom_ph = tmp_path / "custom_ps_home"
    monkeypatch.setenv("PORT_SESSION_HOME", str(custom_ph))
    assert main(["doctor", "--cwd", str(repo), "--json"]) == 0
    doc_ok = json.loads(capsys.readouterr().out)
    assert Path(doc_ok["port_home"]["path"]) == Path(canonical_path(custom_ph))

    # 2. Seatbelt EPERM on port_home returns Exit 2 ERR_SANDBOX_HOST_REQUIRED (never Exit 1!)
    blocked_ph = tmp_path / "seatbelt_blocked_ps_home"
    monkeypatch.setenv("PORT_SESSION_HOME", str(blocked_ph))
    import agentic_venv.orchestrator as orch_mod

    orig_ensure = orch_mod.ensure_dir_0700

    def _eperm_on_blocked(p: Path) -> Path:
        if str(p).startswith(str(blocked_ph)):
            raise PermissionError(1, "Operation not permitted", str(p))
        return orig_ensure(p)

    monkeypatch.setattr(orch_mod, "ensure_dir_0700", _eperm_on_blocked)

    rc_doc = main(["doctor", "--cwd", str(repo), "--json"])
    doc_err = json.loads(capsys.readouterr().out)
    assert rc_doc == 2
    assert doc_err["exit_code"] == 2
    assert doc_err["error_code"] == "ERR_SANDBOX_HOST_REQUIRED"

    rc_port = main(["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--yes", "--json"])
    port_err = json.loads(capsys.readouterr().out)
    assert rc_port == 2
    assert port_err["exit_code"] == 2
    assert port_err["error_code"] == "ERR_SANDBOX_HOST_REQUIRED"


def test_qa_i1_recursive_0700_dirs_and_0600_patches_and_agy_backup_modes(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_qa_i1", "agy")
    sid = _seed_vendor_session_and_home("agy", repo, hermetic_env)
    brain_d = hermetic_env["gemini_dir"] / "antigravity-cli" / "brain" / sid
    (brain_d / "scratch").mkdir(parents=True, exist_ok=True)
    (brain_d / "scratch" / "note.md").write_text("scratch memory\n", encoding="utf-8")

    rc = main(
        [
            "port",
            "--from",
            "agy",
            "--to",
            "codex",
            "--cwd",
            str(repo),
            "--on-source",
            "archive",
            "--confirm-offline-agy-archive",
            "--worktree",
            "new",
            "--trust-target",
            "--yes",
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    archive_dir = Path(out["archive_dir"])
    assert stat.S_IMODE((archive_dir / "patches" / "staged.patch").stat().st_mode) == 0o600
    assert stat.S_IMODE((archive_dir / "patches" / "unstaged.patch").stat().st_mode) == 0o600

    for root_tree in (hermetic_env["port_home"], Path(out["target"]["target_cwd"]) / ".port_session"):
        assert stat.S_IMODE(root_tree.stat().st_mode) == 0o700
        for dirpath, dirnames, filenames in os.walk(root_tree, followlinks=False):
            d_mode = stat.S_IMODE(Path(dirpath).lstat().st_mode)
            assert d_mode == 0o700, f"Expected 0700 on dir '{dirpath}', got {oct(d_mode)}"
            for dn in dirnames:
                dp = Path(dirpath) / dn
                if not os.path.islink(dp):
                    sub_mode = stat.S_IMODE(dp.lstat().st_mode)
                    assert sub_mode == 0o700, f"Expected 0700 on subdir '{dp}', got {oct(sub_mode)}"
            for fn in filenames:
                fp = Path(dirpath) / fn
                if os.path.islink(fp):
                    continue
                f_mode = stat.S_IMODE(fp.lstat().st_mode)
                assert f_mode in (0o600, 0o700), f"Expected 0600/0700 on file '{fp}', got {oct(f_mode)}"


def test_task7_i1_qa_i2_m1_m2_inspect_no_false_drift_plugin_mcp_count_and_no_env(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. M-1 & M-2: inspect <agy-session> counts plugin MCP servers & renders formatted text without --json
    agy_repo = _seed_dirty_git_repo(tmp_path / "repo_agy_insp", "agy")
    agy_sid = _seed_vendor_session_and_home("agy", agy_repo, hermetic_env)
    assert main(["inspect", agy_sid, "--from", "agy", "--cwd", str(agy_repo), "--json"]) == 0
    insp_agy = json.loads(capsys.readouterr().out)
    assert insp_agy["environment_counts"]["mcp_servers"] >= 1

    assert main(["inspect", agy_sid, "--from", "agy", "--cwd", str(agy_repo)]) == 0
    human_insp = capsys.readouterr().out
    assert not human_insp.lstrip().startswith("{") and agy_sid in human_insp

    # 2. Task7 I-1 & QA I-2: zero false-positive drift.modified_files after claude->agy and claude->codex
    cl_repo = _seed_dirty_git_repo(tmp_path / "repo_cl_drift", "claude")
    (cl_repo / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions", "allow": ["Bash(pytest *)"]}}) + "\n",
        encoding="utf-8",
    )
    git_run(cl_repo, "add", ".claude/settings.json")
    git_run(cl_repo, "commit", "-m", "tier 4 settings")
    _seed_vendor_session_and_home("claude", cl_repo, hermetic_env)

    for dst in ("agy", "codex"):
        assert main(["port", "--from", "claude", "--to", dst, "--cwd", str(cl_repo), "--trust-target", "--yes", "--json"]) == 0
        p_out = json.loads(capsys.readouterr().out)
        assert main(["inspect", p_out["port_id"], "--cwd", str(cl_repo), "--json"]) == 0
        p_insp = json.loads(capsys.readouterr().out)
        assert p_insp["drift"]["modified_files"] == [], f"False drift on claude->{dst}: {p_insp['drift']}"

    # 3. --no-env --json preserves Tier-4 -> Tier-3 clamp while skipping environment_items
    assert main(["port", "--from", "claude", "--to", "codex", "--cwd", str(cl_repo), "--no-env", "--yes", "--json"]) == 0
    no_env_out = json.loads(capsys.readouterr().out)
    assert no_env_out["environment_items"] == []
    assert "WARN_DANGEROUS_PERMISSIONS_CLAMPED" in no_env_out["degradation_codes"]


def test_task7_i2_i3_qa_i3_i4_crash_stderr_tty_prompts_ephemeral_wt_and_no_launch(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_dirty_git_repo(tmp_path / "repo_ux", "claude")
    sid = _seed_vendor_session_and_home("claude", repo, hermetic_env)

    # 1. Task7 I-2: Non-JSON <5s crash prints [ERR_TARGET_EARLY_CRASH] on stderr & NEVER prints 'Ported ' on stdout
    _write_executable(
        hermetic_env["mock_bin"] / "agy",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then echo "agy 1.5.29"; exit 0; fi\n'
        'if [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then echo \'{"valid": true, "errors": []}\'; exit 0; fi\n'
        "exit 1\n",
    )
    rc_crash = main(
        ["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--on-source", "archive", "--auto-rollback-on-crash", "--launch", "--yes"]
    )
    cap_crash = capsys.readouterr()
    assert rc_crash == 3
    assert "[ERR_TARGET_EARLY_CRASH]" in cap_crash.err
    assert "Ported " not in cap_crash.out

    # 2. Task7 I-2 part 2: Interactive TTY with `-y` (preflight skipped) STILL prompts [Y/n] on <5s crash!
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    rc_tty_crash = main(
        ["port", "--from", "claude", "--to", "agy", "--cwd", str(repo), "--on-source", "archive", "--launch", "-y"]
    )
    _ = capsys.readouterr()
    assert rc_tty_crash == 3
    slug = encode_claude_project_slug(str(repo))
    assert (hermetic_env["claude_dir"] / "projects" / slug / f"{sid}.jsonl").is_file()

    # 3. Task7 I-3: TTY `--on-source keep --worktree in-place --yes` WITHOUT --force-inplace-with-keep blocks Exit 2
    rc_ip_block = main(
        ["port", "--from", "claude", "--to", "codex", "--cwd", str(repo), "--on-source", "keep", "--worktree", "in-place", "--yes"]
    )
    cap_ip = capsys.readouterr()
    assert rc_ip_block == 2 and "ERR_SHARED_WORKTREE_CONFIRM_REQUIRED" in cap_ip.err

    # 4. QA I-4 & Task7 I-3: Interactive TTY prompts disposition, Codex trust, hook trust, closed box, & Resume command on --no-launch
    prompts_seen: list[str] = []
    # Answers: disposition='keep', worktree='new', preflight='y', codex project trust='y', codex hook trust='y'
    tty_answers = iter(["keep", "new", "y", "y", "y"])

    def _rec_input(prompt: str = "") -> str:
        prompts_seen.append(prompt)
        return next(tty_answers, "y")

    monkeypatch.setattr("builtins.input", _rec_input)
    rc_nl = main(["port", "--from", "claude", "--to", "codex", "--session", sid, "--cwd", str(repo), "--no-launch"])
    cap_nl = capsys.readouterr()
    assert rc_nl == 0
    assert "Resume command:" in cap_nl.out
    assert "│\n" in cap_nl.err  # Right-hand border on preflight box lines!
    assert any("trust" in p.lower() for p in prompts_seen)
    assert any("hook" in p.lower() for p in prompts_seen)

    # 5. Ephemeral agy worktree Step 4 pre-selects 'new' on Enter when disposition is 'delete' + QA I-3 subdir exclude
    ephem_wt = hermetic_env["gemini_dir"] / "antigravity-cli" / "worktrees" / "ephem-wt"
    ephem_real = _seed_dirty_git_repo(ephem_wt, "claude")
    ephem_sub = ephem_real / "src"
    ephem_sid = _seed_vendor_session_and_home("claude", ephem_sub, hermetic_env)
    wiz_answers = iter(["delete", "", "y", "y", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(wiz_answers, "y"))
    rc_ephem = main(["port", "--from", "claude", "--to", "codex", "--session", ephem_sid, "--cwd", str(ephem_sub), "--no-launch"])
    _ = capsys.readouterr()
    assert rc_ephem == 0
    excl_bytes = _git_raw(ephem_real, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
    excl_txt = Path(excl_bytes.decode("utf-8").strip()).read_text(encoding="utf-8")
    assert "/src/.port_session/" in excl_txt
