"""TDD suite for Task 5: Unified `agentic-venv` CLI, sessionless export, and 3-Origin Circular Matrix."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from conftest import _write_executable, git_run
from agentic_venv.archive import read_avenv_archive, write_avenv_archive
from agentic_venv.cli import build_parser, main
from agentic_venv.git_ops import compute_porcelain_v2_digest
from agentic_venv.models import (
    EnvironmentBundle,
    HookItem,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    RuleItem,
    SessionIR,
    SkillItem,
    SubagentItem,
    TaskChecklistItem,
    VendorId,
    VenvMetadata,
)
from agentic_venv.utils.paths import canonical_path, encode_claude_project_slug, resolve_git_roots


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tree_digest(root: Path) -> dict[str, str]:
    """Snapshot relative path -> sha256 across a directory tree (including .git/info/exclude) to prove 0% disk change."""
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


def _vendor_turn_cmd(vendor: VendorId, prompt: str) -> str:
    q = shlex.quote(prompt)
    if vendor == "codex":
        return f"codex exec {q}"
    return f"{vendor} -p {q}"


def _init_dirty_repo(repo_dir: Path) -> Path:
    """Create a realistic dirty git repo (staged + unstaged + untracked + .env.local)."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_run(repo_dir, "init", "-b", "main")
    (repo_dir / ".gitignore").write_text(".env*\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Agentic Venv Test Repo\n", encoding="utf-8")
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("def compute() -> int:\n    return 1\n", encoding="utf-8")
    git_run(repo_dir, "add", "-A")
    git_run(repo_dir, "commit", "-m", "initial commit")

    # Staged addition + staged edit
    (repo_dir / "src" / "staged_feature.py").write_text("STAGED_OK = True\n", encoding="utf-8")
    (repo_dir / "src" / "app.py").write_text("def compute() -> int:\n    return 2\n", encoding="utf-8")
    git_run(repo_dir, "add", "src/staged_feature.py", "src/app.py")

    # Unstaged edit on top of staged index
    (repo_dir / "src" / "app.py").write_text("def compute() -> int:\n    return 3  # unstaged\n", encoding="utf-8")

    # Untracked file + .env.local secret
    (repo_dir / "notes").mkdir(parents=True, exist_ok=True)
    (repo_dir / "notes" / "untracked_plan.md").write_text("Keep circular hops lossless.\n", encoding="utf-8")
    (repo_dir / ".env.local").write_text("API_SECRET=super-secret-value-999\nPORT=8080\n", encoding="utf-8")
    return Path(canonical_path(repo_dir))


def _install_live_turn_mock_clis(mock_bin: Path) -> None:
    """Install deterministic offline Python mock CLIs for claude, codex, and agy headless runs."""
    py = sys.executable

    _write_executable(
        mock_bin / "claude",
        f"#!{py}\n"
        """import json, os, sys, uuid
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv or "-v" in argv:
    print("2.1.346 (Claude Code)")
    raise SystemExit(0)

if env_dump := os.environ.get("AVENV_TEST_CAPTURE_ARGV"):
    Path(env_dump).write_text(json.dumps({"vendor": "claude", "argv": argv, "cwd": os.getcwd()}), encoding="utf-8")

if "-p" in argv:
    prompt = argv[argv.index("-p") + 1]
    sid = None
    if "--session-id" in argv:
        sid = argv[argv.index("--session-id") + 1]
    elif "--resume" in argv:
        res = argv[argv.index("--resume") + 1]
        sid = Path(res).stem if res.endswith(".jsonl") else res
    if sid:
        cl_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
        cwd_real = os.path.realpath(os.getcwd())
        slug = "-" + cwd_real.lstrip("/").replace("/", "-").replace(".", "-")
        existing = list((cl_dir / "projects").rglob(f"{sid}.jsonl")) if (cl_dir / "projects").is_dir() else []
        if not existing and (cl_dir.parent / "claude-bootstrap" / f"{sid}.jsonl").is_file():
            ledger = cl_dir.parent / "claude-bootstrap" / f"{sid}.jsonl"
        elif existing:
            ledger = existing[0]
        else:
            pdir = cl_dir / "projects" / slug
            pdir.mkdir(parents=True, exist_ok=True)
            ledger = pdir / f"{sid}.jsonl"
        last_uuid = None
        if ledger.is_file():
            for ln in ledger.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                if rec.get("type") in ("user", "assistant") and rec.get("uuid"):
                    last_uuid = rec["uuid"]
        u_id = str(uuid.uuid4())
        a_id = str(uuid.uuid4())
        recs = [
            {
                "parentUuid": last_uuid,
                "isSidechain": False,
                "userType": "external",
                "cwd": cwd_real,
                "sessionId": sid,
                "version": "2.1.346",
                "type": "user",
                "message": {"role": "user", "content": prompt},
                "uuid": u_id,
                "timestamp": "2026-12-12T12:00:00Z",
            },
            {
                "parentUuid": u_id,
                "isSidechain": False,
                "userType": "external",
                "cwd": cwd_real,
                "sessionId": sid,
                "version": "2.1.346",
                "type": "assistant",
                "message": {
                    "id": f"msg_{a_id[:8]}",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": f"Ack {prompt}"}],
                    "stop_reason": "end_turn",
                },
                "uuid": a_id,
                "timestamp": "2026-12-12T12:00:02Z",
            },
        ]
        with ledger.open("a", encoding="utf-8") as fh:
            for r in recs:
                fh.write(json.dumps(r) + "\\n")
        if os.environ.get("AVENV_COMPLETE_TASK") == "1":
            tdir = cl_dir / "tasks" / sid
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "1.json").write_text(
                json.dumps({"id": "1", "subject": "Ship circular loop", "status": "completed"}) + "\\n",
                encoding="utf-8",
            )
""",
    )

    _write_executable(
        mock_bin / "codex",
        f"#!{py}\n"
        """import json, os, sys, uuid
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv or "-V" in argv:
    print("codex-cli 0.174.0")
    raise SystemExit(0)

if env_dump := os.environ.get("AVENV_TEST_CAPTURE_ARGV"):
    Path(env_dump).write_text(json.dumps({"vendor": "codex", "argv": argv, "cwd": os.getcwd()}), encoding="utf-8")

if "exec" in argv:
    assert argv[0] == "exec", f"codex exec must be first subcommand, got: {argv}"
    assert "-a" not in argv and "--ask-for-approval" not in argv, f"codex exec rejects -a: {argv}"
    assert "--trust" in argv, f"codex exec requires --trust: {argv}"
    cx_home = Path(os.environ["CODEX_HOME"])
    cwd_real = os.path.realpath(argv[argv.index("-C") + 1] if "-C" in argv else os.getcwd())
    value_flags = {"-C", "--cd", "-s", "--sandbox", "-c", "--config", "-p", "--profile", "-m", "--model", "--add-dir", "-o", "--output-last-message"}
    zero_flags = {"--trust", "--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--skip-git-repo-check", "--json", "--ephemeral"}
    pos_args = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in value_flags:
            i += 2
        elif tok in zero_flags or tok.startswith("--config=") or tok.startswith("--sandbox="):
            i += 1
        else:
            pos_args.append(tok)
            i += 1
    if pos_args and pos_args[0] == "resume":
        sid = pos_args[1]
        prompt = pos_args[2]
        rollout = next((cx_home / "sessions").rglob(f"*{sid}*.jsonl"))
        lines = []
    else:
        sid = "01950000-2222-7000-8000-" + uuid.uuid4().hex[:12]
        prompt = pos_args[0]
        rollout = cx_home / "sessions" / "2026" / "12" / "12" / f"rollout-2026-12-12T12-00-00-{sid}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            {
                "timestamp": "2026-12-12T12:00:00.000Z",
                "type": "session_meta",
                "payload": {
                    "id": sid,
                    "session_id": sid,
                    "timestamp": "2026-12-12T12:00:00.000Z",
                    "cwd": cwd_real,
                    "originator": "codex_cli_rs",
                    "cli_version": "0.174.0",
                    "source": "cli",
                    "model_provider": "openai",
                },
            },
            {
                "timestamp": "2026-12-12T12:00:00.000Z",
                "type": "turn_context",
                "payload": {
                    "turn_id": "t0",
                    "cwd": cwd_real,
                    "approval_policy": "on-request",
                    "sandbox_policy": {"type": "workspace-write", "network_access": False},
                },
            },
        ]
    lines.extend(
        [
            {
                "timestamp": "2026-12-12T12:05:00.000Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]},
            },
            {
                "timestamp": "2026-12-12T12:05:00.000Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": prompt},
            },
        ]
    )
    if os.environ.get("AVENV_COMPLETE_TASK") == "1":
        cid = "call_" + uuid.uuid4().hex[:24]
        lines.extend(
            [
                {
                    "timestamp": "2026-12-12T12:05:01.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "update_plan",
                        "call_id": cid,
                        "arguments": json.dumps({"plan": [{"step": "Ship circular loop", "status": "completed"}]}),
                    },
                },
                {
                    "timestamp": "2026-12-12T12:05:02.000Z",
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": cid, "output": "Plan updated"},
                },
            ]
        )
    lines.extend(
        [
            {
                "timestamp": "2026-12-12T12:05:03.000Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"Ack {prompt}"}],
                },
            },
            {
                "timestamp": "2026-12-12T12:05:03.000Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": f"Ack {prompt}"},
            },
        ]
    )
    with rollout.open("a", encoding="utf-8") as fh:
        for ln in lines:
            fh.write(json.dumps(ln) + "\\n")
""",
    )

    _write_executable(
        mock_bin / "agy",
        f"#!{py}\n"
        """import json, os, sqlite3, sys, uuid
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv or "-v" in argv:
    print("agy 1.5.29")
    raise SystemExit(0)
if argv[:2] == ["plugin", "validate"]:
    print('{"valid": true, "errors": []}')
    raise SystemExit(0)

if env_dump := os.environ.get("AVENV_TEST_CAPTURE_ARGV"):
    Path(env_dump).write_text(json.dumps({"vendor": "agy", "argv": argv, "cwd": os.getcwd()}), encoding="utf-8")

if "-p" in argv:
    prompt = argv[argv.index("-p") + 1]
    conv_id = argv[argv.index("--resume") + 1] if "--resume" in argv else f"agy-conv-{uuid.uuid4().hex[:12]}"
    home = Path(os.environ["HOME"])
    gdir = home / ".gemini"
    app_data = gdir / "antigravity-cli"
    logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tf = logs_dir / "transcript_full.jsonl"
    base_idx = 0
    if tf.is_file():
        base_idx = len([ln for ln in tf.read_text(encoding="utf-8").splitlines() if ln.strip()])
    steps = [
        {
            "step_index": base_idx,
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-12T12:10:00Z",
            "content": f"<USER_REQUEST>\\n{prompt}\\n</USER_REQUEST>",
        },
        {
            "step_index": base_idx + 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-12T12:10:03Z",
            "content": f"Ack {prompt}",
        },
    ]
    with tf.open("a", encoding="utf-8") as fh:
        for st in steps:
            fh.write(json.dumps(st) + "\\n")
    if os.environ.get("AVENV_COMPLETE_TASK") == "1":
        (app_data / "brain" / conv_id / "task.md").write_text("- [x] Ship circular loop\\n", encoding="utf-8")
    db_p = gdir / "config" / "conversation_summaries.db"
    db_p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_p))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conversation_summaries "
        "(conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, status TEXT, not_fully_idle INT, "
        "last_modified_time TEXT, workspace_uris TEXT, app_data_dir TEXT, parent_conversation_id TEXT, killed INT)"
    )
    cwd_real = os.path.realpath(os.getcwd())
    conn.execute(
        "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, 'IDLE', 0, '2026-12-12T12:10:03Z', ?, ?, '', 0)",
        (conv_id, "Agy Live Run", prompt, json.dumps([f"file://{cwd_real}"]), str(app_data)),
    )
    conn.commit()
    conn.close()
""",
    )


def test_export_sessionless_harness_selective_user_scope_and_diff(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `export harness` works on an empty sessionless repo, filters `--include-user`, and diffs snapshots."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    home = hermetic_env["home"]
    claude_dir = hermetic_env["claude_dir"]

    # 1. Seed empty sessionless git repo (ZERO sessions anywhere) with repo rules + MCP
    repo = _init_dirty_repo(tmp_path / "sessionless_repo")
    (repo / "CLAUDE.md").write_text("# Project Rule\nAlways write strict type hints.\n", encoding="utf-8")
    (repo / ".claude" / "rules").mkdir(parents=True, exist_ok=True)
    (repo / ".claude" / "rules" / "api.md").write_text("---\npaths:\n  - \"src/**/*.py\"\n---\nValidate payloads.\n", encoding="utf-8")
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"repo_docs": {"type": "stdio", "command": "npx", "args": ["-y", "docs-mcp"]}}}),
        encoding="utf-8",
    )

    # 2. Seed host user ~/.claude with BOTH requested (skills, mcp) and unrequested (rules, hooks) items
    (claude_dir / "CLAUDE.md").write_text("# Unrequested Global Claude Rule\nDo not leak me.\n", encoding="utf-8")
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo global-hook", "timeout": 5}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    u_skill = claude_dir / "skills" / "user-tdd-kit"
    (u_skill / "scripts").mkdir(parents=True, exist_ok=True)
    (u_skill / "SKILL.md").write_text(
        "---\nname: user-tdd-kit\ndescription: User TDD workflow\n---\nRun red-green-refactor.\n",
        encoding="utf-8",
    )
    (u_skill / "scripts" / "verify.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "oauthAccount": {"accountUuid": "acc-1"},
                "mcpServers": {"user_fetch": {"type": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]}},
            }
        ),
        encoding="utf-8",
    )

    # 3. Run `agentic-venv export harness` with ZERO sessions in repo!
    h_avenv = tmp_path / "h.avenv"
    rc_h = main(
        [
            "export",
            "harness",
            "--from-vendor",
            "claude",
            "--from-dir",
            str(repo),
            "--scope",
            "both",
            "--include-user",
            "skills,mcp",
            "-o",
            str(h_avenv),
            "--json",
        ]
    )
    out_h = json.loads(capsys.readouterr().out)
    assert rc_h == 0
    assert out_h["mode"] == "harness"

    loaded_h = read_avenv_archive(h_avenv, tmp_path / "ext_h")
    assert loaded_h.harness_ir is not None
    assert loaded_h.content_ir is None
    rule_names = {r.logical_name for r in loaded_h.harness_ir.rules}
    assert "CLAUDE.md" in rule_names
    assert ".claude/rules/api.md" in rule_names
    assert "~/.claude/CLAUDE.md" not in rule_names  # unrequested user rule excluded!
    assert {s.name for s in loaded_h.harness_ir.skills} == {"user-tdd-kit"}
    assert "skills/user-tdd-kit/scripts/verify.sh" in loaded_h.embedded_files
    assert {m.name for m in loaded_h.harness_ir.mcp_servers} == {"repo_docs", "user_fetch"}
    assert loaded_h.harness_ir.hooks == []  # unrequested user hook excluded!

    # Also verify omitting `--scope` when `--include-user` is passed produces identical selective capture
    h2_avenv = tmp_path / "h2.avenv"
    assert (
        main(
            [
                "export",
                "harness",
                "--from-vendor",
                "claude",
                "--from-dir",
                str(repo),
                "--include-user",
                "skills,mcp",
                "-o",
                str(h2_avenv),
                "--json",
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    loaded_h2 = read_avenv_archive(h2_avenv, tmp_path / "ext_h2")
    assert loaded_h2.manifest.bundle_sha256 == loaded_h.manifest.bundle_sha256

    # 4. Create a managed venv from `h.avenv`, run a headless turn via `activate -c`, then test `export session` & `export content`
    assert main(["create", "dev-cl", "--vendor", "claude", "--workdir", str(repo), "--from-file", str(h_avenv), "--json"]) == 0
    _ = capsys.readouterr()
    assert main(["activate", "dev-cl", "--shell", "sh", "-c", 'claude -p "Implement initial check"']) == 0
    _ = capsys.readouterr()

    s_avenv = tmp_path / "s.avenv"
    assert main(["export", "session", "dev-cl", "--include", "harness,memory,worktree", "-o", str(s_avenv), "--json"]) == 0
    out_s = json.loads(capsys.readouterr().out)
    assert out_s["mode"] == "both"
    loaded_s = read_avenv_archive(s_avenv, tmp_path / "ext_s")
    assert loaded_s.git_meta is not None
    assert loaded_s.content_ir is not None and loaded_s.content_ir.turns == []  # transcript excluded by --include

    c_avenv = tmp_path / "c.avenv"
    assert main(["export", "content", "dev-cl", "-o", str(c_avenv), "--json"]) == 0
    out_c = json.loads(capsys.readouterr().out)
    assert out_c["mode"] == "content"
    loaded_c = read_avenv_archive(c_avenv, tmp_path / "ext_c")
    assert loaded_c.content_ir is not None and len(loaded_c.content_ir.turns) == 1

    # 5. Semantic `diff` in both JSON and human-readable formats
    assert main(["diff", str(h_avenv), str(s_avenv), "--json"]) == 0
    diff_json = json.loads(capsys.readouterr().out)
    assert diff_json["has_changes"] is True
    assert diff_json["changes"]["git"]["changed"] is True

    assert main(["diff", str(h_avenv), str(c_avenv)]) == 0
    diff_human = capsys.readouterr().out
    assert "[turns]" in diff_human and "+ turn[0]" in diff_human


def test_cli_full_lifecycle_commands(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise all unified `agentic-venv` lifecycle subcommands and exit codes via `cli.main([...])`."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    gemini_dir = hermetic_env["gemini_dir"]
    claude_dir = hermetic_env["claude_dir"]

    assert build_parser().prog == "agentic-venv"

    repo = _init_dirty_repo(tmp_path / "lifecycle_repo")
    (repo / "CLAUDE.md").write_text("# Lifecycle Rule\nUse strict TDD.\n", encoding="utf-8")
    (repo / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "stdio_srv": {"type": "stdio", "command": "npx", "args": ["srv"]},
                    "ws_only": {"type": "ws", "url": "ws://127.0.0.1:9100/mcp"},
                }
            }
        ),
        encoding="utf-8",
    )

    # 1. `create` (--scope empty, --scope project, -p prefix), `list`, `inspect`
    assert main(["create", "empty-agy", "--vendor", "agy", "--workdir", str(repo), "--scope", "empty", "--json"]) == 0
    _ = capsys.readouterr()
    assert main(["create", "proj-cl", "--vendor", "claude", "--from-dir", str(repo), "--scope", "project", "--json"]) == 0
    _ = capsys.readouterr()
    custom_prefix = tmp_path / "custom_prefix_env"
    assert main(["create", "pref-cx", "--vendor", "codex", "--workdir", str(repo), "-p", str(custom_prefix), "--json"]) == 0
    _ = capsys.readouterr()

    assert main(["list", "--json"]) == 0
    listed_venvs = json.loads(capsys.readouterr().out)
    assert {v["name"] for v in listed_venvs} == {"empty-agy", "proj-cl"}

    assert main(["inspect", "proj-cl", "--json"]) == 0
    insp_v = json.loads(capsys.readouterr().out)
    assert insp_v["kind"] == "venv" and insp_v["counts"]["mcp_servers"] == 2

    # 2. `activate` (--strict-isolation blocks when ~/.gemini/GEMINI.md exists; vendor CLI inside subshell forwards flags cleanly)
    (gemini_dir / "GEMINI.md").write_text("# Leaked Host Rule\n", encoding="utf-8")
    assert main(["activate", "empty-agy", "--strict-isolation", "--json"]) == 2
    strict_err = json.loads(capsys.readouterr().out)
    assert strict_err["error_code"] == "ERR_STRICT_ISOLATION_VIOLATION"
    (gemini_dir / "GEMINI.md").unlink()

    cap_file = tmp_path / "captured_argv.json"
    monkeypatch.setenv("AVENV_TEST_CAPTURE_ARGV", str(cap_file))
    assert main(["activate", "proj-cl", "--shell", "sh", "-c", 'claude -p "Run Turn 1" --verbose']) == 0
    _ = capsys.readouterr()
    cap_doc = json.loads(cap_file.read_text(encoding="utf-8"))
    assert "--verbose" in cap_doc["argv"]
    monkeypatch.delenv("AVENV_TEST_CAPTURE_ARGV", raising=False)

    # 3. `export` + `inspect <file.avenv>` + `import` (--clone-into, --on-unmapped fail vs skip)
    bundle_p = tmp_path / "proj_cl.avenv"
    assert main(["export", "proj-cl", "--mode", "both", "-o", str(bundle_p), "--json"]) == 0
    _ = capsys.readouterr()

    assert main(["inspect", str(bundle_p), "--json"]) == 0
    insp_f = json.loads(capsys.readouterr().out)
    assert insp_f["kind"] == "avenv" and insp_f["manifest"]["counts"]["turns"] == 1

    fail_clone_dir = tmp_path / "should_not_exist_clone"
    assert (
        main(
            [
                "import",
                str(bundle_p),
                "--name",
                "blocked-agy",
                "--to",
                "agy",
                "--clone-into",
                str(fail_clone_dir),
                "--on-unmapped",
                "fail",
                "--json",
            ]
        )
        == 2
    )
    _ = capsys.readouterr()
    assert not fail_clone_dir.exists()

    clone_dir = tmp_path / "cloned_codex_wt"
    assert (
        main(
            [
                "import",
                str(bundle_p),
                "--name",
                "imp-cx",
                "--to",
                "codex",
                "--clone-into",
                str(clone_dir),
                "--on-unmapped",
                "skip",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    imp_out = json.loads(capsys.readouterr().out)
    assert imp_out["vendor"] == "codex"
    assert any(i["logical_name"] == "ws_only" for i in imp_out["inactive_items"])
    assert (clone_dir / "notes" / "untracked_plan.md").is_file()

    # 4. `switch` (--no-copy-env-secrets) + `apply` + `rollback` (on managed venv)
    assert main(["activate", "imp-cx", "--shell", "sh", "-c", 'codex exec "Run Turn 2 on Codex"']) == 0
    _ = capsys.readouterr()
    delta_avenv = tmp_path / "cx_delta.avenv"
    assert main(["export", "content", "imp-cx", "-o", str(delta_avenv), "--json"]) == 0
    _ = capsys.readouterr()

    assert main(["apply", str(delta_avenv), "--into", "proj-cl", "--json"]) == 0
    app_out = json.loads(capsys.readouterr().out)
    assert app_out["synced_turn_count"] == 2

    assert main(["rollback", "proj-cl", "--yes", "--json"]) == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_out["rolled_back"] is True and rb_out["synced_turn_count"] == 1

    assert main(["switch", "proj-cl", "--to", "agy", "--name", "sw-agy", "--no-copy-env-secrets", "--yes", "--json"]) == 0
    sw_out = json.loads(capsys.readouterr().out)
    assert "<SET_ME>" in (Path(sw_out["workdir_realpath"]) / ".env.local").read_text(encoding="utf-8")

    # 5. `promote` (--dry-run, --target-dir, --scope user) + `unpromote`
    promo_repo = tmp_path / "promo_target"
    promo_repo.mkdir(parents=True, exist_ok=True)
    assert main(["promote", "proj-cl", "--to", "codex", "--target-dir", str(promo_repo), "--dry-run", "--json"]) == 0
    _ = capsys.readouterr()
    assert not (promo_repo / "AGENTS.md").exists()

    assert main(["promote", "proj-cl", "--to", "codex", "--target-dir", str(promo_repo), "--yes", "--json"]) == 0
    pr_proj = json.loads(capsys.readouterr().out)
    assert (promo_repo / "AGENTS.md").is_file()
    assert main(["unpromote", pr_proj["promotion_id"], "--yes", "--json"]) == 0
    _ = capsys.readouterr()
    assert not (promo_repo / "AGENTS.md").exists()

    assert main(["promote", "proj-cl", "--to", "claude", "--scope", "user", "--parts", "rules", "--yes", "--json"]) == 0
    pr_usr = json.loads(capsys.readouterr().out)
    assert (claude_dir / "CLAUDE.md").is_file()
    assert main(["unpromote", pr_usr["promotion_id"], "--yes", "--json"]) == 0
    _ = capsys.readouterr()
    assert not (claude_dir / "CLAUDE.md").exists()

    # 6. `adopt` (prints explicit degradation notice banner to stderr)
    native_sid = "11111111-2222-4333-8444-999999999999"
    slug = encode_claude_project_slug(str(repo))
    pdir = claude_dir / "projects" / slug
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{native_sid}.jsonl").write_text(
        json.dumps(
            {
                "parentUuid": None,
                "isSidechain": False,
                "userType": "external",
                "cwd": str(repo),
                "sessionId": native_sid,
                "version": "2.1.346",
                "type": "user",
                "message": {"role": "user", "content": "Native unwrapped prompt"},
                "uuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                "timestamp": "2026-12-12T08:00:00Z",
            }
        )
        + "\n"
        + json.dumps(
            {
                "parentUuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                "isSidechain": False,
                "userType": "external",
                "cwd": str(repo),
                "sessionId": native_sid,
                "version": "2.1.346",
                "type": "assistant",
                "message": {
                    "id": "msg_nat1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "Native reply"}],
                    "stop_reason": "end_turn",
                },
                "uuid": "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
                "timestamp": "2026-12-12T08:00:02Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert main(["adopt", native_sid, "--from", "claude", "--name", "adopted-cl", "--workdir", str(repo), "--json"]) == 0
    cap_adopt = capsys.readouterr()
    assert "WARN_UNWRAPPED_NATIVE_ADOPT" in cap_adopt.err
    adopt_out = json.loads(cap_adopt.out)
    assert adopt_out["synced_turn_count"] == 1

    # 7. `destroy` + `doctor`
    assert main(["destroy", "sw-agy", "--yes", "--json"]) == 0
    _ = capsys.readouterr()
    assert main(["destroy", "-p", str(custom_prefix), "--yes", "--json"]) == 0
    _ = capsys.readouterr()
    assert not custom_prefix.exists()

    assert main(["doctor", "--workdir", str(repo), "--json"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["ok"] is True
    assert "host_globals" in doc_out and "agentic_venv_home" in doc_out


CIRCULAR_LOOPS: list[tuple[VendorId, VendorId, VendorId, VendorId]] = [
    ("claude", "agy", "codex", "claude"),
    ("agy", "codex", "claude", "agy"),
    ("codex", "claude", "agy", "codex"),
]


@pytest.mark.parametrize("loop", CIRCULAR_LOOPS, ids=["claude-circle", "agy-circle", "codex-circle"])
def test_hermetic_three_origin_circular_round_trip_matrix(
    loop: tuple[VendorId, VendorId, VendorId, VendorId],
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify lossless 4-node circular round-trips across all 3 origins (`v1 -> v2 -> v3 -> v1`)."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    v1, v2, v3, v4 = loop
    assert v1 == v4

    # 1. Seed dirty git repo (staged + unstaged + untracked + .env.local)
    origin_repo = _init_dirty_repo(tmp_path / f"origin_repo_{v1}")
    src_roots = resolve_git_roots(str(origin_repo))

    # Build multi-part origin harness + tasks + memories (including unmappable ws:// MCP!)
    skill_src = tmp_path / "seed_skill_src" / "multi-file-skill"
    (skill_src / "scripts").mkdir(parents=True, exist_ok=True)
    skill_body = "Run scripts/helper.sh before committing.\n"
    skill_raw = f"---\nname: multi-file-skill\ndescription: Multi-file skill\n---\n{skill_body}"
    (skill_src / "SKILL.md").write_text(skill_raw, encoding="utf-8")
    helper_bytes = b"#!/bin/sh\necho helper-ok\n"
    (skill_src / "scripts" / "helper.sh").write_bytes(helper_bytes)

    rule_body = "# Circular Rule\nNever drop capabilities across vendor hops.\n"
    sub_body = "Review diffs for regressions.\n"
    hook_cmd = "python3 -c \"print('hook-ok')\""
    proj_mem = "# Project Memory\nArchitecture uses canonical lossless IR.\n"
    sess_mem = "# Session Memory\nInvestigating quota handoff loop.\n"

    seed_bundle = EnvironmentBundle(
        source_vendor=v1,
        source_session_id="00000000-0000-4000-8000-000000000001",
        src_roots=src_roots,
        tasks=[TaskChecklistItem(item_id="1", subject="Ship circular loop", status="in_progress")],
        rules=[
            RuleItem(
                logical_name="CIRCULAR.md",
                source_abs_path=str(origin_repo / "CIRCULAR.md"),
                body_markdown=rule_body,
                sha256=_sha256(rule_body),
                source_scope="workspace_root",
                trigger="always_on",
            ),
            RuleItem(
                logical_name="src-glob.md",
                source_abs_path=str(origin_repo / "src-glob.md"),
                body_markdown="Check Python types.\n",
                sha256=_sha256("Check Python types.\n"),
                source_scope="modular",
                trigger="glob",
                globs=["src/**/*.py"],
            ),
        ],
        memories=[
            MemoryItem(
                logical_name="MEMORY.md",
                content=proj_mem,
                sha256=_sha256(proj_mem),
                kind="auto_index",
                scope="repo_shared",
            ),
            MemoryItem(
                logical_name="session_notes.md",
                content=sess_mem,
                sha256=_sha256(sess_mem),
                kind="scratch",
                scope="session",
            ),
        ],
        skills=[
            SkillItem(
                name="multi-file-skill",
                scope="workspace",
                source_dir=str(skill_src),
                description="Multi-file skill",
                body_markdown=skill_body,
                sha256=_sha256(skill_raw),
            )
        ],
        subagents=[
            SubagentItem(
                name="arch-reviewer",
                scope="workspace",
                description="Architecture reviewer",
                body_markdown=sub_body,
                sha256=_sha256(sub_body),
                tools=["Read", "Grep"],
            )
        ],
        hooks=[
            HookItem(
                event="PreToolUse",
                handler_type="command",
                matcher="Bash",
                command=hook_cmd,
                timeout_sec=15,
                sha256=_sha256(hook_cmd),
            )
        ],
        mcp_servers=[
            MCPServerItem(
                name="docs_stdio",
                scope="workspace",
                transport="stdio",
                command="npx",
                args=["-y", "@acme/docs-mcp"],
                env={"DOCS_ENDPOINT": "${DOCS_ENDPOINT}"},
                sha256=_sha256("docs_stdio"),
            ),
            MCPServerItem(
                name="realtime_ws",
                scope="workspace",
                transport="ws",
                url="ws://127.0.0.1:9400/mcp",
                sha256=_sha256("realtime_ws"),
            ),
        ],
        permissions=PermissionProfile(
            tier=2,
            rules=[PermissionRule(kind="command", decision="allow", target_expr="pytest *")],
        ),
    )
    seed_avenv = tmp_path / f"seed_{v1}.avenv"
    write_avenv_archive(
        out_path=seed_avenv,
        mode="both",
        parts={"rules", "skills", "agents", "plugins", "hooks", "mcp", "permissions", "project_memory", "session_memory", "tasks"},
        source_vendor=v1,
        harness_ir=seed_bundle,
        embedded_files={
            "skills/multi-file-skill/SKILL.md": skill_raw.encode("utf-8"),
            "skills/multi-file-skill/scripts/helper.sh": helper_bytes,
        },
        content_ir=SessionIR(
            source_vendor=v1,
            source_cli_version="1.0.0",
            session_id="00000000-0000-4000-8000-000000000001",
            source_cwd_realpath=str(origin_repo),
            tasks=seed_bundle.tasks,
        ),
        redact=False,
    )

    # --- HOP 1 (Origin v1): create venv in dirty repo & run Turn-1 ("ORIGIN-CODE-1") ---
    hop1 = f"hop1-{v1}"
    assert main(["create", hop1, "--vendor", v1, "--workdir", str(origin_repo), "--from-file", str(seed_avenv), "--json"]) == 0
    hop1_meta = json.loads(capsys.readouterr().out)
    hop1_venv_dir = Path(hop1_meta["venv_dir"])
    if v1 in ("agy", "codex"):
        assert any(i["logical_name"] == "realtime_ws" for i in hop1_meta["inactive_items"])
    else:
        assert hop1_meta["inactive_items"] == []

    assert main(["activate", hop1, "--shell", "sh", "-c", _vendor_turn_cmd(v1, "ORIGIN-CODE-1")]) == 0
    _ = capsys.readouterr()
    hop1_h = EnvironmentBundle.model_validate_json((hop1_venv_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))

    # --- HOP 2 (v2): switch to v2, simulate Turn-2 ("HOP2-CODE-2") + new dirty file edit ---
    hop2 = f"hop2-{v2}"
    assert main(["switch", hop1, "--to", v2, "--name", hop2, "--yes", "--json"]) == 0
    hop2_meta = json.loads(capsys.readouterr().out)
    if v2 in ("agy", "codex"):
        assert any(i["logical_name"] == "realtime_ws" for i in hop2_meta["inactive_items"])
    else:
        assert hop2_meta["inactive_items"] == []

    hop2_wd = Path(hop2_meta["workdir_realpath"])
    (hop2_wd / "src" / "hop2_dirty.py").write_text("HOP2_ADDED = True\n", encoding="utf-8")
    (hop2_wd / "src" / "app.py").write_text("def compute() -> int:\n    return 4  # hop2 edit\n", encoding="utf-8")
    assert main(["activate", hop2, "--shell", "sh", "-c", _vendor_turn_cmd(v2, "HOP2-CODE-2")]) == 0
    _ = capsys.readouterr()

    # --- HOP 3 (v3): export .avenv + import --clone-into, simulate Turn-3 ("HOP3-CODE-3") + task status update ---
    hop2_avenv = tmp_path / f"hop2_to_{v3}.avenv"
    assert main(["export", "session", hop2, "-o", str(hop2_avenv), "--json"]) == 0
    _ = capsys.readouterr()

    hop3 = f"hop3-{v3}"
    hop3_wd = tmp_path / f"hop3_clone_{v3}"
    assert (
        main(
            [
                "import",
                str(hop2_avenv),
                "--name",
                hop3,
                "--to",
                v3,
                "--clone-into",
                str(hop3_wd),
                "--on-unmapped",
                "skip",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    hop3_meta = json.loads(capsys.readouterr().out)
    if v3 in ("agy", "codex"):
        assert any(i["logical_name"] == "realtime_ws" for i in hop3_meta["inactive_items"])
    else:
        assert hop3_meta["inactive_items"] == []

    monkeypatch.setenv("AVENV_COMPLETE_TASK", "1")
    assert main(["activate", hop3, "--shell", "sh", "-c", _vendor_turn_cmd(v3, "HOP3-CODE-3")]) == 0
    _ = capsys.readouterr()
    monkeypatch.delenv("AVENV_COMPLETE_TASK", raising=False)

    hop3_venv_dir = Path(hop3_meta["venv_dir"])
    hop3_vmeta = VenvMetadata.model_validate_json((hop3_venv_dir / "venv.json").read_text(encoding="utf-8"))
    expected_porcelain = compute_porcelain_v2_digest(
        hop3_vmeta.workdir_realpath, exclude_rel_paths=set(hop3_vmeta.overlay_created_relpaths)
    )

    # --- HOP 4 (Return to Origin v4 == v1): export + import --clone-into & verify lossless equivalence! ---
    hop3_avenv = tmp_path / f"hop3_to_{v4}.avenv"
    assert main(["export", "session", hop3, "-o", str(hop3_avenv), "--json"]) == 0
    _ = capsys.readouterr()

    hop4 = f"hop4-{v4}"
    hop4_wd = tmp_path / f"hop4_clone_{v4}"
    assert (
        main(
            [
                "import",
                str(hop3_avenv),
                "--name",
                hop4,
                "--to",
                v4,
                "--clone-into",
                str(hop4_wd),
                "--on-unmapped",
                "skip",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    hop4_meta = json.loads(capsys.readouterr().out)
    hop4_venv_dir = Path(hop4_meta["venv_dir"])
    hop4_vmeta = VenvMetadata.model_validate_json((hop4_venv_dir / "venv.json").read_text(encoding="utf-8"))
    hop4_h = EnvironmentBundle.model_validate_json((hop4_venv_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
    hop4_c = SessionIR.model_validate_json((hop4_venv_dir / "ir" / "content_ir.json").read_text(encoding="utf-8"))

    # A. Harness IR canonical parity & zero av-*/ps-* double-wrapping
    assert hop4_h.rules == hop1_h.rules
    assert [(s.name, s.scope, s.description, s.body_markdown, s.sha256) for s in hop4_h.skills] == [
        (s.name, s.scope, s.description, s.body_markdown, s.sha256) for s in hop1_h.skills
    ]
    assert hop4_h.subagents == hop1_h.subagents
    assert hop4_h.hooks == hop1_h.hooks
    assert hop4_h.mcp_servers == hop1_h.mcp_servers
    assert hop4_h.permissions == hop1_h.permissions
    assert {m.name for m in hop4_h.mcp_servers} == {"docs_stdio", "realtime_ws"}
    assert not any(
        n.startswith(("av-", "ps-", "pv-", "pu-"))
        for n in [*[r.logical_name for r in hop4_h.rules], *[s.name for s in hop4_h.skills], *[m.name for m in hop4_h.mcp_servers]]
    )
    assert (hop4_venv_dir / "ir" / "embedded_files" / "skills" / "multi-file-skill" / "scripts" / "helper.sh").read_bytes() == helper_bytes
    if v4 == "claude":
        assert hop4_vmeta.inactive_items == []

    # B. Content IR cumulative 3-turn chronological order, zero duplicates, preserved memories, & updated tasks
    assert [t.user_text for t in hop4_c.turns] == ["ORIGIN-CODE-1", "HOP2-CODE-2", "HOP3-CODE-3"]
    mem_by_name = {m.logical_name: m.content for m in hop4_h.memories}
    assert "MEMORY.md" in mem_by_name and "session_notes.md" in mem_by_name
    assert any(t.subject == "Ship circular loop" and t.status == "completed" for t in hop4_c.tasks)

    # C. Dirty Git worktree porcelain=v2 digest parity
    final_porcelain = compute_porcelain_v2_digest(
        hop4_vmeta.workdir_realpath, exclude_rel_paths=set(hop4_vmeta.overlay_created_relpaths)
    )
    assert final_porcelain == expected_porcelain

    # D. Also verify `apply` into original Hop 1 venv preserves local .env.local secret + advances to 3 turns!
    assert main(["apply", str(hop3_avenv), "--into", hop1, "--json"]) == 0
    applied_hop1 = json.loads(capsys.readouterr().out)
    assert applied_hop1["synced_turn_count"] == 3
    assert "super-secret-value-999" in (origin_repo / ".env.local").read_text(encoding="utf-8")


def test_cli_human_readable_outputs_and_venv_to_venv_diff(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify non-JSON human-readable formatting, venv-to-venv diff, and positional dir export."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    repo = _init_dirty_repo(tmp_path / "human_repo")
    (repo / "CLAUDE.md").write_text("# Human Rule\nBe concise.\n", encoding="utf-8")

    # Empty list message before creating any venvs
    assert main(["list"]) == 0
    assert "No virtual environments found." in capsys.readouterr().out

    # Create two venvs without --json
    assert main(["create", "v-alpha", "--vendor", "claude", "--from-dir", str(repo)]) == 0
    assert "Created agentic-venv 'v-alpha'" in capsys.readouterr().out

    assert main(["create", "v-beta", "--vendor", "codex", "--workdir", str(repo), "--scope", "empty"]) == 0
    assert "Created agentic-venv 'v-beta'" in capsys.readouterr().out

    # Human list, inspect venv, and venv-to-venv diff
    assert main(["list"]) == 0
    list_txt = capsys.readouterr().out
    assert "v-alpha\tclaude" in list_txt and "v-beta\tcodex" in list_txt

    assert main(["inspect", "v-alpha"]) == 0
    assert "Venv v-alpha (claude)" in capsys.readouterr().out

    assert main(["diff", "v-beta", "v-alpha"]) == 0
    diff_txt = capsys.readouterr().out
    assert "[rules]" in diff_txt

    # Positional directory export (`export harness <dir> -o ...`) + inspect archive
    h_out = tmp_path / "dir_pos.avenv"
    assert main(["export", "harness", str(repo), "-o", str(h_out)]) == 0
    assert "Exported harness snapshot" in capsys.readouterr().out

    assert main(["inspect", str(h_out)]) == 0
    assert "Archive" in capsys.readouterr().out

    # Human doctor & python -m agentic_venv --version check
    assert main(["doctor", "--workdir", str(repo)]) == 0
    assert "agentic-venv doctor: OK" in capsys.readouterr().out


def test_final_review_cli_run_double_dash_option_value_and_export_project_perm_isolation(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    claude_dir = hermetic_env["claude_dir"]
    gemini_dir = hermetic_env["gemini_dir"]
    repo = _init_dirty_repo(tmp_path / "fr_cli_repo")

    # 1. Ephemeral `["run", "--vendor", "claude", "-p", str(repo), "--headless", "--"]` treats `"--"` as `--headless` value!
    cap_f = tmp_path / "cap_dash.json"
    monkeypatch.setenv("AVENV_TEST_CAPTURE_ARGV", str(cap_f))
    assert main(["run", "--vendor", "claude", "-p", str(repo), "--headless", "--"]) == 0
    _ = capsys.readouterr()
    cap_1 = json.loads(cap_f.read_text(encoding="utf-8"))
    p_idx = cap_1["argv"].index("-p")
    assert cap_1["argv"][p_idx + 1] == "--"

    # And `["run", "--from", str(repo), "--vendor", "claude", "--headless", "--", "--", "--verbose"]` passes both "--" and "--verbose"
    assert main(["run", "--from", str(repo), "--vendor", "claude", "--headless", "--", "--", "--verbose"]) == 0
    _ = capsys.readouterr()
    cap_2 = json.loads(cap_f.read_text(encoding="utf-8"))
    p2_idx = cap_2["argv"].index("-p")
    assert cap_2["argv"][p2_idx + 1] == "--"
    assert "--verbose" in cap_2["argv"]
    monkeypatch.delenv("AVENV_TEST_CAPTURE_ARGV", raising=False)

    # 2. Direct `export harness --scope project` for agy and claude must not leak host user permissions
    ag_app = gemini_dir / "antigravity-cli"
    ag_app.mkdir(parents=True, exist_ok=True)
    (ag_app / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["run_command(rm *)"]}}), encoding="utf-8"
    )
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}), encoding="utf-8"
    )

    ag_exp = tmp_path / "ag_proj.avenv"
    cl_exp = tmp_path / "cl_proj.avenv"
    assert main(["export", "harness", "--from-vendor", "agy", "--from-dir", str(repo), "--scope", "project", "-o", str(ag_exp), "--json"]) == 0
    _ = capsys.readouterr()
    assert main(["export", "harness", "--from-vendor", "claude", "--from-dir", str(repo), "--scope", "project", "-o", str(cl_exp), "--json"]) == 0
    _ = capsys.readouterr()

    loaded_ag = read_avenv_archive(ag_exp, tmp_path / "ext_ag_proj")
    loaded_cl = read_avenv_archive(cl_exp, tmp_path / "ext_cl_proj")
    assert loaded_ag.harness_ir is not None and loaded_ag.harness_ir.permissions == PermissionProfile()
    assert loaded_cl.harness_ir is not None and loaded_cl.harness_ir.permissions == PermissionProfile()


def test_cli_unified_create_from_sources_and_vendor_inference(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `create <name> --from <snap.avenv | venv | dir>` dispatch, optional `--vendor`, and fail-closed guards."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    repo = _init_dirty_repo(tmp_path / "unified_create_repo")
    (repo / "CLAUDE.md").write_text("# Unified Create Rule\nKeep host clean.\n", encoding="utf-8")

    # 1. Missing --vendor on empty or directory-seeded create fails closed with Exit 2
    assert main(["create", "no-vendor-empty", "--workdir", str(repo), "--json"]) == 2
    err_empty = json.loads(capsys.readouterr().out)
    assert err_empty["exit_code"] == 2

    assert main(["create", "no-vendor-dir", "--from", str(repo), "--json"]) == 2
    err_dir = json.loads(capsys.readouterr().out)
    assert err_dir["exit_code"] == 2

    # Empty --from, nonexistent --from, and conflicting --from + --from-dir / --from-file fail closed with Exit 2
    assert main(["create", "bad-empty-from", "--from", "   ", "--vendor", "claude"]) == 2
    _ = capsys.readouterr()
    assert main(["create", "bad-missing-from", "--from", "does-not-exist-xyz", "--vendor", "claude"]) == 2
    assert "ERR_SOURCE_NOT_FOUND" in capsys.readouterr().err
    assert main(["create", "bad-conflict-dir", "--from", str(repo), "--from-dir", str(repo), "--vendor", "claude"]) == 2
    _ = capsys.readouterr()

    # 2. `create <name> --from <dir> --vendor claude` seeds project rules (defaults scope to project)
    assert main(["create", "from-dir-cl", "--from", str(repo), "--vendor", "claude", "--json"]) == 0
    dir_meta = json.loads(capsys.readouterr().out)
    assert dir_meta["vendor"] == "claude"
    dir_h = EnvironmentBundle.model_validate_json((Path(dir_meta["venv_dir"]) / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
    assert any(r.logical_name == "CLAUDE.md" for r in dir_h.rules)

    # Record a turn in `from-dir-cl` and export `.avenv`
    assert main(["activate", "from-dir-cl", "--shell", "sh", "-c", 'claude -p "Seed turn for archive"']) == 0
    _ = capsys.readouterr()
    snap_avenv = tmp_path / "seed_snap.avenv"
    assert main(["export", "session", "from-dir-cl", "-o", str(snap_avenv), "--json"]) == 0
    _ = capsys.readouterr()

    # Conflicting --from + --from-file fails closed with Exit 2
    assert main(["create", "bad-conflict-file", "--from", str(snap_avenv), "--from-file", str(snap_avenv)]) == 2
    _ = capsys.readouterr()

    # 3. `create <name> --from <snap.avenv>` WITHOUT `--vendor` defaults vendor to `manifest.source_vendor` ("claude")!
    clone_default = tmp_path / "clone_default_vendor"
    assert main(["create", "from-snap-default", "--from", str(snap_avenv), "--clone-into", str(clone_default), "--yes", "--json"]) == 0
    snap_def_meta = json.loads(capsys.readouterr().out)
    assert snap_def_meta["vendor"] == "claude"
    assert snap_def_meta["synced_turn_count"] == 1

    # 4. `create <name> --from <snap.avenv> --vendor codex` translates into explicit vendor
    clone_cx = tmp_path / "clone_explicit_codex"
    assert (
        main(
            [
                "create",
                "from-snap-cx",
                "--from",
                str(snap_avenv),
                "--vendor",
                "codex",
                "--clone-into",
                str(clone_cx),
                "--on-unmapped",
                "skip",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    snap_cx_meta = json.loads(capsys.readouterr().out)
    assert snap_cx_meta["vendor"] == "codex"
    assert snap_cx_meta["synced_turn_count"] == 1

    # 5. `create <name> --from <other-venv> --vendor agy --yes` delegates to `switch_venv` (and omitting --vendor keeps source vendor)
    assert main(["create", "from-venv-agy", "--from", "from-dir-cl", "--vendor", "agy", "--new-worktree", "--yes", "--json"]) == 0
    sw_agy_meta = json.loads(capsys.readouterr().out)
    assert sw_agy_meta["vendor"] == "agy"
    assert sw_agy_meta["synced_turn_count"] == 1
    assert [h["vendor"] for h in sw_agy_meta["lineage"]] == ["claude", "agy"]

    assert main(["create", "from-venv-same", "--from", "from-dir-cl", "--new-worktree", "--yes", "--json"]) == 0
    sw_same_meta = json.loads(capsys.readouterr().out)
    assert sw_same_meta["vendor"] == "claude"
    assert sw_same_meta["synced_turn_count"] == 1

    # 6. In-place `create <name> --from <other-venv> --vendor <v> --yes` WITHOUT `--new-worktree` must NOT reset `<workdir>`!
    (repo / "notes" / "live_uncommitted_after_turn.txt").write_text("do-not-wipe-me\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("def compute() -> int:\n    return 999  # live edit\n", encoding="utf-8")
    pre_inplace_digest = _tree_digest(repo)
    assert main(["create", "from-venv-inplace-cx", "--from", "from-dir-cl", "--vendor", "codex", "--yes", "--json"]) == 0
    sw_inplace_meta = json.loads(capsys.readouterr().out)
    assert sw_inplace_meta["vendor"] == "codex"
    assert sw_inplace_meta["synced_turn_count"] == 1
    assert canonical_path(sw_inplace_meta["workdir_realpath"]) == canonical_path(repo)
    assert _tree_digest(repo) == pre_inplace_digest
    assert "super-secret-value-999" in (repo / ".env.local").read_text(encoding="utf-8")


def test_cli_activate_shim_exec_and_ephemeral_run_zero_disk_changes(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI `activate`, hidden `_shim-exec` flag passthrough, ephemeral `run`, and 0% workdir disk change."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])
    repo = _init_dirty_repo(tmp_path / "zero_disk_cli_repo")
    (repo / "CLAUDE.md").write_text("# Zero Disk Rule\nNever touch workdir.\n", encoding="utf-8")
    baseline_digest = _tree_digest(repo)

    # 1. Persisted `create` + `activate <name> -c "<vendor> ..."` via `main()`
    assert main(["create", "act-cl", "--from", str(repo), "--vendor", "claude", "--json"]) == 0
    act_meta = json.loads(capsys.readouterr().out)
    act_venv_dir = Path(act_meta["venv_dir"])
    assert _tree_digest(repo) == baseline_digest

    env_probe = tmp_path / "act_env_probe.txt"
    act_cmd = (
        f'printf "%s\\n%s\\n%s\\n" "$AGENTIC_VENV" "$AGENTIC_VENV_DIR" "$(command -v claude)" > "{env_probe}" && '
        'claude -p "Turn inside activated shell"'
    )
    assert main(["activate", "act-cl", "--shell", "sh", "-c", act_cmd]) == 0
    _ = capsys.readouterr()

    probe_lines = env_probe.read_text(encoding="utf-8").splitlines()
    assert probe_lines[0] == "act-cl"
    assert canonical_path(probe_lines[1]) == canonical_path(act_venv_dir)
    assert canonical_path(probe_lines[2]) == canonical_path(act_venv_dir / "bin" / "claude")
    assert "-m agentic_venv _shim-exec" in (act_venv_dir / "bin" / "claude").read_text(encoding="utf-8")
    assert _tree_digest(repo) == baseline_digest  # 0% disk change in workdir!

    assert main(["inspect", "act-cl", "--json"]) == 0
    insp_after_act = json.loads(capsys.readouterr().out)
    assert insp_after_act["synced_turn_count"] == 1

    # Nested `activate` blocked with Exit 2 unless `--allow-nested` is supplied
    monkeypatch.setenv("AGENTIC_VENV", "outer-venv")
    assert main(["activate", "act-cl", "--shell", "sh", "-c", "true"]) == 2
    assert "outer-venv" in capsys.readouterr().err
    assert main(["activate", "act-cl", "--shell", "sh", "-c", "true", "--allow-nested"]) == 0
    _ = capsys.readouterr()
    monkeypatch.delenv("AGENTIC_VENV", raising=False)

    # 2. Hidden `_shim-exec` intercepted BEFORE argparse so `-p`, `--help`, `--version`, `--model`, `--` never get eaten!
    cap_shim = tmp_path / "cap_shim_exec.json"
    monkeypatch.setenv("AVENV_TEST_CAPTURE_ARGV", str(cap_shim))
    # Note: mock `claude` exits 0 on `--version` unless we pass flags mock claude records; test `--help`, `-p`, `--model`, `--`!
    rc_shim = main(
        [
            "_shim-exec",
            str(act_venv_dir),
            "claude",
            "-p",
            "Shim direct turn",
            "--help",
            "--model",
            "claude-sonnet-4-6",
            "--",
            "--vendor-tail",
        ]
    )
    assert rc_shim == 0
    _ = capsys.readouterr()
    shim_captured = json.loads(cap_shim.read_text(encoding="utf-8"))
    assert "--help" in shim_captured["argv"]
    assert "--model" in shim_captured["argv"]
    assert "--vendor-tail" in shim_captured["argv"]
    monkeypatch.delenv("AVENV_TEST_CAPTURE_ARGV", raising=False)
    assert _tree_digest(repo) == baseline_digest

    # 3. `run <persisted-name>` fails closed with Exit 2 and guidance to use `activate <persisted-name>`
    assert main(["run", "act-cl"]) == 2
    persisted_err = capsys.readouterr().err
    assert "activate act-cl" in persisted_err

    # 4. Ephemeral `run <snap.avenv> --vendor <v> --headless "..."` and `run --vendor <v> --from-dir <dir> --headless "..."`
    snap_p = tmp_path / "act_cl.avenv"
    assert main(["export", "session", "act-cl", "-o", str(snap_p), "--json"]) == 0
    _ = capsys.readouterr()

    clean_target = tmp_path / "clean_ephemeral_target"
    clean_target.mkdir(parents=True, exist_ok=True)
    git_run(clean_target, "init", "-b", "main")
    (clean_target / "hello.py").write_text("x = 1\n", encoding="utf-8")
    git_run(clean_target, "add", "hello.py")
    git_run(clean_target, "commit", "-m", "init clean target")
    clean_target_digest = _tree_digest(clean_target)

    assert main(["run", str(snap_p), "--vendor", "codex", "-p", str(clean_target), "--headless", "Ephemeral archive check"]) == 0
    _ = capsys.readouterr()
    assert _tree_digest(clean_target) == clean_target_digest  # 0% disk change even when snap_p contains dirty worktree patches!

    assert main(["run", "--vendor", "agy", "--from-dir", str(repo), "--headless", "Ephemeral from-dir check"]) == 0
    _ = capsys.readouterr()
    assert _tree_digest(repo) == baseline_digest  # 0% disk change on repo!

    # `list` contains ONLY persisted `act-cl` — zero ephemeral entries!
    assert main(["list", "--json"]) == 0
    listed_after_ephemeral = json.loads(capsys.readouterr().out)
    assert [v["name"] for v in listed_after_ephemeral] == ["act-cl"]

    # Conflicting positional source + `--from` on `run` fails closed with Exit 2 (`ERR_CONFLICTING_SOURCE`)
    assert main(["run", str(snap_p), "--from", str(repo), "--vendor", "claude"]) == 2
    assert "ERR_CONFLICTING_SOURCE" in capsys.readouterr().err


def test_claude_long_workspace_slug_gt_200_chars_syncs_turns_losslessly(
    tmp_path: Path,
    hermetic_env: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify >200-char workspace slugs (`claude-bootstrap`) sync turns losslessly in both bootstrap and `projects/` modes."""
    _install_live_turn_mock_clis(hermetic_env["mock_bin"])

    # Guarantee >200-char encoded slug regardless of host TMPDIR length (each component <= 95 chars < NAME_MAX)
    long_repo = _init_dirty_repo(tmp_path / ("seg_a_" + "x" * 85) / ("seg_b_" + "y" * 85) / "long_slug_repo")
    assert len(encode_claude_project_slug(str(long_repo))) > 200

    # Seed a 1-turn snapshot from a short path, then import into `long_repo` (>200 slug triggers `claude-bootstrap`)
    short_repo = _init_dirty_repo(tmp_path / "short_seed")
    assert main(["create", "seed-short", "--vendor", "claude", "--workdir", str(short_repo), "--scope", "empty", "--json"]) == 0
    _ = capsys.readouterr()
    assert main(["activate", "seed-short", "--shell", "sh", "-c", 'claude -p "Seed Turn 1"']) == 0
    _ = capsys.readouterr()
    seed_snap = tmp_path / "seed_1turn.avenv"
    assert main(["export", "session", "seed-short", "-o", str(seed_snap), "--json"]) == 0
    _ = capsys.readouterr()

    # Case A: Mock `claude` appends directly to `claude-bootstrap/<sid>.jsonl` (no `projects/` dir created)
    assert main(["create", "long-boot", "--from", str(seed_snap), "--vendor", "claude", "--workdir", str(long_repo), "--yes", "--json"]) == 0
    boot_meta = json.loads(capsys.readouterr().out)
    boot_venv_dir = Path(boot_meta["venv_dir"])
    assert (boot_venv_dir / "vendor_home" / "claude-bootstrap").is_dir()

    assert main(["activate", "long-boot", "--shell", "sh", "-c", 'claude -p "Bootstrap Turn 2"']) == 0
    _ = capsys.readouterr()
    boot_c = SessionIR.model_validate_json((boot_venv_dir / "ir" / "content_ir.json").read_text(encoding="utf-8"))
    assert [t.user_text for t in boot_c.turns] == ["Seed Turn 1", "Bootstrap Turn 2"]

    # Case B: Real-CLI behavior — `--resume <bootstrap_path>` materializes `projects/<trunc-slug>/<new_sid>.jsonl`
    _write_executable(
        hermetic_env["mock_bin"] / "claude",
        f"#!{sys.executable}\n"
        """import json, os, sys, uuid
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv or "-v" in argv:
    print("2.1.346 (Claude Code)")
    raise SystemExit(0)

if "-p" in argv:
    prompt = argv[argv.index("-p") + 1]
    cl_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
    cwd_real = os.path.realpath(os.getcwd())
    trunc_slug = ("-" + cwd_real.lstrip("/").replace("/", "-").replace(".", "-"))[:180] + "-hash99"
    pdir = cl_dir / "projects" / trunc_slug
    pdir.mkdir(parents=True, exist_ok=True)
    res_arg = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    prior_lines = []
    if res_arg and res_arg.endswith(".jsonl") and Path(res_arg).is_file():
        sid = "99999999-8888-4777-8666-555555555555"
        prior_lines = [json.loads(ln) for ln in Path(res_arg).read_text(encoding="utf-8").splitlines() if ln.strip()]
        for pl in prior_lines:
            pl["sessionId"] = sid
    else:
        sid = res_arg or "99999999-8888-4777-8666-555555555555"
    ledger = pdir / f"{sid}.jsonl"
    if prior_lines and not ledger.exists():
        ledger.write_text("\\n".join(json.dumps(r) for r in prior_lines) + "\\n", encoding="utf-8")
    last_uuid = None
    if ledger.is_file():
        for ln in ledger.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rec = json.loads(ln)
                if rec.get("type") in ("user", "assistant") and rec.get("uuid"):
                    last_uuid = rec["uuid"]
    u_id = str(uuid.uuid4())
    a_id = str(uuid.uuid4())
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"parentUuid": last_uuid, "isSidechain": False, "userType": "external", "cwd": cwd_real, "sessionId": sid, "version": "2.1.346", "type": "user", "message": {"role": "user", "content": prompt}, "uuid": u_id, "timestamp": "2026-12-12T12:00:00Z"}) + "\\n")
        fh.write(json.dumps({"parentUuid": u_id, "isSidechain": False, "userType": "external", "cwd": cwd_real, "sessionId": sid, "version": "2.1.346", "type": "assistant", "message": {"id": "msg_x", "type": "message", "role": "assistant", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": f"Ack {prompt}"}], "stop_reason": "end_turn"}, "uuid": a_id, "timestamp": "2026-12-12T12:00:02Z"}) + "\\n")
""",
    )
    assert main(["create", "long-proj", "--from", str(seed_snap), "--vendor", "claude", "--workdir", str(long_repo), "--yes", "--json"]) == 0
    proj_meta = json.loads(capsys.readouterr().out)
    proj_venv_dir = Path(proj_meta["venv_dir"])

    assert main(["activate", "long-proj", "--shell", "sh", "-c", 'claude -p "Projects Turn 2"']) == 0
    _ = capsys.readouterr()
    assert main(["activate", "long-proj", "--shell", "sh", "-c", 'claude -p "Projects Turn 3"']) == 0
    _ = capsys.readouterr()

    proj_vmeta = VenvMetadata.model_validate_json((proj_venv_dir / "venv.json").read_text(encoding="utf-8"))
    assert proj_vmeta.pinned_session_id == "99999999-8888-4777-8666-555555555555"
    proj_c = SessionIR.model_validate_json((proj_venv_dir / "ir" / "content_ir.json").read_text(encoding="utf-8"))
    assert [t.user_text for t in proj_c.turns] == ["Seed Turn 1", "Projects Turn 2", "Projects Turn 3"]



