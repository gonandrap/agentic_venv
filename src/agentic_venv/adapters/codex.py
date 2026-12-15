"""OpenAI Codex CLI v0.174.0 adapter (SPEC-01, SPEC-02, SPEC-03, ARCH-01 §5)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tomlkit

from agentic_venv.models import (
    CompactionCheckpoint,
    DiagnosticWarning,
    DispositionMode,
    EnvironmentBundle,
    EnvWriteResult,
    ExitCode,
    GitRoots,
    HookItem,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    LivenessReport,
    LivenessStatus,
    MCPServerItem,
    MemoryItem,
    PermissionProfile,
    PermissionRule,
    PluginItem,
    PortIds,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
    RuleItem,
    SecurityTier,
    SessionIR,
    SessionSummary,
    SessionWriteResult,
    SkillItem,
    SourceDispositionJournal,
    TaskChecklistItem,
    VendorId,
)
from agentic_venv.translators.capsule import normalize_turns_for_target
from agentic_venv.translators.hooks import translate_hooks
from agentic_venv.translators.mcp_permissions import map_model_and_effort, translate_mcp_and_permissions
from agentic_venv.translators.rules_memory import (
    _register_exclude_paths,
    _resolve_codex_trust,
    translate_rules_and_memories,
)
from agentic_venv.translators.skills_plugins import compile_skills_subagents_plugins
from agentic_venv.utils.frontmatter import parse_frontmatter
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    ensure_dir_0700,
    sqlite_ro_backup,
)

if TYPE_CHECKING:
    from agentic_venv.transactions import TransactionManager

_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)")
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_WATERMARK_TS_RE = re.compile(r"rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-")
_WATERMARK_DIR_RE = re.compile(r"(?:^|/)sessions/(\d{4})/(\d{2})/(\d{2})/")
_SCAFFOLDING_PREFIXES = (
    "# AGENTS.md instructions for ",
    "# AGENTS.md instructions\n",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<skills_instructions>",
    "<multi_agent_role>",
    "<multi_agent_mode>",
)
_INTERACTIVE_SOURCES = {"cli", "vscode", '{"custom":"atlas"}', '{"custom":"chatgpt"}'}
_KNOWN_ROLLOUT_TYPES = {
    "session_meta",
    "turn_context",
    "response_item",
    "event_msg",
    "compacted",
    "world_state",
    "token_usage_record",
    "dynamic_tools_updated",
    "retained_context",
    "security_risk_score",
    "inter_agent_communication",
    "inter_agent_communication_metadata",
    "realtime_item",
}
_FORBIDDEN_LAUNCH_FLAGS = {"--trust", "--worktree"}


def _parse_iso_ms(ts: str) -> int:
    if not ts:
        return 0
    try:
        norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def _is_interactive_source(src: Any) -> bool:
    if isinstance(src, str):
        return src in _INTERACTIVE_SOURCES
    if isinstance(src, dict):
        return src.get("custom") in ("atlas", "chatgpt")
    return False


def _extract_msg_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict):
            txt = item.get("text")
            if isinstance(txt, str):
                parts.append(txt)
                continue
            img_u = item.get("image_url")
            if isinstance(img_u, str) and img_u.strip():
                parts.append(img_u.strip())
            elif isinstance(img_u, dict) and isinstance(img_u.get("url"), str):
                parts.append(img_u["url"].strip())
        elif isinstance(item, str):
            parts.append(item)
    return "\n".join(parts)


def _extract_tool_output_text(out_v: Any) -> str:
    if isinstance(out_v, str):
        return out_v
    if isinstance(out_v, list) and any(
        isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text", "input_image") for x in out_v
    ):
        return _extract_msg_text(out_v)
    return json.dumps(out_v, ensure_ascii=False)


def _is_boilerplate_lead(text: str) -> bool:
    low = text.lstrip().lower()
    return low.startswith(("[ported session", "# ported session"))


def _probe_git_meta(cwd_realpath: str) -> dict[str, str | None] | None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        head_p = subprocess.run(
            ["git", "-C", cwd_realpath, "rev-parse", "--verify", "--quiet", "HEAD"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        br_p = subprocess.run(
            ["git", "-C", cwd_realpath, "symbolic-ref", "--quiet", "--short", "HEAD"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if head_p.returncode != 0 and br_p.returncode != 0:
            return None
        url_p = subprocess.run(
            ["git", "-C", cwd_realpath, "config", "--get", "remote.origin.url"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return {
            "commit_hash": head_p.stdout.strip() or None,
            "branch": br_p.stdout.strip() or None,
            "repository_url": url_p.stdout.strip() or None,
        }
    except OSError:
        return None


def _is_scaffolding_message(payload: dict[str, Any]) -> bool:
    prov = payload.get("provenance")
    if isinstance(prov, dict) and prov.get("type") in {"harness", "tool"}:
        return True
    role = payload.get("role", "")
    if role == "developer":
        return True
    txt = _extract_msg_text(payload.get("content")).lstrip()
    return any(txt.startswith(pref) for pref in _SCAFFOLDING_PREFIXES)


def _ro_query(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    mem_conn = sqlite_ro_backup(db_path)
    mem_conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in mem_conn.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        mem_conn.close()


def _sanitize_codex_cli_flags(flags: list[str], port_id: str) -> list[str]:
    out: list[str] = []
    seen_profile = False
    idx = 0
    while idx < len(flags):
        tok = flags[idx]
        if tok in _FORBIDDEN_LAUNCH_FLAGS:
            idx += 1
            continue
        if tok == "-p" and idx + 1 < len(flags):
            prof_val = flags[idx + 1]
            if seen_profile and prof_val == port_id:
                idx += 2
                continue
            seen_profile = True
            out.extend(["-p", prof_val])
            idx += 2
            continue
        out.append(tok)
        idx += 1
    return out


class CodexAdapter:
    """Concrete VendorAdapter for OpenAI Codex CLI (`codex` v0.174.0)."""

    vendor: VendorId = "codex"

    def _codex_home(self) -> Path:
        raw = os.environ.get("CODEX_HOME")
        return Path(raw) if raw else (Path.home() / ".codex")

    def _read_last_watermark(self, codex_home: Path) -> str:
        rows = _ro_query(
            codex_home / "state_5.sqlite",
            "SELECT last_watermark FROM backfill_state ORDER BY id ASC LIMIT 1",
        )
        return str(rows[0]["last_watermark"]) if rows and rows[0].get("last_watermark") else ""

    def detect_cli_version(self) -> str | None:
        codex_bin = shutil.which("codex")
        if not codex_bin:
            return None
        try:
            proc = subprocess.run(
                [codex_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        m = _VERSION_RE.search(proc.stdout or proc.stderr or "")
        return m.group(1) if m else None

    def discover_sessions(
        self, cwd_realpath: str | None, include_all: bool = False, include_exec: bool = False
    ) -> list[SessionSummary]:
        codex_home = self._codex_home()
        real_cwd = canonical_path(cwd_realpath) if cwd_realpath else None
        state_db = codex_home / "state_5.sqlite"

        last_wm = self._read_last_watermark(codex_home)
        edge_rows = _ro_query(state_db, "SELECT child_thread_id FROM thread_spawn_edges")
        spawned_children = {str(r["child_thread_id"]) for r in edge_rows if r.get("child_thread_id")}
        all_thread_rows = _ro_query(
            state_db,
            """
            SELECT id, rollout_path, cwd, title, preview,
                   COALESCE(updated_at_ms, updated_at * 1000) AS effective_updated_ms,
                   recency_at_ms, source, archived, attached_thread_parent_id, git_branch
            FROM threads
            ORDER BY COALESCE(NULLIF(recency_at_ms, 0), COALESCE(updated_at_ms, updated_at * 1000)) DESC
            """,
        )
        known_db_ids = {str(r["id"]) for r in all_thread_rows if r.get("id")}
        summaries: list[SessionSummary] = []

        for row in all_thread_rows:
            sid = str(row["id"])
            if row.get("archived") or row.get("attached_thread_parent_id") is not None or sid in spawned_children:
                continue
            preview = str(row.get("preview") or "").strip()
            if not preview:
                continue
            src_val = row.get("source")
            if not include_exec and not _is_interactive_source(src_val):
                continue
            r_path = Path(str(row.get("rollout_path") or ""))
            if not r_path.is_file():
                continue
            row_cwd = canonical_path(str(row.get("cwd") or ""))
            if not include_all and real_cwd is not None and row_cwd != real_cwd:
                continue
            upd_ms = int(row.get("effective_updated_ms") or 0)
            summaries.append(
                SessionSummary(
                    vendor="codex",
                    session_id=sid,
                    cwd_realpath=row_cwd,
                    ledger_path=str(r_path),
                    title=str(row.get("title") or ""),
                    preview=preview,
                    updated_at_ms=upd_ms,
                    git_branch=row.get("git_branch"),
                )
            )

        sessions_dir = codex_home / "sessions"
        if sessions_dir.is_dir():
            for r_file in sorted(sessions_dir.rglob("rollout-*.jsonl"), reverse=True):
                rel_posix = r_file.relative_to(codex_home).as_posix()
                if last_wm and rel_posix <= last_wm:
                    continue
                meta_summary = self._inspect_unindexed_rollout(
                    r_file, known_db_ids | spawned_children, real_cwd, include_all, include_exec
                )
                if meta_summary is not None:
                    known_db_ids.add(meta_summary.session_id)
                    summaries.append(meta_summary)

        summaries.sort(key=lambda s: s.updated_at_ms, reverse=True)
        return summaries

    def _inspect_unindexed_rollout(
        self,
        r_file: Path,
        skip_ids: set[str],
        real_cwd: str | None,
        include_all: bool,
        include_exec: bool,
    ) -> SessionSummary | None:
        try:
            lines = r_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        sid = ""
        meta_cwd = ""
        git_branch: str | None = None
        preview = ""
        last_iso_ms = 0
        for raw_ln in lines:
            s = raw_ln.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            ts_ms = _parse_iso_ms(str(rec.get("timestamp") or ""))
            if ts_ms > last_iso_ms:
                last_iso_ms = ts_ms
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rtype == "session_meta":
                sid = str(payload.get("id") or payload.get("session_id") or "")
                if not sid or sid in skip_ids:
                    return None
                if not include_exec and not _is_interactive_source(payload.get("source", "cli")):
                    return None
                raw_c = str(payload.get("cwd") or "")
                meta_cwd = canonical_path(raw_c) if raw_c else ""
                if not include_all and real_cwd is not None and meta_cwd != real_cwd:
                    return None
                git_obj = payload.get("git")
                if isinstance(git_obj, dict) and isinstance(git_obj.get("branch"), str):
                    git_branch = git_obj["branch"]
            elif rtype == "response_item" and not preview:
                if payload.get("type") == "message" and payload.get("role") == "user" and not _is_scaffolding_message(payload):
                    preview = " ".join(_extract_msg_text(payload.get("content")).split())[:240]
            elif rtype == "event_msg" and not preview and payload.get("type") == "user_message":
                preview = " ".join(str(payload.get("message") or "").split())[:240]

        if not sid or not preview:
            return None
        mtime_ms = int(r_file.stat().st_mtime * 1000)
        return SessionSummary(
            vendor="codex",
            session_id=sid,
            cwd_realpath=meta_cwd,
            ledger_path=str(r_file),
            title=preview[:80],
            preview=preview,
            updated_at_ms=max(last_iso_ms, mtime_ms),
            git_branch=git_branch,
        )

    def _locate_rollout_and_row(self, session_ref: str) -> tuple[str, Path, dict[str, Any] | None]:
        codex_home = self._codex_home()
        state_db = codex_home / "state_5.sqlite"
        rows = _ro_query(
            state_db,
            "SELECT * FROM threads WHERE id = ? OR name = ? ORDER BY updated_at DESC",
            (session_ref, session_ref),
        )
        if not rows and re.fullmatch(r"[0-9a-fA-F-]{4,35}", session_ref):
            pref_rows = _ro_query(state_db, "SELECT * FROM threads WHERE id LIKE ?", (f"{session_ref}%",))
            if len(pref_rows) > 1:
                raise PortSessionError(
                    "ERR_AMBIGUOUS_SESSION_PREFIX",
                    f"Session prefix '{session_ref}' matches {len(pref_rows)} Codex threads.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            rows = pref_rows

        if rows:
            row = rows[0]
            sid = str(row["id"])
            rp = Path(str(row.get("rollout_path") or ""))
            if rp.is_file():
                return sid, rp, row
            arch_cand = codex_home / "archived_sessions" / rp.name
            if arch_cand.is_file():
                return sid, arch_cand, row

        candidates: list[Path] = []
        for base_sub in ("sessions", "archived_sessions"):
            bdir = codex_home / base_sub
            if bdir.is_dir():
                candidates.extend(sorted(bdir.rglob(f"*{session_ref}*.jsonl"), reverse=True))
        for cand in candidates:
            if not cand.is_file():
                continue
            try:
                first_line = cand.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                obj = json.loads(first_line)
                pl = obj.get("payload") or {}
                sid = str(pl.get("id") or pl.get("session_id") or session_ref)
                return sid, cand, (rows[0] if rows else None)
            except (IndexError, OSError, json.JSONDecodeError):
                return session_ref, cand, (rows[0] if rows else None)

        raise PortSessionError(
            "ERR_SESSION_NOT_FOUND",
            f"Codex session '{session_ref}' not found in {codex_home}.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    def _has_inflight_rollout_tail(self, rollout_path: Path) -> bool:
        try:
            raw = rollout_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        open_calls: set[str] = set()
        task_open = False
        for ln in raw.splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                return True
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rtype == "compacted":
                open_calls.clear()
                task_open = False
            elif rtype == "response_item":
                pt = pl.get("type")
                cid = str(pl.get("call_id") or "")
                if pt in ("function_call", "custom_tool_call") and cid:
                    open_calls.add(cid)
                elif pt in ("function_call_output", "custom_tool_call_output") and cid:
                    open_calls.discard(cid)
                elif pt == "message" and pl.get("role") == "assistant":
                    task_open = False
            elif rtype == "event_msg":
                et = pl.get("type")
                if et == "task_started":
                    task_open = True
                elif et in ("task_complete", "turn_aborted", "agent_message"):
                    task_open = False
        return bool(open_calls) or task_open

    def check_liveness(self, session_id: str, ledger_path: str | None = None) -> LivenessReport:
        codex_home = self._codex_home()
        rollout_p: Path | None = Path(ledger_path) if ledger_path else None
        if rollout_p is None:
            try:
                _, rollout_p, _ = self._locate_rollout_and_row(session_id)
            except PortSessionError:
                rollout_p = None
        rollout_real = canonical_path(rollout_p) if (rollout_p and rollout_p.exists()) else None

        fg_signals: list[str] = []
        bg_signals: list[str] = []
        lock_signals: list[str] = []
        my_pid = os.getpid()
        check_start = time.time()

        try:
            ps_proc = subprocess.run(["ps", "-axo", "pid=,comm=,args="], capture_output=True, text=True, timeout=3, check=False)
            if ps_proc.returncode == 0:
                for ln in ps_proc.stdout.splitlines():
                    parts = ln.strip().split(None, 2)
                    if len(parts) < 2 or not parts[0].isdigit() or int(parts[0]) == my_pid:
                        continue
                    comm_args = f"{parts[1]} {parts[2] if len(parts) > 2 else ''}"
                    if "codex" in comm_args and (
                        f"resume {session_id}" in comm_args
                        or f"fork {session_id}" in comm_args
                        or ("codex-app-server" in comm_args and (session_id in comm_args or (rollout_real and rollout_real in comm_args)))
                    ):
                        fg_signals.append(f"ps:pid={parts[0]}")
        except (OSError, subprocess.TimeoutExpired):
            pass

        if rollout_real:
            try:
                lsof_proc = subprocess.run(
                    ["lsof", "-w", "-n", "-P", "-F", "pfan", "--", rollout_real],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                cur_pid = 0
                for fl in lsof_proc.stdout.splitlines():
                    if fl.startswith("p") and fl[1:].isdigit():
                        cur_pid = int(fl[1:])
                    elif fl.startswith("a") and cur_pid and cur_pid != my_pid:
                        if any(ch in fl[1:] for ch in ("w", "u")):
                            fg_signals.append(f"lsof:pid={cur_pid}")
            except (OSError, subprocess.TimeoutExpired):
                pass

        q_rows = _ro_query(codex_home / "queue_1.sqlite", "SELECT id FROM queued_items WHERE thread_id = ? LIMIT 1", (session_id,))
        if q_rows:
            bg_signals.append(f"queue_1.sqlite:{q_rows[0]['id']}")

        edge_rows = _ro_query(
            codex_home / "state_5.sqlite",
            "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id = ? AND status = 'running' LIMIT 1",
            (session_id,),
        )
        if edge_rows:
            bg_signals.append(f"thread_spawn_edges:{edge_rows[0]['child_thread_id']}")

        now_ms = int(check_start * 1000)
        t_rows = _ro_query(
            codex_home / "state_5.sqlite",
            "SELECT COALESCE(updated_at_ms, updated_at * 1000) AS eff_ms FROM threads WHERE id = ?",
            (session_id,),
        )
        if t_rows and int(t_rows[0].get("eff_ms") or 0) > now_ms - 5000:
            lock_signals.append("state_5.sqlite:recent_updated_at_ms")

        if rollout_p and rollout_p.is_file():
            try:
                if rollout_p.stat().st_mtime > check_start - 3.0:
                    lock_signals.append("rollout:recent_mtime")
            except OSError:
                pass
            if self._has_inflight_rollout_tail(rollout_p):
                lock_signals.append("rollout:inflight_tail")

        status: LivenessStatus = "IDLE"
        if fg_signals:
            status = "LIVE_FOREGROUND"
        elif bg_signals:
            status = "LIVE_BACKGROUND_TASK"
        elif lock_signals:
            status = "RECENT_WRITE_LOCK"

        return LivenessReport(
            status=status,
            signals=[*fg_signals, *bg_signals, *lock_signals],
            has_background_tasks=bool(bg_signals),
        )

    def backup_source(self, session_id: str, backup_dir: Path, allow_active: bool = False) -> dict[str, Any]:
        ensure_dir_0700(backup_dir)
        codex_home = self._codex_home()
        sid, rollout_p, _ = self._locate_rollout_and_row(session_id)
        raw_bytes = rollout_p.read_bytes()
        rollout_sha = atomic_write_0600(backup_dir / rollout_p.name, raw_bytes)

        try:
            orig_rel = rollout_p.relative_to(codex_home).as_posix()
        except ValueError:
            orig_rel = f"sessions/1970/01/01/{rollout_p.name}"

        state_db = codex_home / "state_5.sqlite"
        state_payload: dict[str, Any] = {
            "vendor": "codex",
            "session_id": sid,
            "rollout_filename": rollout_p.name,
            "rollout_sha256": rollout_sha,
            "orig_abs_path": str(rollout_p),
            "orig_rel_path": orig_rel,
            "allow_active": allow_active,
            "threads": _ro_query(state_db, "SELECT * FROM threads WHERE id = ?", (sid,)),
            "thread_spawn_edges": _ro_query(
                state_db,
                "SELECT * FROM thread_spawn_edges WHERE parent_thread_id = ? OR child_thread_id = ?",
                (sid, sid),
            ),
            "thread_dynamic_tools": _ro_query(state_db, "SELECT * FROM thread_dynamic_tools WHERE thread_id = ?", (sid,)),
            "stage1_outputs": _ro_query(codex_home / "memories_1.sqlite", "SELECT * FROM stage1_outputs WHERE thread_id = ?", (sid,)),
            "thread_goals": _ro_query(codex_home / "goals_1.sqlite", "SELECT * FROM thread_goals WHERE thread_id = ?", (sid,)),
            "queued_items": _ro_query(codex_home / "queue_1.sqlite", "SELECT * FROM queued_items WHERE thread_id = ?", (sid,)),
        }
        atomic_write_0600(backup_dir / "source-state.json", json.dumps(state_payload, indent=2) + "\n")
        return state_payload

    def read_session(
        self, session_id: str, backup_dir: Path | None = None, allow_active: bool = False
    ) -> tuple[SessionIR, list[DiagnosticWarning]]:
        sid, live_rollout, thread_row = self._locate_rollout_and_row(session_id)
        liveness = self.check_liveness(sid, str(live_rollout))
        if liveness.status != "IDLE" and not allow_active:
            sig_str = ", ".join(liveness.signals) or liveness.status
            raise PortSessionError(
                "ERR_SOURCE_SESSION_ACTIVE",
                f"Exit or finish the active session in codex ({sig_str}), or pass --allow-active to snapshot into an isolated git worktree while keeping the source session untouched.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        warnings: list[DiagnosticWarning] = []
        if liveness.status != "IDLE" and allow_active:
            warnings.append(
                DiagnosticWarning(
                    code="WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT",
                    severity="warning",
                    message=f"Live Codex session '{sid}' snapshotted via --allow-active ({liveness.status}).",
                    item_ref=sid,
                )
            )
            if liveness.has_background_tasks:
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_ORPHAN_BACKGROUND_TASK",
                        severity="warning",
                        message=f"Codex background task/queue active on '{sid}'; OS process is not migrated.",
                        item_ref=sid,
                    )
                )

        if backup_dir is not None:
            ensure_dir_0700(backup_dir)
            st_file = backup_dir / "source-state.json"
            st_obj = json.loads(st_file.read_text(encoding="utf-8")) if st_file.is_file() else self.backup_source(sid, backup_dir, allow_active=allow_active)
            rollout_to_read = backup_dir / str(st_obj["rollout_filename"])
        else:
            rollout_to_read = live_rollout

        raw_lines = rollout_to_read.read_text(encoding="utf-8", errors="replace").splitlines()
        turns: list[IRTurn] = []
        archival_turns: list[IRTurn] = []
        checkpoints: list[CompactionCheckpoint] = []
        tasks: list[TaskChecklistItem] = []
        pending_calls: dict[str, IRToolPair] = {}
        dropped_events = 0
        repaired_count = 0
        orphan_count = 0

        cli_ver = self.detect_cli_version() or "0.174.0"
        src_cwd = canonical_path(str(thread_row["cwd"])) if (thread_row and thread_row.get("cwd")) else ""
        src_model: str | None = str(thread_row["model"]) if (thread_row and thread_row.get("model")) else None
        src_effort: str | None = str(thread_row["reasoning_effort"]) if (thread_row and thread_row.get("reasoning_effort")) else None
        repair_msg = (
            "[Tool interrupted: session snapshot ported live via --allow-active]"
            if allow_active
            else "[Ported session: tool execution was interrupted/in-progress at port time]"
        )

        def _close_dangling() -> None:
            nonlocal repaired_count
            for d_pair in list(pending_calls.values()):
                d_pair.status = "interrupted_repaired"
                d_pair.output_text = repair_msg
                repaired_count += 1
            pending_calls.clear()

        def _ensure_turn(ts_val: str) -> IRTurn:
            if not turns:
                turns.append(IRTurn(turn_index=0, timestamp=ts_val, user_kind="human", user_text="[Session resumed]", steps=[]))
            return turns[-1]

        def _has_completed_pair(step: IRAssistantStep) -> bool:
            return any(p.call_id not in pending_calls for p in step.tool_pairs)

        def _handle_response_item(pl: dict[str, Any], rec_ts: str) -> None:
            nonlocal dropped_events, orphan_count, tasks, src_model, src_effort
            ptype = pl.get("type")
            if ptype in ("compaction", "context_compaction"):
                dropped_events += 1
                return
            if ptype in ("compaction_trigger", "additional_tools", "configuration_update", "other"):
                if ptype == "configuration_update":
                    if pl.get("model"):
                        src_model = str(pl["model"])
                    if pl.get("effort") or pl.get("reasoning_effort"):
                        src_effort = str(pl.get("effort") or pl.get("reasoning_effort"))
                return
            if ptype == "message":
                if _is_scaffolding_message(pl):
                    return
                role = pl.get("role")
                txt = _extract_msg_text(pl.get("content"))
                if role == "user":
                    _close_dangling()
                    turns.append(IRTurn(turn_index=len(turns), timestamp=rec_ts, user_kind="human", user_text=txt, steps=[]))
                elif role == "assistant":
                    cur_t = _ensure_turn(rec_ts)
                    if not cur_t.steps or cur_t.steps[-1].tool_pairs:
                        cur_t.steps.append(IRAssistantStep(text=txt))
                    elif cur_t.steps[-1].text:
                        cur_t.steps[-1].text = f"{cur_t.steps[-1].text}\n\n{txt}"
                    else:
                        cur_t.steps[-1].text = txt
                return
            if ptype == "agent_message":
                cur_t = _ensure_turn(rec_ts)
                author = str(pl.get("author") or "agent")
                recipient = str(pl.get("recipient") or "")
                body_txt = _extract_msg_text(pl.get("content")) or str(pl.get("message") or "")
                formatted = f"[{author} -> {recipient}]: {body_txt}" if recipient else f"[{author}]: {body_txt}"
                if not cur_t.steps or cur_t.steps[-1].tool_pairs:
                    cur_t.steps.append(IRAssistantStep(text=formatted))
                elif cur_t.steps[-1].text:
                    cur_t.steps[-1].text = f"{cur_t.steps[-1].text}\n\n{formatted}"
                else:
                    cur_t.steps[-1].text = formatted
                return
            if ptype == "reasoning":
                cur_t = _ensure_turn(rec_ts)
                if not cur_t.steps or cur_t.steps[-1].tool_pairs:
                    cur_t.steps.append(IRAssistantStep())
                for s_item in pl.get("summary") or []:
                    if isinstance(s_item, dict) and isinstance(s_item.get("text"), str) and s_item["text"].strip():
                        if s_item["text"] not in cur_t.steps[-1].thinking:
                            cur_t.steps[-1].thinking.append(s_item["text"])
                return
            if ptype in ("function_call", "custom_tool_call", "tool_search_call"):
                cur_t = _ensure_turn(rec_ts)
                if not cur_t.steps or _has_completed_pair(cur_t.steps[-1]):
                    cur_t.steps.append(IRAssistantStep())
                t_name = "tool_search_call" if ptype == "tool_search_call" else str(pl.get("name") or ptype)
                cid = str(pl.get("call_id") or pl.get("id") or f"call_{len(turns)}_{len(cur_t.steps[-1].tool_pairs)}")
                if ptype == "custom_tool_call":
                    args_d: dict[str, Any] = {"_custom_raw_input": str(pl.get("input") or "")}
                    ckind = "custom"
                else:
                    raw_a = pl.get("arguments", "{}")
                    try:
                        pa = json.loads(raw_a) if isinstance(raw_a, str) else raw_a
                    except json.JSONDecodeError:
                        pa = {"_raw_arguments": str(raw_a)}
                    args_d = pa if isinstance(pa, dict) else {"value": pa}
                    ckind = "function"
                    if t_name == "update_plan" and isinstance(args_d.get("plan"), list):
                        new_tasks: list[TaskChecklistItem] = []
                        for idx_p, p_row in enumerate(args_d["plan"], start=1):
                            if isinstance(p_row, dict) and p_row.get("step"):
                                st_raw = str(p_row.get("status") or "pending")
                                st_norm = st_raw if st_raw in ("pending", "in_progress", "completed") else "pending"
                                new_tasks.append(TaskChecklistItem(item_id=f"plan-{idx_p}", subject=str(p_row["step"]), status=st_norm))  # type: ignore[arg-type]
                        if new_tasks:
                            tasks = new_tasks
                pair = IRToolPair(call_id=cid, call_kind=ckind, tool_name=t_name, arguments=args_d, status="interrupted_repaired")  # type: ignore[arg-type]
                cur_t.steps[-1].tool_pairs.append(pair)
                pending_calls[cid] = pair
                return
            if ptype in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
                cid = str(pl.get("call_id") or "")
                out_v = pl.get("tools") if (ptype == "tool_search_output" and "tools" in pl and "output" not in pl) else pl.get("output", "")
                out_s = _extract_tool_output_text(out_v)
                matched = pending_calls.pop(cid, None)
                if matched is not None:
                    matched.output_text = out_s
                    matched.status = "error" if pl.get("status") == "failed" else "ok"
                else:
                    orphan_count += 1
                return
            if ptype in ("web_search_call", "image_generation_call", "local_shell_call"):
                cur_t = _ensure_turn(rec_ts)
                if not cur_t.steps or _has_completed_pair(cur_t.steps[-1]):
                    cur_t.steps.append(IRAssistantStep())
                cid = str(pl.get("id") or pl.get("call_id") or f"builtin_{ptype}_{len(cur_t.steps[-1].tool_pairs)}")
                act = pl.get("action") if isinstance(pl.get("action"), dict) else {}
                st_b = "error" if pl.get("status") == "failed" else "ok"
                cur_t.steps[-1].tool_pairs.append(
                    IRToolPair(
                        call_id=cid,
                        call_kind="builtin_self_contained",
                        tool_name=str(ptype),
                        arguments=act,
                        output_text=f"[{ptype}: {json.dumps(act, ensure_ascii=False)}]",
                        status=st_b,  # type: ignore[arg-type]
                    )
                )
                return
            dropped_events += 1

        for raw_ln in raw_lines:
            s = raw_ln.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                dropped_events += 1
                continue
            if not isinstance(rec, dict):
                dropped_events += 1
                continue
            rtype = str(rec.get("type") or "")
            rec_ts = str(rec.get("timestamp") or "")
            if rtype not in _KNOWN_ROLLOUT_TYPES:
                dropped_events += 1
                continue
            pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rtype == "session_meta":
                if pl.get("cli_version"):
                    cli_ver = str(pl["cli_version"])
                if pl.get("cwd"):
                    src_cwd = canonical_path(str(pl["cwd"]))
            elif rtype == "turn_context":
                if pl.get("model"):
                    src_model = str(pl["model"])
                if pl.get("effort") or pl.get("reasoning_effort"):
                    src_effort = str(pl.get("effort") or pl.get("reasoning_effort"))
            elif rtype == "compacted":
                _close_dangling()
                for pre_t in turns:
                    archival_turns.append(pre_t.model_copy(update={"turn_index": len(archival_turns)}))
                turns.clear()
                checkpoints.append(CompactionCheckpoint(summary_text=str(pl.get("message") or ""), timestamp=rec_ts))
                for rep_item in pl.get("replacement_history") or []:
                    if isinstance(rep_item, dict):
                        _handle_response_item(rep_item, rec_ts)
            elif rtype == "response_item":
                _handle_response_item(pl, rec_ts)
            elif rtype == "event_msg":
                if pl.get("type") == "agent_reasoning" and isinstance(pl.get("text"), str) and pl["text"].strip():
                    cur_t = _ensure_turn(rec_ts)
                    if not cur_t.steps or cur_t.steps[-1].tool_pairs:
                        cur_t.steps.append(IRAssistantStep())
                    if pl["text"] not in cur_t.steps[-1].thinking:
                        cur_t.steps[-1].thinking.append(pl["text"])

        _close_dangling()
        if repaired_count > 0:
            warnings.append(
                DiagnosticWarning(
                    code="WARN_DANGLING_TOOL_REPAIRED",
                    severity="warning",
                    message=f"Repaired {repaired_count} unpaired tool call(s) in Codex rollout '{sid}'.",
                    item_ref=sid,
                )
            )
        if orphan_count > 0:
            warnings.append(
                DiagnosticWarning(
                    code="WARN_ORPHAN_TOOL_OUTPUT_DROPPED",
                    severity="warning",
                    message=f"Dropped {orphan_count} orphan tool output record(s) lacking preceding call_id.",
                    item_ref=sid,
                )
            )

        title = str((thread_row or {}).get("title") or (thread_row or {}).get("name") or "")
        if not title and turns:
            title = turns[0].user_text.splitlines()[0][:120]

        for idx_t, t_obj in enumerate(turns):
            t_obj.turn_index = idx_t

        ir = SessionIR(
            source_vendor="codex",
            source_cli_version=cli_ver,
            session_id=sid,
            source_cwd_realpath=src_cwd or canonical_path(os.getcwd()),
            title=title,
            source_model=src_model,
            source_effort=src_effort,
            dropped_events=dropped_events,
            compaction_checkpoints=checkpoints,
            tasks=tasks,
            turns=turns,
            archival_pre_compaction_turns=archival_turns,
        )
        return ir, warnings

    def _parse_starlark_rules(self, rules_dir: Path) -> list[PermissionRule]:
        if not rules_dir.is_dir():
            return []
        dec_map = {"forbidden": "deny", "prompt": "ask", "allow": "allow"}
        out: list[PermissionRule] = []
        for rf in sorted(rules_dir.glob("*.rules")):
            try:
                txt = rf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in re.finditer(r"prefix_rule\s*\(([\s\S]*?)\)", txt):
                blk = m.group(1)
                m_pat = re.search(r"pattern\s*=\s*(\[[^\]]*\])", blk)
                m_dec = re.search(r'decision\s*=\s*["\'](forbidden|prompt|allow)["\']', blk)
                if not m_pat or not m_dec:
                    continue
                try:
                    toks = json.loads(m_pat.group(1))
                except json.JSONDecodeError:
                    continue
                if isinstance(toks, list) and toks:
                    expr = " ".join(str(x) for x in toks)
                    out.append(
                        PermissionRule(
                            decision=dec_map[m_dec.group(1)],  # type: ignore[arg-type]
                            kind="command",
                            target_expr=expr,
                        )
                    )
        return out

    def _parse_codex_hooks_map(self, hooks_map: Any, plugin_root: str | None = None) -> list[HookItem]:
        if not isinstance(hooks_map, dict):
            return []
        items: list[HookItem] = []
        for ev_name, groups in hooks_map.items():
            if not isinstance(groups, list):
                continue
            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                matcher = str(grp.get("matcher") or "")
                h_list = grp.get("hooks") if isinstance(grp.get("hooks"), list) else [grp]
                for h in h_list:
                    if not isinstance(h, dict):
                        continue
                    htype = str(h.get("type") or "command")
                    if htype not in ("command", "http", "prompt", "agent", "mcp_tool"):
                        htype = "command"
                    on_fail = "block" if h.get("onFailure") == "block" else "continue"
                    raw_sha = hashlib.sha256(
                        json.dumps({"e": ev_name, "m": matcher, "h": dict(h)}, sort_keys=True, default=str).encode("utf-8")
                    ).hexdigest()
                    items.append(
                        HookItem(
                            event=str(ev_name),
                            handler_type=htype,  # type: ignore[arg-type]
                            matcher=matcher,
                            command=str(h.get("command") or ""),
                            prompt=str(h.get("prompt") or ""),
                            model=str(h["model"]) if h.get("model") else None,
                            url=str(h["url"]) if h.get("url") else None,
                            timeout_sec=int(h.get("timeoutSec") or h.get("timeout") or 30),
                            on_failure=on_fail,  # type: ignore[arg-type]
                            plugin_root_dir=plugin_root,
                            sha256=raw_sha,
                        )
                    )
        return items

    def _parse_codex_hooks_file(self, hooks_file: Path, plugin_root: str | None = None) -> list[HookItem]:
        if not hooks_file.is_file():
            return []
        try:
            doc = json.loads(hooks_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        return self._parse_codex_hooks_map(doc.get("hooks") if isinstance(doc, dict) else None, plugin_root=plugin_root)

    def _parse_codex_mcp_map(
        self, mcp_tbl: Any, scope: str, plugin_root: str | None = None
    ) -> list[MCPServerItem]:
        if not isinstance(mcp_tbl, dict):
            return []
        servers: list[MCPServerItem] = []
        for name, cfg in mcp_tbl.items():
            if not isinstance(cfg, dict) or cfg.get("enabled") is False:
                continue
            raw_sha = hashlib.sha256(json.dumps({"n": name, "c": dict(cfg)}, sort_keys=True, default=str).encode("utf-8")).hexdigest()
            if "command" in cfg:
                servers.append(
                    MCPServerItem(
                        name=str(name),
                        scope=scope,  # type: ignore[arg-type]
                        transport="stdio",
                        sha256=raw_sha,
                        command=str(cfg["command"]),
                        args=[str(a) for a in (cfg.get("args") or [])],
                        env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
                        env_vars_passthrough=[str(v) for v in (cfg.get("env_vars") or [])],
                        cwd=str(cfg["cwd"]) if cfg.get("cwd") else None,
                        plugin_root_dir=plugin_root,
                    )
                )
            elif "url" in cfg:
                url = str(cfg["url"])
                tr = "ws" if url.startswith(("ws://", "wss://")) else "http"
                hdrs = {str(k): str(v) for k, v in (cfg.get("http_headers") or {}).items()}
                for hk, env_vn in (cfg.get("env_http_headers") or {}).items():
                    hdrs[str(hk)] = f"${{{env_vn}}}"
                servers.append(
                    MCPServerItem(
                        name=str(name),
                        scope=scope,  # type: ignore[arg-type]
                        transport=tr,  # type: ignore[arg-type]
                        sha256=raw_sha,
                        url=url,
                        headers=hdrs,
                        bearer_token_env_var=str(cfg["bearer_token_env_var"]) if cfg.get("bearer_token_env_var") else None,
                        plugin_root_dir=plugin_root,
                    )
                )
        return servers

    def _scan_skill_dirs(self, bases: list[Path], scope: str) -> list[SkillItem]:
        seen: set[str] = set()
        skills: list[SkillItem] = []
        for base in bases:
            if not base.is_dir():
                continue
            for sk_dir in sorted(base.iterdir(), key=lambda p: p.name):
                if sk_dir.name.startswith((".", "ps-", "pv-", "pu-")):
                    continue
                sk_md = sk_dir / "SKILL.md"
                if not sk_dir.is_dir() or not sk_md.is_file():
                    continue
                raw = sk_md.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                s_name = str(meta.get("name") or sk_dir.name)
                if s_name in seen:
                    continue
                seen.add(s_name)
                skills.append(
                    SkillItem(
                        name=s_name,
                        scope=scope,  # type: ignore[arg-type]
                        source_dir=str(sk_dir),
                        description=str(meta.get("description") or ""),
                        body_markdown=body,
                        sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                        disable_model_invocation=bool(meta.get("disable-model-invocation", False)),
                        user_invocable=bool(meta.get("user-invocable", True)),
                        extra_frontmatter=dict(meta),
                    )
                )
        return skills

    def _scan_codex_prompts(self, prompts_dir: Path) -> list[SkillItem]:
        if not prompts_dir.is_dir():
            return []
        prompts: list[SkillItem] = []
        for pf in sorted(prompts_dir.glob("*.md")):
            if pf.name.startswith((".", "ps-", "pv-", "pu-")) or not pf.is_file():
                continue
            raw = pf.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw)
            p_name = str(meta.get("name") or pf.stem)
            prompts.append(
                SkillItem(
                    name=p_name,
                    scope="global",
                    source_dir="",
                    description=str(meta.get("description") or ""),
                    body_markdown=body,
                    sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    disable_model_invocation=bool(meta.get("disable-model-invocation", True)),
                    user_invocable=True,
                    is_legacy_command=True,
                    extra_frontmatter=dict(meta),
                )
            )
        return prompts

    def _scan_codex_plugins(self, bases: list[Path], scope: str) -> list[PluginItem]:
        plugins: list[PluginItem] = []
        seen: set[str] = set()
        for base in bases:
            if not base.is_dir():
                continue
            for p_dir in sorted(base.iterdir(), key=lambda p: p.name):
                if not p_dir.is_dir() or p_dir.name.startswith((".", "ps-", "pv-", "pu-")):
                    continue
                manifest_f = p_dir / "plugin.json"
                if not manifest_f.is_file():
                    manifest_f = p_dir / ".codex-plugin" / "plugin.json"
                if not manifest_f.is_file():
                    continue
                try:
                    raw_m = manifest_f.read_text(encoding="utf-8")
                    m_obj = json.loads(raw_m)
                except (OSError, json.JSONDecodeError):
                    continue
                p_name = str(m_obj.get("name") or p_dir.name)
                if p_name in seen:
                    continue
                seen.add(p_name)
                p_skills = self._scan_skill_dirs([p_dir / "skills"], "workspace" if scope == "workspace" else "global")
                hooks_rel = ((m_obj.get("extensions") or {}).get("com.openai") or {}).get("hooks") or "./hooks/hooks.json"
                p_hooks = self._parse_codex_hooks_file(p_dir / str(hooks_rel).lstrip("./"), plugin_root=str(p_dir))
                p_mcps: list[MCPServerItem] = []
                for mcp_cand in (p_dir / "mcp.json", p_dir / ".mcp.json", p_dir / "mcp_config.json"):
                    if mcp_cand.is_file():
                        try:
                            mcp_doc = json.loads(mcp_cand.read_text(encoding="utf-8"))
                            if isinstance(mcp_doc, dict):
                                srv_tbl = mcp_doc.get("mcpServers") if isinstance(mcp_doc.get("mcpServers"), dict) else mcp_doc.get("servers")
                                if isinstance(srv_tbl, dict):
                                    p_mcps.extend(
                                        self._parse_codex_mcp_map(
                                            srv_tbl,
                                            "workspace" if scope == "workspace" else "global_user",
                                            plugin_root=str(p_dir),
                                        )
                                    )
                        except (OSError, json.JSONDecodeError):
                            pass
                rules_parts = [rf.read_text(encoding="utf-8", errors="replace") for rf in sorted((p_dir / "rules").glob("*.md"))] if (p_dir / "rules").is_dir() else []
                plugins.append(
                    PluginItem(
                        name=p_name,
                        scope=scope,  # type: ignore[arg-type]
                        source_dir=str(p_dir),
                        rules_markdown="\n\n".join(rules_parts),
                        sha256=hashlib.sha256(raw_m.encode("utf-8")).hexdigest(),
                        skills=p_skills,
                        hooks=p_hooks,
                        mcp_servers=p_mcps,
                    )
                )
        return plugins

    def read_environment(
        self, session_ir: SessionIR, src_roots: GitRoots, opts: PortOptions
    ) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]:
        codex_home = self._codex_home()
        src_wt = Path(canonical_path(src_roots.worktree_root))
        main_wt = Path(canonical_path(src_roots.main_checkout_root))
        real_cwd = Path(canonical_path(session_ir.source_cwd_realpath))
        warnings: list[DiagnosticWarning] = []

        ws_cfg_p = src_wt / ".codex" / "config.toml"
        user_cfg_p = codex_home / "config.toml"
        ws_cfg: dict[str, Any] = dict(tomlkit.parse(ws_cfg_p.read_text(encoding="utf-8"))) if ws_cfg_p.is_file() else {}
        user_cfg: dict[str, Any] = dict(tomlkit.parse(user_cfg_p.read_text(encoding="utf-8"))) if user_cfg_p.is_file() else {}
        fb_raw = ws_cfg.get("project_doc_fallback_filenames") or user_cfg.get("project_doc_fallback_filenames") or []
        fallback_doc_names = [str(x) for x in fb_raw] if isinstance(fb_raw, list) else []

        rules: list[RuleItem] = []
        memories: list[MemoryItem] = []
        tasks: list[TaskChecklistItem] = list(session_ir.tasks)
        seen_task_subjects = {t.subject for t in tasks}

        if opts.include_global_memory != "off":
            for g_rule_name in ("AGENTS.override.md", "AGENTS.md"):
                gp = codex_home / g_rule_name
                if gp.is_file():
                    gtxt = gp.read_text(encoding="utf-8", errors="replace")
                    if gtxt.strip():
                        rules.append(
                            RuleItem(
                                logical_name=f"~/.codex/{g_rule_name}",
                                source_abs_path=str(gp),
                                body_markdown=gtxt,
                                sha256=hashlib.sha256(gtxt.encode("utf-8")).hexdigest(),
                                source_scope="global",
                            )
                        )
                    break
            for g_mem_cand in (codex_home / "memories_v2" / "memory_summary.md", codex_home / "memories" / "memory_summary.md"):
                if g_mem_cand.is_file():
                    gm_txt = g_mem_cand.read_text(encoding="utf-8", errors="replace")
                    if gm_txt.strip():
                        memories.append(
                            MemoryItem(
                                logical_name="codex_stage2_summary.md",
                                content=gm_txt,
                                sha256=hashlib.sha256(gm_txt.encode("utf-8")).hexdigest(),
                                source_abs_path=str(g_mem_cand),
                                kind="global",
                                scope="global",
                            )
                        )
                    break

        ov_root = src_wt / "AGENTS.override.md"
        ag_root = src_wt / "AGENTS.md"
        if ov_root.is_file():
            ov_txt = ov_root.read_text(encoding="utf-8", errors="replace")
            if ov_txt.strip():
                if ag_root.is_file():
                    ag_txt = ag_root.read_text(encoding="utf-8", errors="replace")
                    if ag_txt.strip():
                        rules.append(
                            RuleItem(
                                logical_name="AGENTS.md",
                                source_abs_path=str(ag_root),
                                body_markdown=ag_txt,
                                sha256=hashlib.sha256(ag_txt.encode("utf-8")).hexdigest(),
                                source_scope="workspace_root",
                            )
                        )
                rules.append(
                    RuleItem(
                        logical_name="AGENTS.override.md",
                        source_abs_path=str(ov_root),
                        body_markdown=ov_txt,
                        sha256=hashlib.sha256(ov_txt.encode("utf-8")).hexdigest(),
                        source_scope="workspace_local",
                    )
                )
        elif ag_root.is_file():
            ag_txt = ag_root.read_text(encoding="utf-8", errors="replace")
            if ag_txt.strip():
                rules.append(
                    RuleItem(
                        logical_name="AGENTS.md",
                        source_abs_path=str(ag_root),
                        body_markdown=ag_txt,
                        sha256=hashlib.sha256(ag_txt.encode("utf-8")).hexdigest(),
                        source_scope="workspace_root",
                    )
                )
        else:
            for fb_name in fallback_doc_names:
                fb_p = src_wt / fb_name
                if fb_p.is_file():
                    fb_txt = fb_p.read_text(encoding="utf-8", errors="replace")
                    if fb_txt.strip():
                        rules.append(
                            RuleItem(
                                logical_name=fb_name,
                                source_abs_path=str(fb_p),
                                body_markdown=fb_txt,
                                sha256=hashlib.sha256(fb_txt.encode("utf-8")).hexdigest(),
                                source_scope="workspace_root",
                            )
                        )
                    break

        if real_cwd != src_wt and str(real_cwd).startswith(str(src_wt) + os.sep):
            cur_d = src_wt
            for part in real_cwd.relative_to(src_wt).parts:
                cur_d = cur_d / part
                rel_d = cur_d.relative_to(src_wt).as_posix()
                for sub_cand in ("AGENTS.override.md", "AGENTS.md", *fallback_doc_names):
                    sub_p = cur_d / sub_cand
                    if sub_p.is_file():
                        stxt = sub_p.read_text(encoding="utf-8", errors="replace")
                        if stxt.strip():
                            rules.append(
                                RuleItem(
                                    logical_name=f"{rel_d}/{sub_cand}",
                                    source_abs_path=str(sub_p),
                                    rel_dir=rel_d,
                                    body_markdown=stxt,
                                    sha256=hashlib.sha256(stxt.encode("utf-8")).hexdigest(),
                                    source_scope="workspace_subdir",
                                )
                            )
                        break

        s1_rows = _ro_query(
            codex_home / "memories_1.sqlite",
            "SELECT raw_memory, rollout_summary, rollout_slug FROM stage1_outputs WHERE thread_id = ?",
            (session_ir.session_id,),
        )
        for s1 in s1_rows:
            slug = str(s1.get("rollout_slug") or "thread")
            m_body = f"# {s1.get('rollout_summary') or 'Codex Stage-1 Thread Memory'}\n\n{s1.get('raw_memory') or ''}\n"
            memories.append(
                MemoryItem(
                    logical_name=f"stage1-{slug}.md",
                    content=m_body,
                    sha256=hashlib.sha256(m_body.encode("utf-8")).hexdigest(),
                    kind="codex_stage1",
                    scope="session",
                )
            )

        g_rows = _ro_query(
            codex_home / "goals_1.sqlite",
            "SELECT goal_id, objective, status FROM thread_goals WHERE thread_id = ?",
            (session_ir.session_id,),
        )
        for gr in g_rows:
            subj = str(gr.get("objective") or "").strip()
            if subj and subj not in seen_task_subjects:
                gst = str(gr.get("status") or "pending")
                norm_st = gst if gst in ("pending", "in_progress", "completed") else "pending"
                tasks.append(TaskChecklistItem(item_id=str(gr.get("goal_id") or f"goal-{len(tasks)+1}"), subject=subj, status=norm_st))  # type: ignore[arg-type]
                seen_task_subjects.add(subj)

        for inst_key in ("instructions", "developer_instructions"):
            inst_val = ws_cfg.get(inst_key)
            if isinstance(inst_val, str) and inst_val.strip():
                rules.append(
                    RuleItem(
                        logical_name=f"codex-{inst_key.replace('_', '-')}.md",
                        source_abs_path=str(ws_cfg_p),
                        body_markdown=inst_val,
                        sha256=hashlib.sha256(inst_val.encode("utf-8")).hexdigest(),
                        source_scope="modular",
                    )
                )

        db_t_rows = _ro_query(
            codex_home / "state_5.sqlite",
            "SELECT sandbox_policy, approval_mode FROM threads WHERE id = ?",
            (session_ir.session_id,),
        )
        db_sb_mode = ""
        db_ap_pol = ""
        if db_t_rows:
            db_ap_pol = str(db_t_rows[0].get("approval_mode") or "")
            raw_sp = db_t_rows[0].get("sandbox_policy")
            if isinstance(raw_sp, str) and raw_sp.strip():
                try:
                    sp_obj = json.loads(raw_sp)
                    if isinstance(sp_obj, dict) and sp_obj.get("type"):
                        db_sb_mode = str(sp_obj["type"])
                except json.JSONDecodeError:
                    db_sb_mode = raw_sp

        sb_mode = str(ws_cfg.get("sandbox_mode") or user_cfg.get("sandbox_mode") or db_sb_mode or "workspace-write")
        ap_pol = str(ws_cfg.get("approval_policy") or user_cfg.get("approval_policy") or db_ap_pol or "on-request")
        tier: SecurityTier = 2
        if sb_mode == "danger-full-access":
            tier = 4
        elif sb_mode == "read-only":
            tier = 0
        elif ap_pol == "never":
            tier = 3
        elif ap_pol == "untrusted":
            tier = 1

        sww = ws_cfg.get("sandbox_workspace_write") or user_cfg.get("sandbox_workspace_write") or {}
        add_dirs = [str(d) for d in (sww.get("writable_roots") or [])] if isinstance(sww, dict) else []
        net_restr = bool(isinstance(sww, dict) and sww.get("network_access") is False)
        perm_rules = self._parse_starlark_rules(src_wt / ".codex" / "rules")

        mcp_servers = self._parse_codex_mcp_map(ws_cfg.get("mcp_servers"), "workspace")
        if opts.include_user_mcp:
            mcp_servers.extend(self._parse_codex_mcp_map(user_cfg.get("mcp_servers"), "global_user"))

        skills = self._scan_skill_dirs([src_wt / ".agents" / "skills", src_wt / ".codex" / "skills"], "workspace")
        if opts.include_global_skills:
            skills.extend(self._scan_skill_dirs([codex_home / "skills", Path.home() / ".agents" / "skills"], "global"))
            seen_sk_names = {s.name for s in skills}
            for pr_sk in self._scan_codex_prompts(codex_home / "prompts"):
                if pr_sk.name not in seen_sk_names:
                    skills.append(pr_sk)
                    seen_sk_names.add(pr_sk.name)

        plugins = self._scan_codex_plugins([src_wt / ".codex" / "plugins", src_wt / ".agents" / "plugins"], "workspace")
        if opts.import_user_plugins:
            plugins.extend(self._scan_codex_plugins([codex_home / "plugins"], "global"))

        raw_hooks: list[HookItem] = []
        if src_roots.is_git and main_wt != src_wt:
            raw_hooks.extend(self._parse_codex_hooks_file(main_wt / ".codex" / "hooks.json"))
        raw_hooks.extend(self._parse_codex_hooks_file(src_wt / ".codex" / "hooks.json"))
        if isinstance(ws_cfg.get("hooks"), dict):
            raw_hooks.extend(self._parse_codex_hooks_map(ws_cfg.get("hooks")))
        for plug in plugins:
            raw_hooks.extend(plug.hooks)

        ws_hooks: list[HookItem] = []
        seen_hook_shas: set[str] = set()
        for hk in raw_hooks:
            if hk.sha256 not in seen_hook_shas:
                seen_hook_shas.add(hk.sha256)
                ws_hooks.append(hk)

        bundle = EnvironmentBundle(
            source_vendor="codex",
            source_session_id=session_ir.session_id,
            src_roots=src_roots,
            source_model=str(ws_cfg.get("model") or session_ir.source_model or user_cfg.get("model") or "") or None,
            source_effort=str(ws_cfg.get("model_reasoning_effort") or session_ir.source_effort or user_cfg.get("model_reasoning_effort") or "") or None,
            tasks=tasks,
            plan_markdown=session_ir.plan_markdown,
            rules=rules,
            memories=memories,
            skills=skills,
            plugins=plugins,
            hooks=ws_hooks,
            mcp_servers=mcp_servers,
            permissions=PermissionProfile(tier=tier, network_restricted=net_restr, additional_dirs=add_dirs, rules=perm_rules),
        )
        return bundle, warnings

    def write_environment(
        self,
        bundle: EnvironmentBundle,
        dst_roots: GitRoots,
        target_cwd: str,
        ids: PortIds,
        tx: TransactionManager,
        opts: PortOptions,
    ) -> EnvWriteResult:
        if not opts.no_env:
            _resolve_codex_trust(self._codex_home(), dst_roots, tx, opts)

        r1 = translate_rules_and_memories(bundle, "codex", dst_roots, target_cwd, ids, tx, opts)
        r2 = compile_skills_subagents_plugins(bundle, "codex", dst_roots, ids, tx, opts)
        r3 = translate_mcp_and_permissions(bundle, "codex", dst_roots, target_cwd, ids, tx, opts)
        combined_hooks = [*bundle.hooks, *r2.generated_hooks, *r3.generated_hooks]
        seen_h_shas: set[str] = set()
        dedup_hooks: list[HookItem] = []
        for h in combined_hooks:
            if h.sha256 not in seen_h_shas:
                seen_h_shas.add(h.sha256)
                dedup_hooks.append(h)
        r4 = translate_hooks(dedup_hooks, bundle.source_vendor, "codex", dst_roots, r3.mcp_server_map, ids, tx, opts)

        extra_flags: list[str] = []
        extra_warnings: list[DiagnosticWarning] = []
        if opts.expose_archive:
            extra_flags.extend(["--add-dir", str(tx.archive_root)])
            extra_warnings.append(
                DiagnosticWarning(
                    code="WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX",
                    severity="security",
                    message=f"Exposed host archive '{tx.archive_root}' to Codex sandbox via --add-dir.",
                    item_ref=str(tx.archive_root),
                )
            )

        merged_flags = _sanitize_codex_cli_flags([*r1.cli_flags, *r2.cli_flags, *r3.cli_flags, *r4.cli_flags, *extra_flags], ids.port_id)
        return EnvWriteResult(
            manifest_items=[*r1.manifest_items, *r2.manifest_items, *r3.manifest_items, *r4.manifest_items],
            warnings=[*r1.warnings, *r2.warnings, *r3.warnings, *r4.warnings, *extra_warnings],
            cli_flags=merged_flags,
            ephemeral_paths=list(dict.fromkeys([*r1.ephemeral_paths, *r2.ephemeral_paths, *r3.ephemeral_paths, *r4.ephemeral_paths])),
            mcp_server_map=dict(r3.mcp_server_map),
            generated_hooks=[*r2.generated_hooks, *r3.generated_hooks],
        )

    def _compute_rollout_rel_path(self, codex_home: Path, session_id: str) -> tuple[str, datetime, str]:
        last_wm = self._read_last_watermark(codex_home)
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        candidates = [now_utc]

        m_wm = _WATERMARK_TS_RE.search(last_wm)
        if m_wm:
            try:
                wm_dt = datetime.strptime(m_wm.group(1), "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc)
                candidates.append(wm_dt + timedelta(seconds=1))
            except ValueError:
                pass

        m_dir = _WATERMARK_DIR_RE.search(last_wm)
        dir_eod: datetime | None = None
        if m_dir:
            try:
                dy, dm, dd = int(m_dir.group(1)), int(m_dir.group(2)), int(m_dir.group(3))
                candidates.append(datetime(dy, dm, dd, 0, 0, 1, tzinfo=timezone.utc))
                dir_eod = datetime(dy, dm, dd, 23, 59, 59, tzinfo=timezone.utc) + timedelta(seconds=1)
            except ValueError:
                pass

        dt = max(candidates)
        rel = f"sessions/{dt:%Y/%m/%d}/rollout-{dt:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl"
        if last_wm and rel <= last_wm and dir_eod is not None and dir_eod > dt:
            dt = dir_eod
            rel = f"sessions/{dt:%Y/%m/%d}/rollout-{dt:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl"

        steps = 0
        while last_wm and rel <= last_wm and steps < 8:
            dt = dt + timedelta(seconds=1)
            rel = f"sessions/{dt:%Y/%m/%d}/rollout-{dt:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl"
            steps += 1

        if last_wm and rel <= last_wm:
            raise ValueError(f"Cannot advance rollout path past corrupt watermark '{last_wm}'.")
        return rel, dt, last_wm

    def _synthesize_rollout_lines(
        self,
        scrubbed_ir: SessionIR,
        norm_turns: list[IRTurn],
        capsule_path: Path,
        target_cwd: str,
        ids: PortIds,
        rollout_dt: datetime,
        opts: PortOptions,
        target_wt: str | None = None,
    ) -> list[dict[str, Any]]:
        iso_ts = rollout_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        real_cwd = canonical_path(target_cwd)
        wt_real = canonical_path(target_wt) if target_wt else real_cwd
        codex_home = self._codex_home()
        cap_rel = f".port_session/{ids.port_id}/capsule.md"
        git_meta = _probe_git_meta(real_cwd)
        meta_payload: dict[str, Any] = {
            "id": ids.target_session_id,
            "session_id": ids.target_session_id,
            "timestamp": iso_ts,
            "cwd": real_cwd,
            "originator": "codex_cli_rs",
            "cli_version": self.detect_cli_version() or "0.174.0",
            "source": "cli",
            "model_provider": "openai",
        }
        if git_meta is not None:
            meta_payload["git"] = git_meta

        tc_model: str | None = opts.target_model
        if not tc_model and scrubbed_ir.source_vendor == "codex" and scrubbed_ir.source_model:
            tc_model = scrubbed_ir.source_model
        if not tc_model:
            wt_trusted = opts.trust_target is True
            if opts.trust_target is None and (codex_home / "config.toml").is_file():
                try:
                    g_doc = tomlkit.parse((codex_home / "config.toml").read_text(encoding="utf-8"))
                    projs = g_doc.get("projects")
                    if isinstance(projs, dict) and isinstance(projs.get(wt_real), dict):
                        wt_trusted = projs[wt_real].get("trust_level") == "trusted"
                except Exception:
                    wt_trusted = False
            cfg_cands: list[Path] = []
            if wt_trusted:
                cfg_cands.append(Path(wt_real) / ".codex" / "config.toml")
            cfg_cands.append(codex_home / "config.toml")
            for cfg_cand in cfg_cands:
                if cfg_cand.is_file():
                    try:
                        parsed_cfg = tomlkit.parse(cfg_cand.read_text(encoding="utf-8"))
                        if isinstance(parsed_cfg.get("model"), str) and str(parsed_cfg["model"]).strip():
                            tc_model = str(parsed_cfg["model"]).strip()
                            break
                    except Exception:
                        pass

        m_flags, _ = map_model_and_effort(
            scrubbed_ir.source_vendor, "codex", scrubbed_ir.source_model, scrubbed_ir.source_effort, opts
        )
        tc_effort = "medium"
        for fl_idx, fl_tok in enumerate(m_flags[:-1]):
            if fl_tok == "-c" and m_flags[fl_idx + 1].startswith('model_reasoning_effort="'):
                tc_effort = m_flags[fl_idx + 1].split('"', 2)[1]
                break

        tc_payload: dict[str, Any] = {
            "turn_id": "turn_0",
            "cwd": real_cwd,
            "approval_policy": "on-request",
            "effort": tc_effort,
            "sandbox_policy": {"type": "workspace-write"},
        }
        if tc_model:
            tc_payload["model"] = tc_model

        lines: list[dict[str, Any]] = [
            {
                "timestamp": iso_ts,
                "type": "session_meta",
                "payload": meta_payload,
            },
            {
                "timestamp": iso_ts,
                "type": "turn_context",
                "payload": tc_payload,
            },
        ]

        plan_suffix = ""
        if scrubbed_ir.tasks:
            plan_items = "; ".join(f"[{t.status}] {t.subject}" for t in scrubbed_ir.tasks[:10])
            plan_suffix = f"\nActive Plan (update_plan): {plan_items}"

        for t_idx, turn in enumerate(norm_turns):
            t_ts = turn.timestamp or iso_ts
            u_txt = turn.user_text
            if t_idx == 0:
                title_lead = scrubbed_ir.title.strip()
                if _is_boilerplate_lead(title_lead):
                    title_lead = ""
                if not title_lead and (not u_txt.strip() or _is_boilerplate_lead(u_txt)):
                    title_lead = next(
                        (
                            t.user_text.splitlines()[0].strip()[:120]
                            for t in scrubbed_ir.turns
                            if t.user_kind == "human" and t.user_text.strip() and not _is_boilerplate_lead(t.user_text)
                        ),
                        f"Ported {scrubbed_ir.source_vendor} session {scrubbed_ir.session_id[:8]}",
                    )
                if title_lead and not u_txt.startswith(title_lead):
                    u_txt = f"{title_lead}\n\n{u_txt}\n\n[Ported Session Context Capsule: {cap_rel}]{plan_suffix}"
                else:
                    u_txt = f"{u_txt}\n\n[Ported Session Context Capsule: {cap_rel}]{plan_suffix}"

            lines.append({"timestamp": t_ts, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": u_txt}]}})
            lines.append({"timestamp": t_ts, "type": "event_msg", "payload": {"type": "user_message", "message": u_txt}})

            for s_idx, step in enumerate(turn.steps):
                for th in step.thinking:
                    if th.strip():
                        lines.append({"timestamp": t_ts, "type": "event_msg", "payload": {"type": "agent_reasoning", "text": th}})
                for p_idx, pair in enumerate(step.tool_pairs):
                    cid = f"call_{hashlib.sha256(f'{ids.port_uuid}:{t_idx}:{s_idx}:{p_idx}:{pair.call_id}'.encode('utf-8')).hexdigest()[:24]}"
                    if pair.call_kind == "custom" and scrubbed_ir.source_vendor == "codex":
                        lines.append({"timestamp": t_ts, "type": "response_item", "payload": {"type": "custom_tool_call", "name": pair.tool_name, "input": str(pair.arguments.get("_custom_raw_input", "")), "call_id": cid}})
                        lines.append({"timestamp": t_ts, "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": cid, "output": pair.output_text}})
                    else:
                        lines.append({"timestamp": t_ts, "type": "response_item", "payload": {"type": "function_call", "name": pair.tool_name, "arguments": json.dumps(pair.arguments, ensure_ascii=False), "call_id": cid}})
                        lines.append({"timestamp": t_ts, "type": "response_item", "payload": {"type": "function_call_output", "call_id": cid, "output": pair.output_text}})

                a_txt = step.text
                if t_idx == len(norm_turns) - 1 and s_idx == len(turn.steps) - 1 and cap_rel not in a_txt:
                    a_txt = f"{a_txt.rstrip()}\n\n[Ported session handoff ready; capsule at {cap_rel}]".lstrip()
                if a_txt.strip():
                    lines.append({"timestamp": t_ts, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": a_txt}]}})
                    lines.append({"timestamp": t_ts, "type": "event_msg", "payload": {"type": "agent_message", "message": a_txt}})

        return lines

    def _validate_rollout_lines(
        self, lines: list[dict[str, Any]], rel_path: str, last_wm: str, target_cwd: str
    ) -> None:
        if last_wm and rel_path <= last_wm:
            raise ValueError(f"Rollout path '{rel_path}' is not > last_watermark '{last_wm}'.")
        if not lines or lines[0].get("type") != "session_meta":
            raise ValueError("Rollout line 0 must be session_meta.")
        meta_pl = lines[0].get("payload") or {}
        if meta_pl.get("cwd") != canonical_path(target_cwd) or meta_pl.get("source") != "cli":
            raise ValueError("Rollout session_meta.cwd or source mismatch.")

        fn_cids: list[str] = []
        fn_outs: list[str] = []
        cust_cids: list[str] = []
        cust_outs: list[str] = []
        user_evs: list[str] = []
        agent_evs: list[str] = []

        for rec in lines:
            rt = rec.get("type")
            pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rt == "response_item":
                pt = pl.get("type")
                if pt == "reasoning":
                    raise ValueError("Foreign response_item.reasoning items are forbidden in synthesized Codex rollouts.")
                if pt == "function_call":
                    cid = pl.get("call_id")
                    args_s = pl.get("arguments")
                    if not isinstance(cid, str) or not cid.strip() or not isinstance(args_s, str):
                        raise ValueError("Invalid function_call call_id or non-string arguments.")
                    json.loads(args_s)
                    fn_cids.append(cid)
                elif pt == "function_call_output":
                    fn_outs.append(str(pl.get("call_id") or ""))
                elif pt == "custom_tool_call":
                    cid = pl.get("call_id")
                    if not isinstance(cid, str) or not cid.strip():
                        raise ValueError("Invalid custom_tool_call call_id.")
                    cust_cids.append(cid)
                elif pt == "custom_tool_call_output":
                    cust_outs.append(str(pl.get("call_id") or ""))
            elif rt == "event_msg":
                et = pl.get("type")
                if et == "user_message" and str(pl.get("message") or "").strip():
                    user_evs.append(str(pl["message"]))
                elif et == "agent_message" and str(pl.get("message") or "").strip():
                    agent_evs.append(str(pl["message"]))

        if fn_cids != fn_outs or len(set(fn_cids)) != len(fn_cids):
            raise ValueError("Mismatched or duplicate function_call / function_call_output call_id bijection.")
        if cust_cids != cust_outs or len(set(cust_cids)) != len(cust_cids):
            raise ValueError("Mismatched or duplicate custom_tool_call / custom_tool_call_output call_id bijection.")
        if not user_evs or not agent_evs:
            raise ValueError("Synthesized rollout lacks user_message or agent_message preview events.")
        if user_evs[0].lstrip().startswith("[Ported Session"):
            raise ValueError("First user_message starts with capsule boilerplate.")

    def write_session(
        self,
        scrubbed_ir: SessionIR,
        tail_turns: list[IRTurn],
        capsule_md: str,
        capsule_path: Path,
        target_wt: str,
        target_cwd: str,
        ids: PortIds,
        tx: TransactionManager,
        opts: PortOptions,
    ) -> SessionWriteResult:
        if not opts.dry_run:
            ps_root = Path(canonical_path(target_wt)) / ".port_session"
            tx.record_created_dir(ps_root)
            ensure_dir_0700(ps_root)
            tx.record_created_dir(capsule_path.parent)
            ensure_dir_0700(capsule_path.parent)
            tx.write_created_file(capsule_path, capsule_md, mode=0o600)
            os.chmod(ps_root, 0o700)
            os.chmod(capsule_path.parent, 0o700)
            _register_exclude_paths(target_wt, target_cwd, ids.port_id, [], opts.commit_env, tx, opts.dry_run)

        cap_boot = f"Read .port_session/{ids.port_id}/capsule.md to restore ported session {ids.port_id}, summarize active tasks in 3 bullets, and await instructions."
        if opts.strategy == "capsule":
            return SessionWriteResult(
                target_session_id=ids.target_session_id,
                strategy_executed="capsule",
                injected_turns=0,
                bootstrap_resume_arg=cap_boot,
            )

        codex_home = self._codex_home()
        handoff_note = f"Session ported ({ids.port_id}); context capsule at .port_session/{ids.port_id}/capsule.md."
        norm_turns = normalize_turns_for_target(tail_turns, "codex", handoff_note)
        rollout_abs: Path | None = None

        try:
            rel_path, rollout_dt, last_wm = self._compute_rollout_rel_path(codex_home, ids.target_session_id)
            rollout_abs = codex_home / rel_path
            lines = self._synthesize_rollout_lines(
                scrubbed_ir, norm_turns, capsule_path, target_cwd, ids, rollout_dt, opts, target_wt=target_wt
            )
            self._validate_rollout_lines(lines, rel_path, last_wm, target_cwd)
            raw_jsonl = "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n"
            sha = hashlib.sha256(raw_jsonl.encode("utf-8")).hexdigest()
            if not opts.dry_run:
                tx.write_created_file(rollout_abs, raw_jsonl, mode=0o600)
                if tx.journal is not None:
                    tx.journal.source_disposition.target_injected_turns = len(norm_turns)
                    tx._flush()
            return SessionWriteResult(
                target_session_id=ids.target_session_id,
                strategy_executed="hybrid",
                injected_turns=len(norm_turns),
                ledger_abs_path=str(rollout_abs),
                ledger_sha256=sha,
                bootstrap_resume_arg=ids.target_session_id,
            )
        except Exception as exc:
            if rollout_abs is not None:
                if rollout_abs.is_file():
                    rollout_abs.unlink()
                if tx.journal is not None:
                    r_real = str(Path(canonical_path(rollout_abs.parent)) / rollout_abs.name) if rollout_abs.parent.exists() else str(rollout_abs)
                    tx.journal.mutations = [m for m in tx.journal.mutations if m.abs_path not in (str(rollout_abs), r_real)]
                    tx.journal.source_disposition.target_injected_turns = 0
                    tx._flush()
            fb_msg = f"Downgraded hybrid strategy to capsule fallback: {exc}"
            return SessionWriteResult(
                target_session_id=ids.target_session_id,
                strategy_executed="capsule",
                fallback_reason=str(exc),
                injected_turns=0,
                ledger_abs_path=None,
                bootstrap_resume_arg=cap_boot,
                warnings=[
                    DiagnosticWarning(
                        code="WARN_STRATEGY_FALLBACK_TO_CAPSULE",
                        severity="warning",
                        message=fb_msg,
                        item_ref=ids.target_session_id,
                    )
                ],
            )

    def validate_target(
        self,
        session_res: SessionWriteResult,
        env_res: EnvWriteResult,
        capsule_path: Path,
        target_wt: str,
        target_cwd: str,
    ) -> None:
        codex_home = self._codex_home()
        try:
            if not capsule_path.is_file() or not capsule_path.read_text(encoding="utf-8").strip():
                raise ValueError(f"Missing or empty capsule.md at {capsule_path}.")

            for idx, fl in enumerate(env_res.cli_flags):
                if fl == "-p" and idx + 1 < len(env_res.cli_flags):
                    prof_p = codex_home / f"{env_res.cli_flags[idx + 1]}.config.toml"
                    if not prof_p.is_file():
                        raise ValueError(f"Missing Codex profile {prof_p}.")
                    tomlkit.parse(prof_p.read_text(encoding="utf-8"))

            l2_cfg = Path(target_wt) / ".codex" / "config.toml"
            if l2_cfg.is_file():
                tomlkit.parse(l2_cfg.read_text(encoding="utf-8"))

            for h_cand in (Path(target_wt) / ".codex" / "hooks.json", codex_home / "hooks.json"):
                if h_cand.is_file():
                    json.loads(h_cand.read_text(encoding="utf-8"))

            if session_res.strategy_executed == "hybrid":
                if not session_res.ledger_abs_path or not Path(session_res.ledger_abs_path).is_file():
                    raise ValueError("Hybrid strategy missing rollout file on disk.")
                r_file = Path(session_res.ledger_abs_path)
                rel_p = r_file.relative_to(codex_home).as_posix()
                last_wm = self._read_last_watermark(codex_home)
                parsed = [json.loads(ln) for ln in r_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self._validate_rollout_lines(parsed, rel_p, last_wm, target_cwd)
        except Exception as exc:
            raise PortSessionError(
                "ERR_TARGET_VALIDATION_FAILED",
                f"Target Codex validation failed: {exc}",
                ExitCode.AUTO_ROLLED_BACK,
            ) from exc

    def build_launch_command(
        self,
        session_ir: SessionIR,
        session_res: SessionWriteResult,
        env_res: EnvWriteResult,
        capsule_path: Path,
        target_cwd: str,
        ids: PortIds,
        opts: PortOptions,
    ) -> list[str]:
        clean_flags = _sanitize_codex_cli_flags(env_res.cli_flags, ids.port_id)
        base = ["codex", "-C", canonical_path(target_cwd), *clean_flags]
        if session_res.strategy_executed == "hybrid":
            return [*base, "resume", session_res.bootstrap_resume_arg or ids.target_session_id]
        boot = (
            session_res.bootstrap_resume_arg
            or f"Read .port_session/{ids.port_id}/capsule.md to restore ported session {ids.port_id}, summarize active tasks in 3 bullets, and await instructions."
        )
        return [*base, boot]

    def _is_state_db_busy(self, codex_home: Path) -> bool:
        state_db = codex_home / "state_5.sqlite"
        if not state_db.is_file():
            return False
        my_pid = os.getpid()
        db_targets = [
            canonical_path(p)
            for p in (state_db, Path(f"{state_db}-wal"), Path(f"{state_db}-shm"))
            if p.exists()
        ]
        if db_targets:
            try:
                lsof_proc = subprocess.run(
                    ["lsof", "-w", "-n", "-P", "-F", "pfa", "--", *db_targets],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                cur_pid = 0
                for fl in lsof_proc.stdout.splitlines():
                    if fl.startswith("p") and fl[1:].isdigit():
                        cur_pid = int(fl[1:])
                    elif fl.startswith("a") and cur_pid and cur_pid != my_pid:
                        if any(ch in fl[1:] for ch in ("w", "u")):
                            return True
            except (OSError, subprocess.TimeoutExpired):
                pass

        is_default_home = canonical_path(codex_home) == canonical_path(Path.home() / ".codex")
        try:
            ps_proc = subprocess.run(["ps", "-axo", "pid=,comm=,args="], capture_output=True, text=True, timeout=3, check=False)
            for ln in ps_proc.stdout.splitlines():
                parts = ln.strip().split(None, 2)
                if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) != my_pid:
                    ca = f"{parts[1]} {parts[2] if len(parts) > 2 else ''}"
                    if "codex-app-server" in ca and (str(codex_home) in ca or is_default_home):
                        return True
        except (OSError, subprocess.TimeoutExpired):
            pass

        probe: sqlite3.Connection | None = None
        try:
            probe = sqlite3.connect(str(state_db), timeout=0.05, isolation_level=None)
            probe.execute("BEGIN IMMEDIATE;")
            probe.execute("ROLLBACK;")
            return False
        except sqlite3.OperationalError:
            return True
        finally:
            if probe is not None:
                probe.close()

    @staticmethod
    def _insert_or_replace_rows(db_path: Path, table: str, rows: list[dict[str, Any]]) -> None:
        if not rows or not db_path.is_file():
            return
        conn = sqlite3.connect(str(db_path), timeout=2.0)
        try:
            cur_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not cur_cols:
                return
            for row in rows:
                valid = {k: v for k, v in row.items() if k in cur_cols}
                if not valid:
                    continue
                cols_sql = ", ".join(valid.keys())
                ph_sql = ", ".join("?" for _ in valid)
                conn.execute(f"INSERT OR REPLACE INTO {table} ({cols_sql}) VALUES ({ph_sql})", tuple(valid.values()))
            conn.commit()
        finally:
            conn.close()

    def dispose_source(
        self, session_id: str, mode: DispositionMode, archived_sources_root: Path, opts: PortOptions
    ) -> tuple[str | None, list[DiagnosticWarning]]:
        if mode == "keep":
            return None, []
        if opts.allow_active:
            raise PortSessionError(
                "ERR_ACTIVE_DISPOSITION_FORBIDDEN",
                "Source disposition archive/delete is forbidden when --allow-active is set.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        sid, rollout_p, _ = self._locate_rollout_and_row(session_id)
        if not _UUID_RE.match(sid):
            raise PortSessionError("ERR_INVALID_SESSION_ID", f"Invalid Codex session UUID '{sid}'.", ExitCode.PREFLIGHT_BLOCKED)
        if opts.dry_run:
            return (str(archived_sources_root / "codex" / sid) if mode == "archive" else None), []

        codex_home = self._codex_home()
        codex_bin = shutil.which("codex")
        state_db = codex_home / "state_5.sqlite"

        if mode == "archive":
            arch_meta_dir = ensure_dir_0700(archived_sources_root / "codex" / sid)
            arch_sessions = codex_home / "archived_sessions"
            arch_sessions.mkdir(parents=True, exist_ok=True)
            dst_arch = arch_sessions / rollout_p.name
            atomic_write_0600(
                arch_meta_dir / "origin.json",
                json.dumps({"session_id": sid, "orig_rollout_path": str(rollout_p), "archived_rollout_path": str(dst_arch)}, indent=2) + "\n",
            )
            if codex_bin:
                subprocess.run([codex_bin, "archive", sid], capture_output=True, text=True, timeout=10, check=False)
            if rollout_p.is_file() and rollout_p != dst_arch:
                shutil.move(str(rollout_p), str(dst_arch))
                os.chmod(dst_arch, 0o600)
            if state_db.is_file() and not self._is_state_db_busy(codex_home):
                conn = sqlite3.connect(str(state_db), timeout=2.0)
                try:
                    conn.execute("UPDATE threads SET archived = 1, archived_at = ? WHERE id = ?", (int(time.time()), sid))
                    conn.commit()
                finally:
                    conn.close()
            return str(arch_meta_dir), []

        if codex_bin:
            subprocess.run([codex_bin, "delete", "--force", sid], capture_output=True, text=True, timeout=10, check=False)
        if rollout_p.is_file():
            rollout_p.unlink()
        arch_cand = codex_home / "archived_sessions" / rollout_p.name
        if arch_cand.is_file():
            arch_cand.unlink()
        if state_db.is_file() and not self._is_state_db_busy(codex_home):
            conn = sqlite3.connect(str(state_db), timeout=2.0)
            try:
                conn.execute("DELETE FROM threads WHERE id = ?", (sid,))
                conn.execute("DELETE FROM thread_spawn_edges WHERE parent_thread_id = ? OR child_thread_id = ?", (sid, sid))
                conn.execute("DELETE FROM thread_dynamic_tools WHERE thread_id = ?", (sid,))
                conn.commit()
            finally:
                conn.close()
        return None, []

    def restore_source(
        self, disp: SourceDispositionJournal, strict_db_restore: bool = False
    ) -> list[DiagnosticWarning]:
        if disp.mode == "keep":
            return []
        codex_home = self._codex_home()
        bak_dir = Path(disp.backup_dir)
        st_file = bak_dir / "source-state.json"
        st_obj: dict[str, Any] = json.loads(st_file.read_text(encoding="utf-8")) if st_file.is_file() else {}
        sid = disp.session_id
        r_fname = str(st_obj.get("rollout_filename") or f"rollout-{sid}.jsonl")
        orig_abs = Path(str(st_obj.get("orig_abs_path") or (codex_home / "sessions" / r_fname)))

        if disp.mode == "archive":
            state_db = codex_home / "state_5.sqlite"
            busy_arch = self._is_state_db_busy(codex_home)
            if busy_arch and strict_db_restore:
                raise PortSessionError(
                    "ERR_CODEX_DB_BUSY",
                    "Refusing unarchive SQLite update while state_5.sqlite has an active writer (--strict-db-restore).",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            codex_bin = shutil.which("codex")
            if codex_bin:
                subprocess.run([codex_bin, "unarchive", sid], capture_output=True, text=True, timeout=10, check=False)
            arch_cand = codex_home / "archived_sessions" / r_fname
            if not orig_abs.is_file():
                orig_abs.parent.mkdir(parents=True, exist_ok=True)
                if arch_cand.is_file():
                    shutil.move(str(arch_cand), str(orig_abs))
                elif (bak_dir / r_fname).is_file():
                    atomic_write_0600(orig_abs, (bak_dir / r_fname).read_bytes())
            if state_db.is_file():
                if busy_arch or self._is_state_db_busy(codex_home):
                    cur_arch = _ro_query(state_db, "SELECT archived FROM threads WHERE id = ?", (sid,))
                    if cur_arch and cur_arch[0].get("archived"):
                        return [
                            DiagnosticWarning(
                                code="WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL",
                                severity="warning",
                                message=f"Restored archived rollout '{orig_abs.name}'; deferred SQLite unarchive due to live writer.",
                                item_ref=sid,
                            )
                        ]
                else:
                    conn = sqlite3.connect(str(state_db), timeout=2.0)
                    try:
                        conn.execute("UPDATE threads SET archived = 0, archived_at = NULL, rollout_path = ? WHERE id = ?", (str(orig_abs), sid))
                        conn.commit()
                    finally:
                        conn.close()
            return []

        busy = self._is_state_db_busy(codex_home)
        if busy and strict_db_restore:
            raise PortSessionError(
                "ERR_CODEX_DB_BUSY",
                "Refusing raw SQLite restore while state_5.sqlite has an active writer (--strict-db-restore).",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        last_wm = self._read_last_watermark(codex_home)
        orig_rel = str(st_obj.get("orig_rel_path") or "")
        if last_wm and (not orig_rel or orig_rel <= last_wm):
            fresh_rel, _, _ = self._compute_rollout_rel_path(codex_home, sid)
            restore_p = codex_home / fresh_rel
        else:
            restore_p = orig_abs

        bak_rollout = bak_dir / r_fname
        if bak_rollout.is_file():
            raw_b = bak_rollout.read_bytes()
            exp_sha = st_obj.get("rollout_sha256")
            if exp_sha and hashlib.sha256(raw_b).hexdigest() != exp_sha:
                raise PortSessionError("ERR_BACKUP_DIGEST_MISMATCH", f"Backup SHA-256 mismatch for {bak_rollout}.", ExitCode.INTERNAL_ERROR)
            atomic_write_0600(restore_p, raw_b)

        if busy or self._is_state_db_busy(codex_home):
            if strict_db_restore:
                restore_p.unlink(missing_ok=True)
                raise PortSessionError("ERR_CODEX_DB_BUSY", "state_5.sqlite became busy during restore.", ExitCode.PREFLIGHT_BLOCKED)
            return [
                DiagnosticWarning(
                    code="WARN_CODEX_DB_BUSY_DEFERRED_BACKFILL",
                    severity="warning",
                    message=f"Restored rollout '{restore_p.name}' above watermark; skipped raw SQLite writes due to live writer.",
                    item_ref=sid,
                )
            ]

        t_rows = [dict(r, rollout_path=str(restore_p), archived=0, archived_at=None) for r in (st_obj.get("threads") or [])]
        self._insert_or_replace_rows(codex_home / "state_5.sqlite", "threads", t_rows)
        self._insert_or_replace_rows(codex_home / "state_5.sqlite", "thread_spawn_edges", st_obj.get("thread_spawn_edges") or [])
        self._insert_or_replace_rows(codex_home / "state_5.sqlite", "thread_dynamic_tools", st_obj.get("thread_dynamic_tools") or [])
        self._insert_or_replace_rows(codex_home / "memories_1.sqlite", "stage1_outputs", st_obj.get("stage1_outputs") or [])
        self._insert_or_replace_rows(codex_home / "goals_1.sqlite", "thread_goals", st_obj.get("thread_goals") or [])
        return []

    def cleanup_target_session(self, journal: RollbackJournalV2, force: bool = False) -> list[DiagnosticWarning]:
        target_sid = journal.source_disposition.target_session_id
        codex_home = self._codex_home()
        found: list[Path] = []
        for sub in ("sessions", "archived_sessions"):
            b = codex_home / sub
            if b.is_dir():
                found.extend(sorted(b.rglob(f"*{target_sid}*.jsonl")))

        if found and not force:
            user_turns = 0
            for ln in found[0].read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    rec = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                pl = rec.get("payload") if isinstance(rec, dict) and isinstance(rec.get("payload"), dict) else {}
                if rec.get("type") == "response_item" and pl.get("type") == "message" and pl.get("role") == "user" and not _is_scaffolding_message(pl):
                    user_turns += 1
            expected = journal.source_disposition.target_injected_turns
            if user_turns > expected:
                return [
                    DiagnosticWarning(
                        code="WARN_TARGET_SESSION_MODIFIED_KEPT",
                        severity="warning",
                        message=f"Target Codex session '{target_sid}' has {user_turns} user turns (> {expected} injected); pass --force to delete.",
                        item_ref=target_sid,
                    )
                ]

        codex_bin = shutil.which("codex")
        if codex_bin and _UUID_RE.match(target_sid):
            subprocess.run([codex_bin, "delete", "--force", target_sid], capture_output=True, text=True, timeout=10, check=False)

        for rf in found:
            rf.unlink(missing_ok=True)
        state_db = codex_home / "state_5.sqlite"
        if state_db.is_file() and not self._is_state_db_busy(codex_home):
            conn = sqlite3.connect(str(state_db), timeout=2.0)
            try:
                conn.execute("DELETE FROM threads WHERE id = ?", (target_sid,))
                conn.commit()
            finally:
                conn.close()
        return []
