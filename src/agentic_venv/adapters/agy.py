"""Google Antigravity (`agy` v1.5.29) VendorAdapter implementation (ARCH-01 §5, SPEC-01/02/03)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import base64
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import time
from typing import TYPE_CHECKING, Any, Literal
import urllib.parse

from agentic_venv.models import (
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
    SubagentItem,
    TaskChecklistItem,
    VendorId,
)
from agentic_venv.translators.hooks import translate_hooks
from agentic_venv.translators.mcp_permissions import translate_mcp_and_permissions
from agentic_venv.translators.rules_memory import _register_exclude_paths, translate_rules_and_memories
from agentic_venv.translators.skills_plugins import compile_skills_subagents_plugins
from agentic_venv.utils.frontmatter import parse_frontmatter
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    ensure_dir_0700,
    resolve_git_roots,
    sqlite_ro_backup,
)

if TYPE_CHECKING:
    from agentic_venv.transactions import TransactionManager

_JSONC_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
_SEMVER_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_SYS_MSG_RE = re.compile(r"<SYSTEM_MESSAGE>\s*([\s\S]*?)\s*</SYSTEM_MESSAGE>")
_WRAPPER_STRIP_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>"
)
_OVERFLOW_URI_RE = re.compile(r"file://[^\s\"'<>]+")
_BG_TASK_ID_RE = re.compile(r"task id:\s*([^\s]+)", re.IGNORECASE)
_SYS_SENDER_RE = re.compile(r"\bsender=([^\s]+)")
_TASK_LINE_RE = re.compile(r"^\s*[-*]\s*\[([ xX/\-])\]\s*(.+?)\s*$")
_BLOCKED_BY_RE = re.compile(r"\s*\*?\(blockedBy:\s*([^)]+)\)\*?\s*$", re.IGNORECASE)
_SKIP_SCAN_DIRS = {".git", ".agents", ".claude", ".codex", ".port_session", ".worktrees", "node_modules", ".venv"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_jsonc(raw: str) -> Any:
    cleaned = _JSONC_TOKEN_RE.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", raw)
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    return json.loads(cleaned) if cleaned.strip() else {}


def _iso_to_ms(ts: str) -> int:
    if not ts or not ts.strip():
        return 0
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def _uri_to_realpath(uri: str) -> str | None:
    if not uri.startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(uri)
    raw_path = urllib.parse.unquote(parsed.path)
    if not raw_path:
        return None
    try:
        return canonical_path(raw_path)
    except OSError:
        return raw_path


def _gemini_dir() -> Path:
    return Path.home() / ".gemini"


def _default_app_data_dir() -> Path:
    return _gemini_dir() / "antigravity-cli"


def _guard_sandbox_read(path: Path) -> None:
    """Raise ERR_SANDBOX_HOST_REQUIRED (Exit 2) if host DB/conversation dir is EPERM/EACCES blocked."""
    try:
        if path.is_dir():
            os.listdir(path)
        else:
            with path.open("rb") as fh:
                fh.read(1)
    except PermissionError as exc:
        raise PortSessionError(
            "ERR_SANDBOX_HOST_REQUIRED",
            f"Host access required to read Antigravity state at '{path}': {exc}",
            ExitCode.PREFLIGHT_BLOCKED,
        ) from exc
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            raise PortSessionError(
                "ERR_SANDBOX_HOST_REQUIRED",
                f"Host access required to read Antigravity state at '{path}': {exc}",
                ExitCode.PREFLIGHT_BLOCKED,
            ) from exc


def _candidate_summary_dbs() -> list[Path]:
    gdir = _gemini_dir()
    cands = [
        gdir / "config" / "conversation_summaries.db",
        gdir / "antigravity-cli" / "conversation_summaries.db",
        gdir / "antigravity-cli" / "conversations" / "conversation_summaries.db",
        gdir / "conversation_summaries.db",
    ]
    found: list[Path] = []
    seen: set[str] = set()
    for cand in cands:
        if os.path.lexists(cand):
            _guard_sandbox_read(cand)
            if cand.is_file():
                rp = canonical_path(cand)
                if rp not in seen:
                    seen.add(rp)
                    found.append(cand)
    conv_dir = gdir / "antigravity-cli" / "conversations"
    if os.path.lexists(conv_dir):
        _guard_sandbox_read(conv_dir)
    return found


def _read_summary_rows() -> tuple[list[dict[str, Any]], Path | None]:
    dbs = _candidate_summary_dbs()
    if not dbs:
        return [], None
    primary_db = dbs[0]
    rows_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for db_p in dbs:
        try:
            mem = sqlite_ro_backup(db_p)
        except sqlite3.OperationalError as exc:
            if "unable to open" in str(exc).lower() or "permission" in str(exc).lower():
                raise PortSessionError(
                    "ERR_SANDBOX_HOST_REQUIRED",
                    f"Cannot open '{db_p}' from sandboxed process: {exc}",
                    ExitCode.PREFLIGHT_BLOCKED,
                ) from exc
            continue
        try:
            mem.row_factory = sqlite3.Row
            cur = mem.execute(
                "SELECT * FROM conversation_summaries "
                "WHERE COALESCE(parent_conversation_id, '') = '' AND COALESCE(killed, 0) = 0 "
                "ORDER BY last_modified_time DESC"
            )
            for r in cur.fetchall():
                d = dict(r)
                cid = str(d.get("conversation_id") or "")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    rows_out.append(d)
        except sqlite3.Error:
            pass
        finally:
            mem.close()
    return rows_out, primary_db


def _is_cli_app_data_dir(app_data_str: str) -> bool:
    norm = app_data_str.rstrip("/\\")
    return Path(norm).name == "antigravity-cli" or norm.endswith("/antigravity-cli")


def _resolve_app_data_path(app_data_str: str) -> Path:
    raw = app_data_str.strip()
    if not raw:
        return _default_app_data_dir()
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (_gemini_dir() / p)


def _is_agy_status_active(status_val: Any) -> bool:
    st = str(status_val or "").strip().upper()
    return st in {
        "RUNNING",
        "BUSY",
        "CANCELING",
        "CASCADE_RUN_STATUS_RUNNING",
        "CASCADE_RUN_STATUS_BUSY",
        "CASCADE_RUN_STATUS_CANCELING",
    }


def _encode_summary_row_json(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, (bytes, bytearray, memoryview)):
            out[k] = {"__ps_bytes_b64__": base64.b64encode(bytes(v)).decode("ascii")}
        else:
            out[k] = v
    return out


def _decode_summary_row_json(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, dict) and set(v.keys()) == {"__ps_bytes_b64__"} and isinstance(v["__ps_bytes_b64__"], str):
            out[k] = base64.b64decode(v["__ps_bytes_b64__"].encode("ascii"))
        else:
            out[k] = v
    return out


def _call_ls_rpc(
    method: str,
    payload: dict[str, Any],
    socket_factory: Callable[[str, int, float], socket.socket] | None = None,
) -> dict[str, Any] | None:
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        return None
    base = ls_addr if ls_addr.startswith(("http://", "https://")) else f"http://{ls_addr}"
    parsed = urllib.parse.urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = f"{parsed.path.rstrip('/')}/product.v1.ConversationService/{method}"
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body_bytes)),
        "Connect-Protocol-Version": "1",
        "Connection": "close",
        "x-antigravity-csrf-token": csrf,
    }
    conn: http.client.HTTPConnection | None = None
    try:
        conn = (
            http.client.HTTPSConnection(host, port, timeout=1.5)
            if parsed.scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=1.5)
        )
        if socket_factory is not None:
            conn.sock = socket_factory(host, port, 1.5)
        conn.request("POST", path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if resp.status != 200:
            return None
        return json.loads(raw) if raw else {}
    except (OSError, http.client.HTTPException, TimeoutError, json.JSONDecodeError):
        return None
    finally:
        if conn is not None:
            conn.close()


_ABS_CMD_PATH_RE = re.compile(r"(?:(?<=\s)|(?<=^)|(?<=['\"=]))(/[^\s'\"`;|&()]+)")


def _has_lsof_writer(path: Path) -> bool:
    if not os.path.lexists(path):
        return False
    lsof_bin = shutil.which("lsof") or "/usr/sbin/lsof"
    if not os.path.exists(lsof_bin):
        return False
    try:
        proc = subprocess.run(
            [lsof_bin, "-w", "-n", "-P", "-F", "pfan", str(path)],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0 or not proc.stdout:
        return False
    my_pid = os.getpid()
    cur_pid: int | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("p"):
            try:
                cur_pid = int(line[1:])
            except ValueError:
                cur_pid = None
        elif line.startswith("a") and cur_pid is not None and cur_pid != my_pid:
            if line[1:] in ("w", "u"):
                return True
    return False


def _infer_cwd_from_transcript(log_path: Path, target_cwd: str | None) -> str | None:
    if not log_path.is_file():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    first_valid_dir: str | None = None
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        for tc in rec.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            args = tc.get("args") or tc.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            if not isinstance(args, dict):
                continue
            raw_cands: list[str] = []
            for key in ("Path", "DirectoryPath", "TargetFile", "SearchPath", "cwd"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    raw_cands.append(val.strip().strip('"'))
            cmd_line = args.get("CommandLine")
            if isinstance(cmd_line, str) and cmd_line.strip():
                for m_p in _ABS_CMD_PATH_RE.finditer(cmd_line):
                    raw_cands.append(m_p.group(1))

            for cand_val in raw_cands:
                if not os.path.isabs(cand_val):
                    continue
                try:
                    rp = canonical_path(cand_val)
                except OSError:
                    rp = cand_val
                if target_cwd and (rp == target_cwd or rp.startswith(target_cwd + os.sep)):
                    return target_cwd
                if first_valid_dir is None:
                    probe = Path(rp)
                    if probe.is_file():
                        probe = probe.parent
                    if probe.is_dir():
                        first_valid_dir = resolve_git_roots(str(probe)).worktree_root
    return None if target_cwd else first_valid_dir


def _parse_agy_task_md(md_text: str) -> list[TaskChecklistItem]:
    items: list[TaskChecklistItem] = []
    for line in md_text.splitlines():
        m = _TASK_LINE_RE.match(line)
        if not m:
            continue
        marker, raw_subj = m.group(1), m.group(2).strip()
        blocked: list[str] = []
        m_blk = _BLOCKED_BY_RE.search(raw_subj)
        if m_blk:
            blocked = [b.strip() for b in m_blk.group(1).split(",") if b.strip()]
            raw_subj = raw_subj[: m_blk.start()].strip()
        if marker in ("x", "X"):
            st = "completed"
        elif marker in ("/", "-"):
            st = "in_progress"
        else:
            st = "pending"
        items.append(
            TaskChecklistItem(
                item_id=str(len(items) + 1),
                subject=raw_subj,
                status=st,
                blocked_by=blocked,
            )
        )
    return items


def _parse_agy_tool_args(raw_args: Any, is_truncated: bool) -> dict[str, Any]:
    if isinstance(raw_args, str):
        try:
            loaded = json.loads(raw_args)
            return loaded if isinstance(loaded, dict) else {"_value": loaded}
        except json.JSONDecodeError:
            return {"_truncated_raw": raw_args}
    if not isinstance(raw_args, dict):
        return {}
    if not is_truncated:
        return dict(raw_args)
    out: dict[str, Any] = {}
    for k, v in raw_args.items():
        if isinstance(v, str):
            try:
                out[k] = json.loads(v)
            except json.JSONDecodeError:
                out[k] = {"_truncated_raw": v}
        else:
            out[k] = v
    return out


class AgyAdapter:
    """Concrete VendorAdapter for Google Antigravity CLI (`agy` v1.5.29)."""

    vendor: VendorId = "agy"

    def __init__(
        self,
        socket_factory: Callable[[str, int, float], socket.socket] | None = None,
    ) -> None:
        self._socket_factory = socket_factory

    def detect_cli_version(self) -> str | None:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            return None
        try:
            proc = subprocess.run(
                [agy_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        combined = f"{proc.stdout}\n{proc.stderr}"
        m = _SEMVER_RE.search(combined)
        return m.group(1) if m else None

    def _find_transcript_log(self, brain_dir: Path) -> tuple[Path | None, bool]:
        logs_dir = brain_dir / ".system_generated" / "logs"
        full_p = logs_dir / "transcript_full.jsonl"
        if full_p.is_file():
            return full_p, False
        trunc_p = logs_dir / "transcript.jsonl"
        if trunc_p.is_file():
            return trunc_p, True
        return None, False

    def _resolve_session_ref(
        self, session_ref: str, backup_dir: Path | None = None
    ) -> tuple[str, Path, dict[str, Any] | None]:
        ref = session_ref.strip()
        if backup_dir is not None and (backup_dir / "brain" / ref).is_dir():
            sum_row: dict[str, Any] | None = None
            sum_f = backup_dir / "conversation_summary.json"
            if sum_f.is_file():
                try:
                    raw_sr = json.loads(sum_f.read_text(encoding="utf-8"))
                    sum_row = _decode_summary_row_json(raw_sr) if isinstance(raw_sr, dict) else None
                except (OSError, json.JSONDecodeError, ValueError):
                    sum_row = None
            app_resolved = (
                _resolve_app_data_path(str(sum_row["app_data_dir"]))
                if isinstance(sum_row, dict) and sum_row.get("app_data_dir")
                else _default_app_data_dir()
            )
            return ref, app_resolved, sum_row

        rows, _ = _read_summary_rows()
        candidates: dict[str, tuple[Path, dict[str, Any] | None]] = {}
        for r in rows:
            app_d_str = str(r.get("app_data_dir") or "")
            if not _is_cli_app_data_dir(app_d_str):
                continue
            cid = str(r.get("conversation_id") or "")
            if cid:
                candidates[cid] = (_resolve_app_data_path(app_d_str), r)

        def_app = _default_app_data_dir()
        brain_base = def_app / "brain"
        if brain_base.is_dir():
            for child in sorted(brain_base.iterdir(), key=lambda p: p.name):
                if child.is_dir() and child.name not in candidates:
                    log_p, _ = self._find_transcript_log(child)
                    if log_p is not None or (def_app / "conversations" / f"{child.name}.db").is_file():
                        candidates[child.name] = (def_app, None)

        if ref in candidates:
            app_p, r_obj = candidates[ref]
            return ref, app_p, r_obj

        matches = [cid for cid in sorted(candidates) if cid.startswith(ref)]
        if len(matches) > 1:
            raise PortSessionError(
                "ERR_AMBIGUOUS_SESSION_PREFIX",
                f"Ambiguous Antigravity session prefix '{ref}' matched {len(matches)} sessions: {', '.join(matches[:5])}",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        if len(matches) == 1:
            cid = matches[0]
            app_p, r_obj = candidates[cid]
            return cid, app_p, r_obj

        raise PortSessionError(
            "ERR_SESSION_NOT_FOUND",
            f"Antigravity session '{ref}' not found.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    def discover_sessions(
        self, cwd_realpath: str | None, include_all: bool = False, include_exec: bool = False
    ) -> list[SessionSummary]:
        del include_exec
        real_cwd = canonical_path(cwd_realpath) if cwd_realpath else None
        rows, primary_db = _read_summary_rows()
        results: list[SessionSummary] = []
        seen_ids: set[str] = set()

        for r in rows:
            app_str = str(r.get("app_data_dir") or "")
            if not _is_cli_app_data_dir(app_str):
                continue
            cid = str(r.get("conversation_id") or "")
            if not cid or cid in seen_ids:
                continue
            app_p = _resolve_app_data_path(app_str)
            brain_dir = app_p / "brain" / cid
            log_p, _ = self._find_transcript_log(brain_dir)
            conv_db = app_p / "conversations" / f"{cid}.db"
            if log_p is None and not conv_db.is_file():
                continue

            raw_uris = r.get("workspace_uris")
            try:
                uris = json.loads(raw_uris) if isinstance(raw_uris, str) else (raw_uris or [])
            except json.JSONDecodeError:
                uris = []
            ws_paths = [p for u in uris if isinstance(u, str) for p in [_uri_to_realpath(u)] if p]

            matched_cwd = ""
            if ws_paths:
                if include_all or real_cwd is None:
                    matched_cwd = ws_paths[0]
                else:
                    for wp in ws_paths:
                        if real_cwd == wp or real_cwd.startswith(wp + os.sep):
                            matched_cwd = real_cwd if real_cwd == wp else wp
                            break
                    if not matched_cwd:
                        continue
            else:
                inferred = _infer_cwd_from_transcript(log_p, None if include_all else real_cwd) if log_p else None
                if not include_all and real_cwd is not None and inferred is None:
                    continue
                matched_cwd = inferred or (real_cwd or "")

            seen_ids.add(cid)
            upd_ms = _iso_to_ms(str(r.get("last_modified_time") or ""))
            row_live: LivenessStatus = (
                "LIVE_FOREGROUND"
                if (_is_agy_status_active(r.get("status")) or int(r.get("not_fully_idle") or 0) != 0)
                else "IDLE"
            )
            results.append(
                SessionSummary(
                    vendor="agy",
                    session_id=cid,
                    cwd_realpath=matched_cwd,
                    ledger_path=str(log_p or conv_db),
                    title=str(r.get("title") or ""),
                    preview=str(r.get("preview") or ""),
                    updated_at_ms=upd_ms,
                    liveness=row_live,
                )
            )

        if primary_db is None:
            def_app = _default_app_data_dir()
            brain_base = def_app / "brain"
            if brain_base.is_dir():
                for child in sorted(brain_base.iterdir(), key=lambda p: p.name):
                    if not child.is_dir() or child.name in seen_ids:
                        continue
                    log_p, _ = self._find_transcript_log(child)
                    if log_p is None:
                        continue
                    inferred = _infer_cwd_from_transcript(log_p, None if include_all else real_cwd)
                    if not include_all and real_cwd is not None and inferred is None:
                        continue
                    seen_ids.add(child.name)
                    mtime_ms = int(log_p.stat().st_mtime * 1000)
                    results.append(
                        SessionSummary(
                            vendor="agy",
                            session_id=child.name,
                            cwd_realpath=inferred or (real_cwd or ""),
                            ledger_path=str(log_p),
                            title=child.name[:8],
                            updated_at_ms=mtime_ms,
                        )
                    )

        results.sort(key=lambda s: s.updated_at_ms, reverse=True)
        return results

    def check_liveness(self, session_id: str, ledger_path: str | None = None) -> LivenessReport:
        del ledger_path
        now = time.time()
        try:
            conv_id, app_data, summary_row = self._resolve_session_ref(session_id)
        except PortSessionError:
            conv_id = session_id.strip()
            app_data = _default_app_data_dir()
            summary_row = None

        signals: list[str] = []
        has_bg = False
        fg_live = False
        wal_recent = False

        ls_resp = _call_ls_rpc("GetConversation", {"conversationId": conv_id}, self._socket_factory)
        if isinstance(ls_resp, dict):
            state_obj = ls_resp.get("state") if isinstance(ls_resp.get("state"), dict) else ls_resp
            run_state = str((state_obj or {}).get("runState") or "")
            if run_state and run_state not in ("RUN_STATE_IDLE", "IDLE"):
                fg_live = True
                signals.append(f"ls:runState={run_state}")

        if summary_row is not None:
            db_status = str(summary_row.get("status") or "").upper()
            not_idle = int(summary_row.get("not_fully_idle") or 0)
            if _is_agy_status_active(db_status) or not_idle != 0:
                fg_live = True
                signals.append(f"db:status={db_status},not_fully_idle={not_idle}")

        conv_db_p = app_data / "conversations" / f"{conv_id}.db"
        if not fg_live and conv_db_p.is_file() and _has_lsof_writer(conv_db_p):
            fg_live = True
            signals.append(f"lsof:{conv_db_p.name}")

        brain_dir = app_data / "brain" / conv_id
        tasks_dir = brain_dir / ".system_generated" / "tasks"
        if tasks_dir.is_dir():
            for tfile in sorted(tasks_dir.glob("task-*")):
                try:
                    if tfile.is_file() and ((now - tfile.stat().st_mtime) < 5.0 or _has_lsof_writer(tfile)):
                        has_bg = True
                        signals.append(f"task_log:{tfile.name}")
                except OSError:
                    continue

        log_p, _ = self._find_transcript_log(brain_dir)
        if log_p is not None and log_p.is_file():
            try:
                if (now - log_p.stat().st_mtime) < 3.0:
                    wal_recent = True
                    signals.append(f"transcript_mtime:{log_p.name}")
            except OSError:
                pass
            try:
                raw_lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                raw_lines = []
            open_tasks: set[str] = set()
            for idx_ln, ln in enumerate(raw_lines):
                s = ln.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except json.JSONDecodeError:
                    if idx_ln == len(raw_lines) - 1:
                        wal_recent = True
                        signals.append("transcript:incomplete_trailing_json")
                    continue
                if not isinstance(rec, dict):
                    continue
                st_type = str(rec.get("type") or "")
                st_status = str(rec.get("status") or "")
                content = str(rec.get("content") or "")
                if st_type == "GENERIC" and st_status == "RUNNING":
                    m_tid = _BG_TASK_ID_RE.search(content)
                    tid = m_tid.group(1) if m_tid else f"{conv_id}/task-{rec.get('step_index', idx_ln)}"
                    open_tasks.add(tid)
                elif st_type == "SYSTEM_MESSAGE":
                    for m_snd in _SYS_SENDER_RE.finditer(content):
                        open_tasks.discard(m_snd.group(1))
            if open_tasks:
                has_bg = True
                signals.append(f"transcript:open_tasks={','.join(sorted(open_tasks))}")

        wal_file = app_data / "conversations" / f"{conv_id}.db-wal"
        try:
            if wal_file.is_file():
                st_wal = wal_file.stat()
                if st_wal.st_size > 0 and (now - st_wal.st_mtime) < 5.0:
                    wal_recent = True
                    signals.append(f"wal:{wal_file.name}")
        except OSError:
            pass

        if fg_live:
            status: LivenessStatus = "LIVE_FOREGROUND"
        elif has_bg:
            status = "LIVE_BACKGROUND_TASK"
        elif wal_recent:
            status = "RECENT_WRITE_LOCK"
        else:
            status = "IDLE"
        return LivenessReport(status=status, signals=signals, has_background_tasks=has_bg)

    def backup_source(self, session_id: str, backup_dir: Path, allow_active: bool = False) -> dict[str, Any]:
        conv_id, app_data, summary_row = self._resolve_session_ref(session_id)
        if not allow_active:
            rep = self.check_liveness(conv_id)
            if rep.status != "IDLE":
                raise PortSessionError(
                    "ERR_SOURCE_SESSION_ACTIVE",
                    f"Antigravity session '{conv_id}' is active ({rep.status}: {', '.join(rep.signals)}). "
                    "Exit the session or pass --allow-active.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )

        ensure_dir_0700(backup_dir)
        files_manifest: dict[str, str] = {}

        conv_db = app_data / "conversations" / f"{conv_id}.db"
        if conv_db.is_file():
            _guard_sandbox_read(conv_db)
            bak_conv_dir = ensure_dir_0700(backup_dir / "conversations")
            bak_db = bak_conv_dir / f"{conv_id}.db"
            if bak_db.exists():
                bak_db.unlink()
            mem_conn = sqlite_ro_backup(conv_db)
            try:
                dst_conn = sqlite3.connect(str(bak_db))
                try:
                    mem_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                mem_conn.close()
            os.chmod(bak_db, 0o600)
            files_manifest[f"conversations/{conv_id}.db"] = _sha256_bytes(bak_db.read_bytes())

        src_brain = app_data / "brain" / conv_id
        if src_brain.is_dir():
            dst_brain = backup_dir / "brain" / conv_id
            ensure_dir_0700(dst_brain.parent)
            shutil.copytree(src_brain, dst_brain, symlinks=False, dirs_exist_ok=True)
            os.chmod(dst_brain, 0o700)
            for root, dnames, fnames in os.walk(dst_brain):
                os.chmod(root, 0o700)
                for dn in dnames:
                    dp = Path(root) / dn
                    if not os.path.islink(dp):
                        os.chmod(dp, 0o700)
                for fn in sorted(fnames):
                    fp = Path(root) / fn
                    os.chmod(fp, 0o600)
                    rel = fp.relative_to(backup_dir).as_posix()
                    files_manifest[rel] = _sha256_bytes(fp.read_bytes())

        src_sum_db: str | None = None
        if summary_row is not None:
            sum_json = json.dumps(_encode_summary_row_json(summary_row), indent=2, sort_keys=True) + "\n"
            files_manifest["conversation_summary.json"] = atomic_write_0600(
                backup_dir / "conversation_summary.json", sum_json
            )
            for db_cand in _candidate_summary_dbs():
                try:
                    mem_c = sqlite_ro_backup(db_cand)
                    try:
                        hit = mem_c.execute(
                            "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1", (conv_id,)
                        ).fetchone()
                        if hit is not None:
                            src_sum_db = str(db_cand)
                            break
                    finally:
                        mem_c.close()
                except sqlite3.Error:
                    continue

        state_doc: dict[str, Any] = {"vendor": "agy", "session_id": conv_id, "files": files_manifest}
        if src_sum_db:
            state_doc["summary_db_path"] = src_sum_db
        atomic_write_0600(backup_dir / "source-state.json", json.dumps(state_doc, indent=2) + "\n")
        return state_doc

    def _dereference_overflow_output(self, content: str, brain_root: Path, step_idx: int) -> str:
        if "output was truncated" not in content.lower():
            return content
        expected_tail = f"{step_idx}/output.txt"
        for m in _OVERFLOW_URI_RE.finditer(content):
            uri = m.group(0).rstrip(".,;)")
            rp = _uri_to_realpath(uri)
            if not rp or "/.system_generated/steps/" not in rp.replace("\\", "/"):
                continue
            rel_tail = rp.replace("\\", "/").split("/.system_generated/steps/", 1)[1]
            if rel_tail != expected_tail:
                continue
            bak_cand = brain_root / ".system_generated" / "steps" / rel_tail
            for cand in (bak_cand, Path(rp)):
                if cand.is_file():
                    try:
                        return cand.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        pass
        return content

    def read_session(
        self, session_id: str, backup_dir: Path | None = None, allow_active: bool = False
    ) -> tuple[SessionIR, list[DiagnosticWarning]]:
        conv_id, app_data, summary_row = self._resolve_session_ref(session_id, backup_dir)
        warnings: list[DiagnosticWarning] = []

        already_backed_up = backup_dir is not None and (backup_dir / "source-state.json").is_file()
        if not already_backed_up:
            rep = self.check_liveness(conv_id)
            if rep.status != "IDLE":
                if not allow_active:
                    raise PortSessionError(
                        "ERR_SOURCE_SESSION_ACTIVE",
                        f"Antigravity session '{conv_id}' is active ({rep.status}: {', '.join(rep.signals)}). "
                        "Exit or finish the active session in agy, or pass --allow-active.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT",
                        severity="warning",
                        message=f"Snapshotting active Antigravity session '{conv_id}' ({rep.status}) via --allow-active.",
                        item_ref=conv_id,
                    )
                )
                if rep.has_background_tasks:
                    warnings.append(
                        DiagnosticWarning(
                            code="WARN_ORPHAN_BACKGROUND_TASK",
                            severity="warning",
                            message=f"Active background task(s) in session '{conv_id}' remain in source harness.",
                            item_ref=conv_id,
                        )
                    )
            if backup_dir is not None:
                self.backup_source(conv_id, backup_dir, allow_active=allow_active)

        brain_root = (backup_dir / "brain" / conv_id) if backup_dir is not None else (app_data / "brain" / conv_id)
        if backup_dir is not None and summary_row is None and (backup_dir / "conversation_summary.json").is_file():
            try:
                raw_sr2 = json.loads((backup_dir / "conversation_summary.json").read_text(encoding="utf-8"))
                summary_row = _decode_summary_row_json(raw_sr2) if isinstance(raw_sr2, dict) else None
            except (OSError, json.JSONDecodeError, ValueError):
                summary_row = None

        log_p, is_trunc_log = self._find_transcript_log(brain_root)
        if is_trunc_log:
            warnings.append(
                DiagnosticWarning(
                    code="WARN_SOURCE_TRANSCRIPT_TRUNCATED",
                    severity="warning",
                    message="Fell back to truncated transcript.jsonl because transcript_full.jsonl was absent.",
                    item_ref=conv_id,
                )
            )

        raw_steps: list[dict[str, Any]] = []
        dropped_events = 0
        if log_p is not None and log_p.is_file():
            lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines()
            for idx_ln, ln in enumerate(lines):
                s = ln.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    dropped_events += 1
                    continue
                if isinstance(obj, dict):
                    obj.setdefault("_seq", idx_ln)
                    raw_steps.append(obj)
            raw_steps.sort(key=lambda r: (int(r.get("step_index", r["_seq"])), int(r["_seq"])))
        else:
            conv_db = (
                (backup_dir / "conversations" / f"{conv_id}.db")
                if backup_dir is not None
                else (app_data / "conversations" / f"{conv_id}.db")
            )
            if conv_db.is_file():
                _guard_sandbox_read(conv_db)
                mem = sqlite_ro_backup(conv_db)
                try:
                    for idx_r, (payload_s,) in enumerate(
                        mem.execute("SELECT payload FROM steps ORDER BY idx").fetchall()
                    ):
                        if isinstance(payload_s, str) and payload_s.strip().startswith("{"):
                            try:
                                obj = json.loads(payload_s)
                                if isinstance(obj, dict):
                                    obj.setdefault("_seq", idx_r)
                                    raw_steps.append(obj)
                            except json.JSONDecodeError:
                                pass
                except sqlite3.Error:
                    pass
                finally:
                    mem.close()

        return self._build_session_ir(
            conv_id, app_data, brain_root, summary_row, log_p, is_trunc_log, raw_steps, dropped_events, warnings
        )

    def _build_session_ir(
        self,
        conv_id: str,
        app_data: Path,
        brain_root: Path,
        summary_row: dict[str, Any] | None,
        log_p: Path | None,
        is_trunc_log: bool,
        raw_steps: list[dict[str, Any]],
        dropped_events: int,
        warnings: list[DiagnosticWarning],
    ) -> tuple[SessionIR, list[DiagnosticWarning]]:
        del app_data
        turns: list[IRTurn] = []
        pending_pairs: list[IRToolPair] = []
        source_model: str | None = None
        source_effort: str | None = None
        spawned_bg: set[str] = set()
        completed_bg: set[str] = set()
        warned_dangling = False
        warned_cleared = False

        def _close_dangling() -> None:
            nonlocal pending_pairs, warned_dangling
            if not pending_pairs:
                return
            for pair in pending_pairs:
                pair.status = "interrupted_repaired"
                pair.output_text = "[Ported session: tool execution was interrupted/in-progress at port time]"
            pending_pairs = []
            if not warned_dangling:
                warned_dangling = True
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_DANGLING_TOOL_REPAIRED",
                        severity="warning",
                        message=f"Repaired unpaired in-flight tool call(s) in session '{conv_id}'.",
                        item_ref=conv_id,
                    )
                )

        for step_rec in raw_steps:
            st_type = str(step_rec.get("type") or "")
            st_status = str(step_rec.get("status") or "DONE").upper()
            ts = str(step_rec.get("created_at") or "1970-01-01T00:00:00Z")
            raw_content = str(step_rec.get("content") or "")
            step_idx = int(step_rec.get("step_index", 0))

            if st_type == "USER_INPUT":
                _close_dangling()
                m_req = _USER_REQ_RE.search(raw_content)
                user_txt = m_req.group(1).strip() if m_req else _WRAPPER_STRIP_RE.sub("", raw_content).strip()
                turns.append(
                    IRTurn(turn_index=len(turns), timestamp=ts, user_kind="human", user_text=user_txt, steps=[])
                )
            elif st_type == "SYSTEM_MESSAGE":
                _close_dangling()
                for m_snd in _SYS_SENDER_RE.finditer(raw_content):
                    completed_bg.add(m_snd.group(1))
                m_sys = _SYS_MSG_RE.search(raw_content)
                sys_txt = m_sys.group(1).strip() if m_sys else raw_content.strip()
                turns.append(
                    IRTurn(
                        turn_index=len(turns),
                        timestamp=ts,
                        user_kind="system_notification",
                        user_text=sys_txt,
                        steps=[],
                    )
                )
            elif st_type == "PLANNER_RESPONSE":
                _close_dangling()
                if not turns:
                    turns.append(
                        IRTurn(
                            turn_index=0,
                            timestamp=ts,
                            user_kind="human",
                            user_text="[Ported session]",
                            steps=[],
                        )
                    )
                if isinstance(step_rec.get("model"), str) and step_rec["model"].strip():
                    source_model = step_rec["model"].strip()
                if isinstance(step_rec.get("effort"), str) and step_rec["effort"].strip():
                    source_effort = step_rec["effort"].strip()

                thoughts: list[str] = []
                for th_k in ("thinking", "thought"):
                    th_v = step_rec.get(th_k)
                    if isinstance(th_v, str) and th_v.strip() and th_v.strip() not in thoughts:
                        thoughts.append(th_v.strip())

                trunc_fields = step_rec.get("truncated_fields") or []
                tc_trunc = is_trunc_log or ("tool_calls" in trunc_fields)
                step_pairs: list[IRToolPair] = []
                for tc_i, tc in enumerate(step_rec.get("tool_calls") or []):
                    if not isinstance(tc, dict):
                        continue
                    t_name = str(tc.get("name") or "tool")
                    raw_a = tc["args"] if "args" in tc else tc.get("arguments", {})
                    parsed_a = _parse_agy_tool_args(raw_a, tc_trunc)
                    cid_str = str(tc.get("id") or f"call_{step_idx}_{tc_i}")
                    step_pairs.append(IRToolPair(call_id=cid_str, tool_name=t_name, arguments=parsed_a))

                assistant_step = IRAssistantStep(
                    thinking=thoughts,
                    text=raw_content,
                    tool_pairs=step_pairs,
                )
                turns[-1].steps.append(assistant_step)
                pending_pairs = list(step_pairs)
            elif st_type == "GENERIC":
                if not pending_pairs:
                    dropped_events += 1
                    warnings.append(
                        DiagnosticWarning(
                            code="WARN_ORPHAN_TOOL_OUTPUT_DROPPED",
                            severity="warning",
                            message=f"Dropped unmatched GENERIC step {step_idx}.",
                            item_ref=conv_id,
                        )
                    )
                    continue
                pair = pending_pairs.pop(0)
                resolved_txt = self._dereference_overflow_output(raw_content, brain_root, step_idx)
                if st_status == "RUNNING":
                    pair.status = "running_detached"
                    m_tid = _BG_TASK_ID_RE.search(raw_content)
                    tid = m_tid.group(1) if m_tid else f"{conv_id}/task-{step_idx}"
                    spawned_bg.add(tid)
                    pair.output_text = (
                        resolved_txt
                        or f"[Ported session: background task {pair.call_id} spawned; status=RUNNING at step time]"
                    )
                elif st_status == "ERROR":
                    pair.status = "error"
                    pair.output_text = resolved_txt
                elif st_status == "CLEARED":
                    pair.status = "cleared"
                    pair.output_text = (
                        resolved_txt or "[Ported session: historical tool output cleared by source harness]"
                    )
                    if not warned_cleared:
                        warned_cleared = True
                        warnings.append(
                            DiagnosticWarning(
                                code="WARN_CLEARED_TOOL_OUTPUT",
                                severity="warning",
                                message="One or more historical tool outputs were evicted (CLEARED) by Antigravity.",
                                item_ref=conv_id,
                            )
                        )
                else:
                    pair.status = "ok"
                    pair.output_text = resolved_txt

        _close_dangling()
        if (spawned_bg - completed_bg) and not any(w.code == "WARN_ORPHAN_BACKGROUND_TASK" for w in warnings):
            warnings.append(
                DiagnosticWarning(
                    code="WARN_ORPHAN_BACKGROUND_TASK",
                    severity="warning",
                    message=f"Background task(s) {', '.join(sorted(spawned_bg - completed_bg))} remained open at port time.",
                    item_ref=conv_id,
                )
            )

        src_cwd = ""
        title = ""
        if summary_row is not None:
            title = str(summary_row.get("title") or "")
            raw_uris = summary_row.get("workspace_uris")
            try:
                u_list = json.loads(raw_uris) if isinstance(raw_uris, str) else (raw_uris or [])
            except json.JSONDecodeError:
                u_list = []
            for u in u_list:
                if isinstance(u, str):
                    rp = _uri_to_realpath(u)
                    if rp:
                        src_cwd = rp
                        break
        if not src_cwd and log_p is not None:
            src_cwd = _infer_cwd_from_transcript(log_p, None) or ""
        if not src_cwd:
            src_cwd = canonical_path(os.getcwd())

        tasks_p = brain_root / "task.md"
        tasks = _parse_agy_task_md(tasks_p.read_text(encoding="utf-8")) if tasks_p.is_file() else []
        plan_p = brain_root / "implementation_plan.md"
        plan_md = plan_p.read_text(encoding="utf-8") if plan_p.is_file() else None

        cli_ver = self.detect_cli_version() or "1.5.29"
        return (
            SessionIR(
                source_vendor="agy",
                source_cli_version=cli_ver,
                session_id=conv_id,
                source_cwd_realpath=src_cwd,
                title=title,
                source_model=source_model,
                source_effort=source_effort,
                plan_markdown=plan_md,
                dropped_events=dropped_events,
                tasks=tasks,
                turns=turns,
            ),
            warnings,
        )

    @staticmethod
    def _parse_agy_mcp_servers(
        doc: Any, scope: Literal["workspace", "local_project", "global_user"], plugin_root_dir: str | None = None
    ) -> list[MCPServerItem]:
        if not isinstance(doc, dict):
            return []
        servers_obj = doc.get("mcpServers") if isinstance(doc.get("mcpServers"), dict) else {}
        out: list[MCPServerItem] = []
        for srv_name, cfg in servers_obj.items():
            if not isinstance(cfg, dict) or not str(srv_name).strip():
                continue
            raw_json = json.dumps(cfg, sort_keys=True)
            sha = _sha256_str(raw_json)
            url = str(cfg["url"]).strip() if isinstance(cfg.get("url"), str) and cfg["url"].strip() else None
            cmd = str(cfg["command"]).strip() if isinstance(cfg.get("command"), str) and cfg["command"].strip() else None
            if url:
                low_u = url.lower()
                if low_u.startswith(("ws://", "wss://")) or cfg.get("type") == "ws":
                    transport = "ws"
                elif cfg.get("type") == "sse" or low_u.rstrip("/").endswith("/sse"):
                    transport = "sse"
                else:
                    transport = "http"
            else:
                transport = "stdio"
            args = [str(a) for a in (cfg.get("args") or [])] if isinstance(cfg.get("args"), list) else []
            env = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} if isinstance(cfg.get("env"), dict) else {}
            hdrs = (
                {str(k): str(v) for k, v in (cfg.get("headers") or {}).items()}
                if isinstance(cfg.get("headers"), dict)
                else {}
            )
            cwd_val = str(cfg["cwd"]).strip() if isinstance(cfg.get("cwd"), str) and cfg["cwd"].strip() else None
            out.append(
                MCPServerItem(
                    name=str(srv_name).strip(),
                    scope=scope,
                    transport=transport,  # type: ignore[arg-type]
                    sha256=sha,
                    command=cmd,
                    args=args,
                    url=url,
                    env=env,
                    headers=hdrs,
                    cwd=cwd_val,
                    plugin_root_dir=plugin_root_dir,
                )
            )
        return out

    @staticmethod
    def _parse_agy_hooks_doc(
        doc: Any, orig_hook_dir_rel: str, plugin_root_dir: str | None = None
    ) -> list[HookItem]:
        if not isinstance(doc, dict):
            return []
        hooks_out: list[HookItem] = []
        for grp_name, grp_val in doc.items():
            if str(grp_name).startswith("ps-") or not isinstance(grp_val, dict):
                continue
            if grp_val.get("enabled") is False:
                continue
            for ev_key, ev_entries in grp_val.items():
                if ev_key == "enabled" or not isinstance(ev_entries, list):
                    continue
                for entry in ev_entries:
                    if not isinstance(entry, dict):
                        continue
                    if isinstance(entry.get("hooks"), list):
                        matcher = str(entry.get("matcher") or "")
                        sub_hooks = [h for h in entry["hooks"] if isinstance(h, dict)]
                    else:
                        matcher = str(entry.get("matcher") or "")
                        sub_hooks = [entry]
                    for h_obj in sub_hooks:
                        h_type = str(h_obj.get("type") or "command")
                        cmd = str(h_obj.get("command") or "")
                        if h_type == "command" and not cmd:
                            continue
                        timeout_val = int(h_obj.get("timeout") or h_obj.get("timeoutSec") or 30)
                        sha = _sha256_str(json.dumps({"event": ev_key, "matcher": matcher, **h_obj}, sort_keys=True))
                        hooks_out.append(
                            HookItem(
                                event=str(ev_key),
                                handler_type="command",
                                matcher=matcher,
                                command=cmd,
                                timeout_sec=timeout_val,
                                orig_hook_dir_rel=orig_hook_dir_rel,
                                plugin_root_dir=plugin_root_dir,
                                sha256=sha,
                            )
                        )
        return hooks_out

    @staticmethod
    def _parse_agy_permissions(settings_path: Path) -> PermissionProfile:
        if not settings_path.is_file():
            return PermissionProfile(tier=1)
        try:
            doc = _parse_jsonc(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return PermissionProfile(tier=1)
        if not isinstance(doc, dict):
            return PermissionProfile(tier=1)

        raw_mode = doc.get("agentMode")
        if raw_mode == "plan":
            tier: SecurityTier = 0
        elif raw_mode in ("", "default"):
            tier = 1
        elif raw_mode in ("accept-edits", "acceptEdits"):
            tier = 2
        elif raw_mode == "auto":
            tier = 3
        else:
            tier = 1

        rules: list[PermissionRule] = []
        perms_obj = doc.get("permissions")
        if isinstance(perms_obj, dict):
            for dec in ("deny", "ask", "allow"):
                entries = perms_obj.get(dec)
                if not isinstance(entries, list):
                    continue
                for raw_r in entries:
                    if not isinstance(raw_r, str):
                        continue
                    m = re.match(r"^([A-Za-z_]+)\(([\s\S]+)\)$", raw_r.strip())
                    if not m:
                        continue
                    verb, inner = m.group(1), m.group(2).strip()
                    if verb == "command":
                        if inner.startswith("regex:"):
                            rules.append(
                                PermissionRule(decision=dec, kind="command", target_expr=inner[6:], is_regex=True)  # type: ignore[arg-type]
                            )
                        else:
                            rules.append(PermissionRule(decision=dec, kind="command", target_expr=inner))  # type: ignore[arg-type]
                    elif verb == "read_file":
                        rules.append(PermissionRule(decision=dec, kind="file_read", target_expr=inner))  # type: ignore[arg-type]
                    elif verb in ("write_file", "edit_file"):
                        rules.append(PermissionRule(decision=dec, kind="file_write", target_expr=inner))  # type: ignore[arg-type]
                    elif verb == "read_url":
                        rules.append(PermissionRule(decision=dec, kind="web_domain", target_expr=inner))  # type: ignore[arg-type]
                    elif verb == "mcp":
                        rules.append(PermissionRule(decision=dec, kind="mcp_tool", target_expr=inner))  # type: ignore[arg-type]

        return PermissionProfile(tier=tier, rules=rules)

    def read_environment(
        self, session_ir: SessionIR, src_roots: GitRoots, opts: PortOptions
    ) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]:
        warnings: list[DiagnosticWarning] = []
        src_wt = Path(canonical_path(src_roots.worktree_root))
        gdir = _gemini_dir()
        try:
            _, app_data, _ = self._resolve_session_ref(session_ir.session_id)
        except PortSessionError:
            app_data = _default_app_data_dir()

        rules: list[RuleItem] = []
        memories: list[MemoryItem] = []
        skills: list[SkillItem] = []
        subagents: list[SubagentItem] = []
        plugins: list[PluginItem] = []
        hooks: list[HookItem] = []
        mcp_servers: list[MCPServerItem] = []

        # 1. Workspace root & subdirectory GEMINI.md / AGENTS.md
        seen_rule_real: set[str] = set()
        for fname in ("GEMINI.md", "AGENTS.md"):
            rp_file = src_wt / fname
            if rp_file.is_file():
                real_f = canonical_path(rp_file)
                if real_f not in seen_rule_real:
                    seen_rule_real.add(real_f)
                    txt = rp_file.read_text(encoding="utf-8", errors="replace")
                    rules.append(
                        RuleItem(
                            logical_name=fname,
                            source_abs_path=real_f,
                            body_markdown=txt,
                            sha256=_sha256_str(txt),
                            source_scope="workspace_root",
                            trigger="always_on",
                        )
                    )

        if src_wt.is_dir():
            for root_s, dnames, fnames in os.walk(src_wt):
                dnames[:] = sorted(d for d in dnames if d not in _SKIP_SCAN_DIRS)
                cur_p = Path(root_s)
                if cur_p == src_wt:
                    continue
                rel_d = cur_p.relative_to(src_wt).as_posix()
                for fn in ("GEMINI.md", "AGENTS.md"):
                    if fn in fnames:
                        fp = cur_p / fn
                        real_f = canonical_path(fp)
                        if real_f not in seen_rule_real:
                            seen_rule_real.add(real_f)
                            txt = fp.read_text(encoding="utf-8", errors="replace")
                            rules.append(
                                RuleItem(
                                    logical_name=f"{rel_d}/{fn}",
                                    source_abs_path=real_f,
                                    rel_dir=rel_d,
                                    body_markdown=txt,
                                    sha256=_sha256_str(txt),
                                    source_scope="workspace_subdir",
                                    trigger="always_on",
                                )
                            )

        # 2. Modular .agents/rules/*.md (strict trigger frontmatter check)
        mod_rules_dir = src_wt / ".agents" / "rules"
        if mod_rules_dir.is_dir():
            for rf in sorted(mod_rules_dir.glob("*.md")):
                if rf.name.startswith("ps-") or not rf.is_file():
                    continue
                raw = rf.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                trig = meta.get("trigger")
                if trig not in ("always_on", "glob", "model_decision", "manual"):
                    continue
                raw_globs = meta.get("globs")
                if isinstance(raw_globs, str):
                    globs_l = [g.strip() for g in raw_globs.split(",") if g.strip()]
                elif isinstance(raw_globs, list):
                    globs_l = [str(g).strip() for g in raw_globs if str(g).strip()]
                else:
                    globs_l = []
                rules.append(
                    RuleItem(
                        logical_name=f".agents/rules/{rf.name}",
                        source_abs_path=canonical_path(rf),
                        body_markdown=body,
                        sha256=_sha256_str(raw),
                        source_scope="modular",
                        trigger=trig,
                        globs=globs_l,
                        description=str(meta.get("description") or ""),
                    )
                )

        # 3. Session brain memories (walkthrough.md + scratch/*) & Global Memory/Rules opt-in
        brain_dir = app_data / "brain" / session_ir.session_id
        wt_md = brain_dir / "walkthrough.md"
        if wt_md.is_file():
            txt = wt_md.read_text(encoding="utf-8", errors="replace")
            if txt.strip():
                memories.append(
                    MemoryItem(
                        logical_name="walkthrough.md",
                        content=txt,
                        sha256=_sha256_str(txt),
                        source_abs_path=str(wt_md),
                        kind="walkthrough",
                        scope="session",
                    )
                )
        scratch_dir = brain_dir / "scratch"
        if scratch_dir.is_dir():
            for root_sc, _, sc_files in os.walk(scratch_dir):
                for sc_fn in sorted(sc_files):
                    sc_p = Path(root_sc) / sc_fn
                    txt = sc_p.read_text(encoding="utf-8", errors="replace")
                    if txt.strip():
                        rel_sc = sc_p.relative_to(brain_dir).as_posix()
                        memories.append(
                            MemoryItem(
                                logical_name=rel_sc,
                                content=txt,
                                sha256=_sha256_str(txt),
                                source_abs_path=str(sc_p),
                                kind="scratch",
                                scope="session",
                            )
                        )

        if opts.include_global_memory != "off":
            for gf in (gdir / "GEMINI.md", gdir / "AGENTS.md", gdir / "config" / "GEMINI.md", gdir / "config" / "AGENTS.md"):
                if not gf.is_file():
                    continue
                gtxt = gf.read_text(encoding="utf-8", errors="replace")
                if "## Gemini Added Memories" in gtxt:
                    before_m, after_m = gtxt.split("## Gemini Added Memories", 1)
                    if before_m.strip():
                        rules.append(
                            RuleItem(
                                logical_name=gf.name,
                                source_abs_path=str(gf),
                                body_markdown=before_m.strip() + "\n",
                                sha256=_sha256_str(before_m),
                                source_scope="global",
                            )
                        )
                    mem_sec = "## Gemini Added Memories" + after_m
                    memories.append(
                        MemoryItem(
                            logical_name=f"{gf.name}#memories",
                            content=mem_sec,
                            sha256=_sha256_str(mem_sec),
                            source_abs_path=str(gf),
                            kind="global",
                            scope="global",
                        )
                    )
                elif gtxt.strip():
                    memories.append(
                        MemoryItem(
                            logical_name=gf.name,
                            content=gtxt,
                            sha256=_sha256_str(gtxt),
                            source_abs_path=str(gf),
                            kind="global",
                            scope="global",
                        )
                    )

        return self._finish_read_environment(
            session_ir, src_roots, src_wt, gdir, app_data, opts, rules, memories, skills, subagents, plugins, hooks, mcp_servers, warnings
        )

    def _scan_agy_skills_dir(self, base_dir: Path, scope: str) -> list[SkillItem]:
        found: list[SkillItem] = []
        if not base_dir.is_dir():
            return found
        for sk_folder in sorted(base_dir.iterdir(), key=lambda p: p.name):
            if not sk_folder.is_dir() or sk_folder.name.startswith("ps-"):
                continue
            sk_md = sk_folder / "SKILL.md"
            if not sk_md.is_file():
                continue
            raw = sk_md.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_frontmatter(raw)
            desc = str(meta.get("description") or "").strip()
            if meta.get("name") != sk_folder.name or not desc:
                continue
            found.append(
                SkillItem(
                    name=sk_folder.name,
                    scope=scope,  # type: ignore[arg-type]
                    source_dir=canonical_path(sk_folder),
                    description=desc,
                    body_markdown=body,
                    sha256=_sha256_str(raw),
                    disable_model_invocation=bool(meta.get("disable-model-invocation", False)),
                    user_invocable=not bool(meta.get("disable-slash-command", False)),
                    extra_frontmatter=meta,
                )
            )
        return found

    def _finish_read_environment(
        self,
        session_ir: SessionIR,
        src_roots: GitRoots,
        src_wt: Path,
        gdir: Path,
        app_data: Path,
        opts: PortOptions,
        rules: list[RuleItem],
        memories: list[MemoryItem],
        skills: list[SkillItem],
        subagents: list[SubagentItem],
        plugins: list[PluginItem],
        hooks: list[HookItem],
        mcp_servers: list[MCPServerItem],
        warnings: list[DiagnosticWarning],
    ) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]:
        skills.extend(self._scan_agy_skills_dir(src_wt / ".agents" / "skills", "workspace"))
        wf_dir = src_wt / ".agents" / "workflows"
        if wf_dir.is_dir():
            for wf in sorted(wf_dir.glob("*.md")):
                raw = wf.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                skills.append(
                    SkillItem(
                        name=wf.stem,
                        scope="workspace",
                        source_dir="",
                        description=str(meta.get("description") or f"Workflow {wf.stem}"),
                        body_markdown=body,
                        sha256=_sha256_str(raw),
                        disable_model_invocation=True,
                        user_invocable=True,
                        is_legacy_command=True,
                    )
                )
        if opts.include_global_skills:
            seen_sk_names = {s.name for s in skills}
            for g_sk_dir in (gdir / "config" / "skills", gdir / "skills", Path.home() / ".agents" / "skills"):
                for g_sk in self._scan_agy_skills_dir(g_sk_dir, "global"):
                    if g_sk.name not in seen_sk_names:
                        seen_sk_names.add(g_sk.name)
                        skills.append(g_sk)

        ag_dir = src_wt / ".agents" / "agents"
        if ag_dir.is_dir():
            for af in sorted(ag_dir.glob("*.md")):
                raw = af.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                tools_v = [str(t) for t in meta["tools"]] if isinstance(meta.get("tools"), list) else None
                subagents.append(
                    SubagentItem(
                        name=str(meta.get("name") or af.stem),
                        scope="workspace",
                        description=str(meta.get("description") or ""),
                        body_markdown=body,
                        sha256=_sha256_str(raw),
                        was_main_agent=bool(meta.get("mainAgent", False)),
                        tools=tools_v,
                        model=str(meta["model"]) if meta.get("model") else None,
                        permission_mode="plan" if meta.get("commandExecutionPolicy") == "sandbox" else None,
                    )
                )

        plugin_scan_roots: list[tuple[Path, Path, Literal["workspace", "global"], tuple[str, ...]]] = [
            (src_wt / ".agents" / "plugins", src_wt, "workspace", ("ps-", "pv-")),
        ]
        if opts.import_user_plugins:
            plugin_scan_roots.append((gdir / "config" / "plugins", gdir / "config", "global", ("ps-", "pv-", "pu-")))

        for plugs_dir, rel_base, p_scope, skip_prefixes in plugin_scan_roots:
            if not plugs_dir.is_dir():
                continue
            for p_dir in sorted(plugs_dir.iterdir(), key=lambda p: p.name):
                if not p_dir.is_dir() or p_dir.name.startswith(skip_prefixes):
                    continue
                pjson_cands = [
                    p_dir / "plugin.json",
                    p_dir / ".antigravity-plugin" / "plugin.json",
                    p_dir / ".gemini-plugin" / "plugin.json",
                ]
                pjson_file = next((c for c in pjson_cands if c.is_file()), None)
                if pjson_file is None:
                    continue
                try:
                    pdoc = _parse_jsonc(pjson_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                plug_name = str((pdoc if isinstance(pdoc, dict) else {}).get("name") or p_dir.name)
                real_pdir = canonical_path(p_dir)
                rel_pdir = p_dir.relative_to(rel_base).as_posix()
                mcp_scope: Literal["workspace", "global_user"] = "global_user" if p_scope == "global" else "workspace"

                p_rules_f = p_dir / "rules" / "AGENTS.md"
                p_rules_md = p_rules_f.read_text(encoding="utf-8", errors="replace") if p_rules_f.is_file() else ""
                p_skills = self._scan_agy_skills_dir(p_dir / "skills", p_scope)

                p_mcps: list[MCPServerItem] = []
                for m_cand in (p_dir / "mcp_config.json", p_dir / "mcp.json"):
                    if m_cand.is_file():
                        try:
                            mdoc = _parse_jsonc(m_cand.read_text(encoding="utf-8"))
                            p_mcps.extend(self._parse_agy_mcp_servers(mdoc, mcp_scope, plugin_root_dir=real_pdir))
                        except (OSError, json.JSONDecodeError):
                            pass
                        break

                p_hooks: list[HookItem] = []
                for h_cand in (p_dir / "hooks.json", p_dir / "hooks" / "hooks.json"):
                    if h_cand.is_file():
                        try:
                            hdoc = _parse_jsonc(h_cand.read_text(encoding="utf-8"))
                            h_rel = h_cand.parent.relative_to(rel_base).as_posix()
                            p_hooks.extend(self._parse_agy_hooks_doc(hdoc, h_rel, plugin_root_dir=real_pdir))
                        except (OSError, json.JSONDecodeError):
                            pass
                        break

                plugins.append(
                    PluginItem(
                        name=plug_name,
                        scope=p_scope,
                        source_dir=real_pdir,
                        rules_markdown=p_rules_md,
                        sha256=_sha256_str(f"{plug_name}:{rel_pdir}:{p_rules_md}"),
                        skills=p_skills,
                        hooks=p_hooks,
                        mcp_servers=p_mcps,
                    )
                )

        ws_hooks_f = src_wt / ".agents" / "hooks.json"
        if ws_hooks_f.is_file():
            try:
                ws_hdoc = _parse_jsonc(ws_hooks_f.read_text(encoding="utf-8"))
                hooks.extend(self._parse_agy_hooks_doc(ws_hdoc, ".agents"))
            except (OSError, json.JSONDecodeError):
                pass

        if opts.include_user_mcp:
            user_mcp_f = gdir / "config" / "mcp_config.json"
            if user_mcp_f.is_file():
                try:
                    umdoc = _parse_jsonc(user_mcp_f.read_text(encoding="utf-8"))
                    mcp_servers.extend(self._parse_agy_mcp_servers(umdoc, "global_user"))
                except (OSError, json.JSONDecodeError):
                    pass

        perms = self._parse_agy_permissions(app_data / "settings.json")
        return (
            EnvironmentBundle(
                source_vendor="agy",
                source_session_id=session_ir.session_id,
                src_roots=src_roots,
                source_model=session_ir.source_model,
                source_effort=session_ir.source_effort,
                tasks=list(session_ir.tasks),
                plan_markdown=session_ir.plan_markdown,
                rules=rules,
                memories=memories,
                skills=skills,
                subagents=subagents,
                plugins=plugins,
                hooks=hooks,
                mcp_servers=mcp_servers,
                permissions=perms,
            ),
            warnings,
        )

    def write_environment(
        self,
        bundle: EnvironmentBundle,
        dst_roots: GitRoots,
        target_cwd: str,
        ids: PortIds,
        tx: TransactionManager,
        opts: PortOptions,
    ) -> EnvWriteResult:
        eff_bundle = bundle
        extra_warns: list[DiagnosticWarning] = []
        if opts.expose_archive:
            arch_str = str(tx.archive_root)
            add_dirs = list(bundle.permissions.additional_dirs)
            if arch_str not in add_dirs:
                add_dirs.append(arch_str)
            eff_bundle = bundle.model_copy(
                update={"permissions": bundle.permissions.model_copy(update={"additional_dirs": add_dirs})}
            )
            extra_warns.append(
                DiagnosticWarning(
                    code="WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX",
                    severity="security",
                    message=f"Exposed unredacted archive '{arch_str}' to Antigravity sandbox via --add-dir.",
                    item_ref=arch_str,
                )
            )

        r1 = translate_rules_and_memories(eff_bundle, "agy", dst_roots, target_cwd, ids, tx, opts)
        r2 = compile_skills_subagents_plugins(eff_bundle, "agy", dst_roots, ids, tx, opts)
        r3 = translate_mcp_and_permissions(eff_bundle, "agy", dst_roots, target_cwd, ids, tx, opts)
        all_hooks = [*eff_bundle.hooks, *r2.generated_hooks, *r3.generated_hooks]
        r4 = translate_hooks(all_hooks, eff_bundle.source_vendor, "agy", dst_roots, r3.mcp_server_map, ids, tx, opts)

        merged = EnvWriteResult(
            warnings=extra_warns,
            mcp_server_map=dict(r3.mcp_server_map),
            generated_hooks=all_hooks,
        )
        for part in (r1, r2, r3, r4):
            merged.manifest_items.extend(part.manifest_items)
            merged.warnings.extend(part.warnings)
            merged.cli_flags.extend(part.cli_flags)
            for ep in part.ephemeral_paths:
                if ep not in merged.ephemeral_paths:
                    merged.ephemeral_paths.append(ep)
            for pid in part.agy_plugin_ids:
                if pid not in merged.agy_plugin_ids:
                    merged.agy_plugin_ids.append(pid)

        if tx.journal is not None:
            for pid in merged.agy_plugin_ids:
                if pid not in tx.journal.agy_plugin_ids:
                    tx.journal.agy_plugin_ids.append(pid)
            tx._flush()
        return merged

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
        del scrubbed_ir, tail_turns
        if not opts.dry_run:
            tx.write_created_file(capsule_path, capsule_md, mode=0o600)
            ps_root = ensure_dir_0700(Path(canonical_path(target_wt)) / ".port_session")
            ensure_dir_0700(ps_root / ids.port_id)
            ensure_dir_0700(capsule_path.parent)
            _register_exclude_paths(target_wt, target_cwd, ids.port_id, [], opts.commit_env, tx, opts.dry_run)
        return SessionWriteResult(
            target_session_id=ids.target_session_id,
            strategy_executed="capsule",
            fallback_reason=None,
            injected_turns=0,
        )

    @staticmethod
    def _fail_validation(reason: str) -> None:
        raise PortSessionError("ERR_TARGET_VALIDATION_FAILED", reason, ExitCode.AUTO_ROLLED_BACK)

    def validate_target(
        self,
        session_res: SessionWriteResult,
        env_res: EnvWriteResult,
        capsule_path: Path,
        target_wt: str,
        target_cwd: str,
    ) -> None:
        del session_res, target_cwd
        if not capsule_path.is_file():
            self._fail_validation(f"Missing Antigravity capsule file: {capsule_path}")
        try:
            cap_txt = capsule_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self._fail_validation(f"Invalid UTF-8 in capsule.md: {exc}")
            return
        if not cap_txt.strip():
            self._fail_validation("Empty capsule.md in Antigravity target.")

        wt_real = canonical_path(target_wt)
        wt_path = Path(wt_real)

        # 1. Validate .agents/skills/*/SKILL.md frontmatter name == folder.name & <= 24,000 bytes
        skills_dir = wt_path / ".agents" / "skills"
        if skills_dir.is_dir():
            for sk_dir in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                if not sk_dir.is_dir():
                    continue
                sk_md = sk_dir / "SKILL.md"
                if not sk_md.is_file():
                    continue
                raw_b = sk_md.read_bytes()
                if len(raw_b) > 24_000:
                    self._fail_validation(f"SKILL.md '{sk_md}' exceeds 24,000-byte Antigravity cap ({len(raw_b)} B).")
                meta, _ = parse_frontmatter(raw_b.decode("utf-8", errors="replace"))
                if meta.get("name") != sk_dir.name or not str(meta.get("description") or "").strip():
                    self._fail_validation(
                        f"SKILL.md in '{sk_dir.name}' must have frontmatter name == '{sk_dir.name}' and non-empty description."
                    )

        # 2. Validate generated .agents/rules/ps-*.md <= 24,000 bytes & valid trigger
        rules_dir = wt_path / ".agents" / "rules"
        if rules_dir.is_dir():
            for rf in sorted(rules_dir.glob("ps-*.md")):
                raw_b = rf.read_bytes()
                if len(raw_b) > 24_000:
                    self._fail_validation(f"Rule '{rf.name}' exceeds 24,000-byte Antigravity cap ({len(raw_b)} B).")
                meta, _ = parse_frontmatter(raw_b.decode("utf-8", errors="replace"))
                if meta.get("trigger") not in ("always_on", "glob", "model_decision", "manual"):
                    self._fail_validation(f"Rule '{rf.name}' missing valid Antigravity trigger frontmatter.")

        # 2b. Validate workspace .agents/hooks.json syntax if present
        ws_hooks_f = wt_path / ".agents" / "hooks.json"
        if ws_hooks_f.is_file():
            try:
                ws_h_doc = _parse_jsonc(ws_hooks_f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                self._fail_validation(f"Invalid JSON in '{ws_hooks_f}': {exc}")
                return
            if not isinstance(ws_h_doc, dict):
                self._fail_validation(f"Workspace '{ws_hooks_f}' must be a JSON object.")

        # 3. Validate ps-<hex> / pv-<hex> / pu-<hex> plugin invariants & 64-char MCP budget
        gdir = _gemini_dir()
        agy_bin = shutil.which("agy")
        plugin_servers: dict[str, set[str]] = {}
        for plug_id in set(env_res.agy_plugin_ids):
            if len(plug_id) > 8:
                self._fail_validation(f"Antigravity plugin ID '{plug_id}' exceeds 8 characters.")
            p_dir = (
                (gdir / "config" / "plugins" / plug_id)
                if plug_id.startswith("pu-")
                else (wt_path / ".agents" / "plugins" / plug_id)
            )
            pjson_f = p_dir / "plugin.json"
            if not pjson_f.is_file():
                self._fail_validation(f"Missing plugin.json in '{p_dir}'.")
            try:
                pjson = json.loads(pjson_f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                self._fail_validation(f"Invalid JSON in '{pjson_f}': {exc}")
                return
            if not isinstance(pjson, dict) or pjson.get("name") != plug_id:
                self._fail_validation(f"plugin.json name mismatch in '{pjson_f}'.")

            if (p_dir / "hooks" / "hooks.json").exists():
                self._fail_validation(f"Nested hooks/hooks.json forbidden in Antigravity plugin '{plug_id}'.")
            hooks_f = p_dir / "hooks.json"
            if hooks_f.is_file():
                if plug_id.startswith("pv-"):
                    self._fail_validation(f"hooks.json forbidden inside variables-gated plugin '{plug_id}'.")
                try:
                    json.loads(hooks_f.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    self._fail_validation(f"Invalid JSON in '{hooks_f}': {exc}")

            sh_wrapped_servers: set[str] = set()
            mcp_f = p_dir / "mcp_config.json"
            if mcp_f.is_file():
                try:
                    mcp_doc = json.loads(mcp_f.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    self._fail_validation(f"Invalid JSON in '{mcp_f}': {exc}")
                    return
                srvs = mcp_doc.get("mcpServers") if isinstance(mcp_doc, dict) else None
                if not isinstance(srvs, dict):
                    self._fail_validation(f"mcp_config.json in '{plug_id}' missing mcpServers object.")
                    return
                for srv_k, srv_v in srvs.items():
                    if not isinstance(srv_v, dict):
                        self._fail_validation(f"MCP server '{srv_k}' in '{plug_id}' is not a JSON object.")
                        return
                    if len(srv_k) > 14 or len(f"mcp_{plug_id}_{srv_k}_") > 28:
                        self._fail_validation(
                            f"MCP server key '{srv_k}' in '{plug_id}' exceeds 14-char / 64-char tool prefix budget."
                        )
                    if plug_id.startswith(("ps-", "pu-")) and "variables" in srv_v:
                        self._fail_validation(
                            f"Active Antigravity plugin '{plug_id}' must not declare 'variables' (server '{srv_k}')."
                        )
                    if srv_v.get("command") == "/bin/sh":
                        sh_wrapped_servers.add(srv_k)
                    plugin_servers.setdefault(plug_id, set()).add(srv_k)

            if agy_bin:
                try:
                    vproc = subprocess.run(
                        [agy_bin, "plugin", "validate", str(p_dir), "--json"],
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    vproc = None
                if vproc is not None:
                    vout = vproc.stdout.strip()
                    vdoc: dict[str, Any] | None = None
                    if vout:
                        try:
                            parsed_v = json.loads(vout)
                            if isinstance(parsed_v, dict):
                                vdoc = parsed_v
                        except json.JSONDecodeError:
                            vdoc = None
                    if vdoc is not None:
                        if vdoc.get("valid") is False or vdoc.get("errors"):
                            self._fail_validation(f"agy plugin validate failed on '{plug_id}': {vout}")
                        findings = vdoc.get("findings")
                        if isinstance(findings, list):
                            for f_item in findings:
                                if not isinstance(f_item, dict):
                                    continue
                                sev = str(f_item.get("severity") or "").lower()
                                msg_s = str(f_item.get("message") or "")
                                msg_low = msg_s.lower()
                                is_static_env_warn = (
                                    "mcp configs don't expand environment variables" in msg_low
                                    or ('isn\'t declared in "variables"' in msg_low and "passed as is" in msg_low)
                                )
                                if (
                                    sev == "warning"
                                    and is_static_env_warn
                                    and f_item.get("file") in (None, "", "mcp_config.json")
                                ):
                                    m_srv = re.search(r'server\s+"([^"]+)"', msg_s)
                                    if m_srv and m_srv.group(1) in sh_wrapped_servers:
                                        continue
                                if sev == "error" or (sev == "warning" and plug_id.startswith(("ps-", "pu-"))):
                                    self._fail_validation(
                                        f"agy plugin validate reported {sev} on '{plug_id}': {msg_s}"
                                    )
                    elif vproc.returncode != 0:
                        self._fail_validation(f"agy plugin validate exited {vproc.returncode} on '{plug_id}'.")

        # 4. Validate --settings file syntax, 0600 mode, & concrete <= 64-char MCP tool rules
        for idx, fl in enumerate(env_res.cli_flags):
            if fl == "--settings" and idx + 1 < len(env_res.cli_flags):
                sp = Path(env_res.cli_flags[idx + 1])
                if not sp.is_file() or stat.S_IMODE(sp.stat().st_mode) != 0o600:
                    self._fail_validation(f"Antigravity --settings file '{sp}' missing or not mode 0600.")
                try:
                    s_doc = json.loads(sp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    self._fail_validation(f"Invalid JSON in --settings file '{sp}': {exc}")
                    return
                if isinstance(s_doc, dict) and isinstance(s_doc.get("permissions"), dict):
                    for p_list in s_doc["permissions"].values():
                        if not isinstance(p_list, list):
                            continue
                        for p_entry in p_list:
                            if not (isinstance(p_entry, str) and p_entry.startswith("mcp(") and p_entry.endswith(")")):
                                continue
                            inner_m = p_entry[4:-1]
                            if "/" not in inner_m:
                                continue
                            srv_part, tool_part = inner_m.split("/", 1)
                            if not tool_part or "*" in tool_part:
                                continue
                            if srv_part.startswith(("ps-", "pv-", "pu-")):
                                if len(f"mcp_{srv_part}_{tool_part}") > 64:
                                    self._fail_validation(
                                        f"Concrete MCP tool '{p_entry}' exceeds 64-char Antigravity identifier limit."
                                    )
                            else:
                                for pid_k, s_names in plugin_servers.items():
                                    if srv_part in s_names and len(f"mcp_{pid_k}_{srv_part}_{tool_part}") > 64:
                                        self._fail_validation(
                                            f"Concrete MCP tool 'mcp_{pid_k}_{srv_part}_{tool_part}' exceeds 64-char limit."
                                        )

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
        del session_ir, session_res, opts
        real_cwd = canonical_path(target_cwd)
        real_cap = canonical_path(capsule_path)
        if real_cap.startswith(real_cwd + os.sep):
            cap_ref = os.path.relpath(real_cap, real_cwd).replace("\\", "/")
        else:
            cap_ref = f".port_session/{ids.port_id}/capsule.md"
            if not (Path(real_cwd) / cap_ref).is_file():
                cap_ref = real_cap
        bootstrap = (
            f"Read {cap_ref} to restore ported session {ids.port_id}, "
            "verify active tasks and dirty git state, and continue."
        )
        return ["agy", "-i", bootstrap, *env_res.cli_flags]

    def _clean_agy_conversation(self, conv_id: str, app_data: Path) -> None:
        agy_bin = shutil.which("agy")
        if agy_bin:
            try:
                subprocess.run(
                    [agy_bin, "conversations", "clean", "--yes", conv_id],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass

        for suffix in (".db", ".db-wal", ".db-shm"):
            p = app_data / "conversations" / f"{conv_id}{suffix}"
            if os.path.lexists(p):
                try:
                    p.unlink()
                except OSError:
                    pass

        brain_dir = app_data / "brain" / conv_id
        if os.path.lexists(brain_dir):
            shutil.rmtree(brain_dir, ignore_errors=True)

        for db_p in _candidate_summary_dbs():
            try:
                conn = sqlite3.connect(str(db_p), timeout=1.0)
                try:
                    conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (conv_id,))
                    conn.commit()
                finally:
                    conn.close()
            except sqlite3.Error:
                pass

    def cleanup_target_session(self, journal: RollbackJournalV2, force: bool = False) -> list[DiagnosticWarning]:
        if force:
            tid = journal.source_disposition.target_session_id
            app_data = _default_app_data_dir()
            if (app_data / "conversations" / f"{tid}.db").exists() or (app_data / "brain" / tid).exists():
                self._clean_agy_conversation(tid, app_data)
        return []

    def dispose_source(
        self, session_id: str, mode: DispositionMode, archived_sources_root: Path, opts: PortOptions
    ) -> tuple[str | None, list[DiagnosticWarning]]:
        if mode == "keep":
            return None, []
        if opts.allow_active:
            raise PortSessionError(
                "ERR_ACTIVE_DISPOSITION_FORBIDDEN",
                f"--on-source {mode} cannot be combined with --allow-active; only --on-source keep is permitted.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        conv_id, app_data, _ = self._resolve_session_ref(session_id)
        if opts.dry_run:
            if (
                mode == "archive"
                and not (os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip())
                and not opts.confirm_offline_agy_archive
            ):
                return (
                    None,
                    [
                        DiagnosticWarning(
                            code="WARN_AGY_OFFLINE_ARCHIVE_KEPT",
                            severity="warning",
                            message=(
                                "Offline Antigravity archive requires --confirm-offline-agy-archive; "
                                "downgraded safely to keep."
                            ),
                            item_ref=conv_id,
                        )
                    ],
                )
            return None, []

        if mode == "archive":
            ls_res = _call_ls_rpc(
                "UpdateConversation",
                {"conversationId": conv_id, "annotations": {"archived": True}},
                self._socket_factory,
            )
            if ls_res is not None:
                return None, []

            if not opts.confirm_offline_agy_archive:
                return (
                    None,
                    [
                        DiagnosticWarning(
                            code="WARN_AGY_OFFLINE_ARCHIVE_KEPT",
                            severity="warning",
                            message=(
                                "Offline Antigravity archive requires --confirm-offline-agy-archive; "
                                "downgraded safely to keep."
                            ),
                            item_ref=conv_id,
                        )
                    ],
                )

            dest_arch = ensure_dir_0700(archived_sources_root / "agy" / conv_id)
            self.backup_source(conv_id, dest_arch, allow_active=False)
            self._clean_agy_conversation(conv_id, app_data)
            return str(dest_arch), []

        # mode == "delete"
        self._clean_agy_conversation(conv_id, app_data)
        return None, []

    def restore_source(
        self, disp: SourceDispositionJournal, strict_db_restore: bool = False
    ) -> list[DiagnosticWarning]:
        del strict_db_restore
        if disp.mode == "keep":
            return []

        conv_id = disp.session_id
        if disp.mode == "archive" and disp.archived_source_dir is None:
            ls_res = _call_ls_rpc(
                "UpdateConversation",
                {"conversationId": conv_id, "annotations": {"archived": False}},
                self._socket_factory,
            )
            if ls_res is not None:
                return []

        used_archived_dir = bool(disp.archived_source_dir and Path(disp.archived_source_dir).is_dir())
        snap_dir = Path(disp.archived_source_dir) if used_archived_dir and disp.archived_source_dir else Path(disp.backup_dir)

        state_f = snap_dir / "source-state.json"
        recorded_sum_db: Path | None = None
        if state_f.is_file():
            try:
                state_doc = json.loads(state_f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise PortSessionError(
                    "ERR_RESTORE_CHECKSUM_MISMATCH",
                    f"Corrupt source-state.json in '{snap_dir}': {exc}",
                    ExitCode.PREFLIGHT_BLOCKED,
                ) from exc
            if isinstance(state_doc, dict) and isinstance(state_doc.get("summary_db_path"), str) and state_doc["summary_db_path"]:
                recorded_sum_db = Path(state_doc["summary_db_path"])
            files_map = state_doc.get("files") if isinstance(state_doc, dict) else None
            if isinstance(files_map, dict):
                for rel_p, exp_sha in files_map.items():
                    fp = snap_dir / str(rel_p)
                    if not fp.is_file() or _sha256_bytes(fp.read_bytes()) != exp_sha:
                        raise PortSessionError(
                            "ERR_RESTORE_CHECKSUM_MISMATCH",
                            f"Backup integrity check failed for '{rel_p}' in '{snap_dir}'.",
                            ExitCode.PREFLIGHT_BLOCKED,
                        )
        sum_row: dict[str, Any] | None = None
        sum_f = snap_dir / "conversation_summary.json"
        if sum_f.is_file():
            try:
                raw_sum = json.loads(sum_f.read_text(encoding="utf-8"))
                sum_row = _decode_summary_row_json(raw_sum) if isinstance(raw_sum, dict) else None
            except (OSError, json.JSONDecodeError, ValueError):
                sum_row = None

        app_data = (
            _resolve_app_data_path(str(sum_row["app_data_dir"]))
            if isinstance(sum_row, dict) and sum_row.get("app_data_dir")
            else _default_app_data_dir()
        )
        dbs = _candidate_summary_dbs()
        app_sum_cand = app_data / "conversation_summaries.db"
        if recorded_sum_db is not None:
            target_sum_db = recorded_sum_db
        elif app_sum_cand.is_file():
            target_sum_db = app_sum_cand
        elif dbs:
            target_sum_db = dbs[0]
        elif isinstance(sum_row, dict) and sum_row.get("app_data_dir"):
            target_sum_db = app_sum_cand
        else:
            target_sum_db = _gemini_dir() / "config" / "conversation_summaries.db"

        # Acquire immediate write lock on conversation_summaries.db FIRST so busy DB fails cleanly with Exit 2
        db_conn: sqlite3.Connection | None = None
        if sum_row is not None or target_sum_db.is_file():
            target_sum_db.parent.mkdir(parents=True, exist_ok=True)
            try:
                db_conn = sqlite3.connect(str(target_sum_db), timeout=0.05, isolation_level=None)
                db_conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if db_conn is not None:
                    db_conn.close()
                raise PortSessionError(
                    "ERR_AGY_DB_BUSY",
                    f"Antigravity conversation_summaries.db is locked by an active writer: {exc}",
                    ExitCode.PREFLIGHT_BLOCKED,
                ) from exc

        try:
            bak_db = snap_dir / "conversations" / f"{conv_id}.db"
            if bak_db.is_file():
                dst_db = app_data / "conversations" / f"{conv_id}.db"
                dst_db.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_0600(dst_db, bak_db.read_bytes())

            bak_brain = snap_dir / "brain" / conv_id
            if bak_brain.is_dir():
                dst_brain = app_data / "brain" / conv_id
                dst_brain.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(bak_brain, dst_brain, symlinks=False, dirs_exist_ok=True)

            if db_conn is not None and isinstance(sum_row, dict) and sum_row:
                existing_cols = [
                    str(r[1]) for r in db_conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                ]
                if not existing_cols:
                    all_cols = list(sum_row.keys())
                    defs = [
                        f'"{c}" TEXT PRIMARY KEY' if c == "conversation_id" else f'"{c}"'
                        for c in all_cols
                    ]
                    db_conn.execute(f"CREATE TABLE conversation_summaries ({', '.join(defs)})")
                    cols = all_cols
                else:
                    cols = [c for c in sum_row.keys() if c in existing_cols]
                if cols:
                    col_names = ", ".join(f'"{c}"' for c in cols)
                    placeholders = ", ".join("?" for _ in cols)
                    db_conn.execute(
                        f"INSERT OR REPLACE INTO conversation_summaries ({col_names}) VALUES ({placeholders})",
                        tuple(sum_row[c] for c in cols),
                    )
                db_conn.execute("COMMIT")
            elif db_conn is not None:
                db_conn.execute("ROLLBACK")
        finally:
            if db_conn is not None:
                db_conn.close()

        if used_archived_dir and disp.archived_source_dir:
            shutil.rmtree(disp.archived_source_dir, ignore_errors=True)

        return []
