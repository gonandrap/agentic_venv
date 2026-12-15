"""Anthropic Claude Code v2.1.x VendorAdapter implementation (ARCH-01 §5, SPEC-01..03)."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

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
    MemoryItem,
    MCPServerItem,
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
from agentic_venv.translators.capsule import normalize_turns_for_target
from agentic_venv.translators.hooks import translate_hooks
from agentic_venv.translators.mcp_permissions import translate_mcp_and_permissions
from agentic_venv.translators.rules_memory import (
    _register_exclude_paths,
    translate_rules_and_memories,
)
from agentic_venv.translators.skills_plugins import compile_skills_subagents_plugins
from agentic_venv.utils.frontmatter import parse_frontmatter
from agentic_venv.utils.paths import (
    atomic_write_0600,
    canonical_path,
    encode_claude_project_slug,
    ensure_dir_0700,
    find_claude_project_dirs,
    generate_uuid4,
)

if TYPE_CHECKING:
    from agentic_venv.transactions import TransactionManager

_PRUNE_WALK_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".worktrees",
    ".port_session",
    ".claude",
    ".agents",
    ".codex",
}
_INTERPRETER_NAMES = {"sh", "bash", "zsh", "dash", "node", "nodejs", "bun", "deno", "env"}
_TOOLU_ID_RE = re.compile(r"^toolu_[A-Za-z0-9]{12,}$")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_claude_executable_token(tok: str) -> bool:
    base = os.path.basename(tok.strip()).lower()
    return base == "claude" or base.startswith(("claude-", "claude."))


def _get_pid_argv(pid: int) -> list[str]:
    """Read process argv safely without setuid `/bin/ps` EPERM on macOS Seatbelt or Linux."""
    proc_cmd = Path(f"/proc/{pid}/cmdline")
    if proc_cmd.is_file():
        try:
            raw_l = proc_cmd.read_bytes()
            return [p.decode("utf-8", errors="replace") for p in raw_l.split(b"\x00") if p]
        except OSError:
            pass

    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL(None)
            sysctl_fn = libc.sysctl
            sysctl_fn.argtypes = [
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            sysctl_fn.restype = ctypes.c_int
            mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN=1, KERN_PROCARGS2=49
            size = ctypes.c_size_t(0)
            if sysctl_fn(mib, 3, None, ctypes.byref(size), None, 0) == 0 and size.value >= 4:
                buf = ctypes.create_string_buffer(size.value)
                if sysctl_fn(mib, 3, ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(size), None, 0) == 0:
                    raw = buf.raw[: size.value]
                    (argc,) = struct.unpack_from("i", raw, 0)
                    end_exec = raw.find(b"\x00", 4)
                    if end_exec != -1:
                        exec_path = raw[4:end_exec].decode("utf-8", errors="replace")
                        pos = end_exec
                        while pos < len(raw) and raw[pos] == 0:
                            pos += 1
                        argv_out: list[str] = []
                        for _ in range(max(0, argc)):
                            nxt = raw.find(b"\x00", pos)
                            if nxt == -1:
                                break
                            argv_out.append(raw[pos:nxt].decode("utf-8", errors="replace"))
                            pos = nxt + 1
                        return argv_out if argv_out else ([exec_path] if exec_path else [])
        except Exception:  # noqa: BLE001
            pass

    try:
        proc_args = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc_args.returncode == 0 and proc_args.stdout.strip():
            return proc_args.stdout.strip().split()
    except OSError:
        pass
    return []


def _pid_is_live_claude(pid: int) -> bool:
    """Verify `pid` is alive AND its command/script belongs to `claude` (guarding OS PID reuse)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False

    tokens = _get_pid_argv(pid)
    if not tokens:
        return False

    if _is_claude_executable_token(tokens[0]):
        return True

    base0 = os.path.basename(tokens[0]).lower()
    if base0 in _INTERPRETER_NAMES or base0.startswith("node"):
        for tok in tokens[1:]:
            if tok.startswith("-") or "=" in tok:
                continue
            if _is_claude_executable_token(tok) or "@anthropic-ai/claude-code" in tok.lower():
                return True
            break
    return False


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype == "text" and isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                elif btype == "image" and isinstance(blk.get("source"), dict):
                    src = blk["source"]
                    if src.get("type") == "base64" and src.get("media_type") and src.get("data"):
                        parts.append(f"data:{src['media_type']};base64,{src['data']}")
        return "\n\n".join(p for p in parts if p)
    return ""


def _parse_jsonl_lines(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read `.jsonl` lines, returning `(valid_dict_records, dropped_corrupt_lines)`."""
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], 0

    records: list[dict[str, Any]] = []
    dropped = 0
    for raw in raw_lines:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            dropped += 1
            continue
        if isinstance(obj, dict):
            records.append(obj)
        else:
            dropped += 1
    return records, dropped


def _walk_active_dag(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[CompactionCheckpoint]]:
    """Index full-file UUIDs first (`progress`/`system`/`user`/`assistant`), then walk leaf -> root."""
    by_uuid: dict[str, dict[str, Any]] = {}
    leaf_candidates: list[dict[str, Any]] = []
    msg_leaf_candidates: list[dict[str, Any]] = []

    for rec in records:
        uid = rec.get("uuid")
        if isinstance(uid, str) and uid:
            by_uuid[uid] = rec
            if not rec.get("isSidechain", False):
                rtype = rec.get("type")
                if rtype in ("user", "assistant", "system", "progress"):
                    leaf_candidates.append(rec)
                if rtype in ("user", "assistant"):
                    msg_leaf_candidates.append(rec)

    def _trace_from(start_rec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        chain_rev: list[dict[str, Any]] = []
        seen: set[str] = set()
        cur: dict[str, Any] | None = start_rec
        boundary: dict[str, Any] | None = None
        while cur is not None:
            uid = str(cur.get("uuid") or "")
            if uid:
                if uid in seen:
                    break
                seen.add(uid)
            if cur.get("type") == "system" and cur.get("subtype") == "compact_boundary":
                boundary = cur
                break
            chain_rev.append(cur)
            p_uid = cur.get("parentUuid")
            cur = by_uuid.get(p_uid) if isinstance(p_uid, str) and p_uid else None
        chain_rev.reverse()
        return chain_rev, boundary

    if not leaf_candidates:
        return [], [], []

    active_chain, compact_boundary = _trace_from(leaf_candidates[-1])
    if not any(r.get("type") in ("user", "assistant") for r in active_chain) and msg_leaf_candidates:
        active_chain, compact_boundary = _trace_from(msg_leaf_candidates[-1])

    checkpoints: list[CompactionCheckpoint] = []
    filtered_active: list[dict[str, Any]] = []
    for rec in active_chain:
        if rec.get("type") == "user" and rec.get("isCompactSummary") is True:
            summary_txt = _extract_content_text(rec.get("message", {}).get("content")).strip()
            if summary_txt:
                checkpoints.append(
                    CompactionCheckpoint(summary_text=summary_txt, timestamp=str(rec.get("timestamp") or ""))
                )
            continue
        filtered_active.append(rec)

    archival_segments: list[list[dict[str, Any]]] = []
    visited_boundaries: set[str] = set()
    cur_boundary = compact_boundary
    while cur_boundary is not None:
        b_uid = str(cur_boundary.get("uuid") or "")
        if b_uid in visited_boundaries:
            break
        if b_uid:
            visited_boundaries.add(b_uid)
        log_parent = cur_boundary.get("logicalParentUuid")
        parent_rec = by_uuid.get(log_parent) if isinstance(log_parent, str) and log_parent else None
        if parent_rec is None:
            break
        seg_chain, next_boundary = _trace_from(parent_rec)
        clean_seg: list[dict[str, Any]] = []
        for s_rec in seg_chain:
            if s_rec.get("type") == "user" and s_rec.get("isCompactSummary") is True:
                s_txt = _extract_content_text(s_rec.get("message", {}).get("content")).strip()
                if s_txt:
                    checkpoints.insert(
                        0, CompactionCheckpoint(summary_text=s_txt, timestamp=str(s_rec.get("timestamp") or ""))
                    )
                continue
            clean_seg.append(s_rec)
        archival_segments.insert(0, clean_seg)
        cur_boundary = next_boundary

    pre_chain = [r for seg in archival_segments for r in seg]
    return filtered_active, pre_chain, checkpoints


def _coalesce_split_assistant_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coalesce consecutive active-branch `assistant` lines sharing `message.id` (`msg_...`)."""
    out: list[dict[str, Any]] = []
    for rec in records:
        rtype = rec.get("type")
        if rtype not in ("user", "assistant"):
            continue
        if rtype == "assistant":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            msg_id = str(msg.get("id") or "")
            raw_content = msg.get("content")
            norm_blocks: list[Any]
            if isinstance(raw_content, list):
                norm_blocks = list(raw_content)
            elif isinstance(raw_content, str) and raw_content:
                norm_blocks = [{"type": "text", "text": raw_content}]
            else:
                norm_blocks = []

            if (
                out
                and out[-1].get("type") == "assistant"
                and msg_id
                and str(out[-1]["message"].get("id") or "") == msg_id
            ):
                prev_msg = out[-1]["message"]
                prev_msg["content"] = [*prev_msg.get("content", []), *norm_blocks]
                for k in ("model", "stop_reason", "usage"):
                    if msg.get(k) is not None:
                        prev_msg[k] = msg[k]
                if rec.get("timestamp"):
                    out[-1]["timestamp"] = rec["timestamp"]
                continue

            cloned = dict(rec)
            cloned["message"] = {**msg, "content": norm_blocks}
            out.append(cloned)
        else:
            out.append(rec)
    return out


def _has_dangling_tool_on_active_chain(records: list[dict[str, Any]]) -> bool:
    active_chain, _, _ = _walk_active_dag(records)
    merged = _coalesce_split_assistant_records(active_chain)
    if not merged or merged[-1].get("type") != "assistant":
        return False
    content = merged[-1].get("message", {}).get("content")
    if not isinstance(content, list):
        return False
    return any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)


def _records_to_turns(
    chain: list[dict[str, Any]],
    warnings: list[DiagnosticWarning],
    emit_warnings: bool = True,
) -> tuple[list[IRTurn], str | None]:
    """Convert coalesced active/archival message chain into `IRTurn` list + latest `source_model`."""
    coalesced = _coalesce_split_assistant_records(chain)
    turns: list[IRTurn] = []
    current_turn: IRTurn | None = None
    pending_step: IRAssistantStep | None = None
    paired_ids: set[str] = set()
    latest_model: str | None = None

    def _close_pending_dangling() -> None:
        nonlocal pending_step, paired_ids, current_turn
        if pending_step is None:
            return
        for pair in pending_step.tool_pairs:
            if pair.call_id not in paired_ids:
                pair.status = "interrupted_repaired"
                pair.output_text = "[Ported session: tool execution was interrupted/in-progress at port time]"
                if emit_warnings:
                    warnings.append(
                        DiagnosticWarning(
                            code="WARN_DANGLING_TOOL_REPAIRED",
                            severity="warning",
                            message=f"Repaired dangling tool_use '{pair.call_id}' ({pair.tool_name}).",
                            item_ref=pair.call_id,
                        )
                    )
        if current_turn is None:
            current_turn = IRTurn(
                turn_index=len(turns),
                timestamp="",
                user_kind="human",
                user_text="[Ported session: recovered orphaned assistant step]",
                steps=[],
            )
        current_turn.steps.append(pending_step)
        pending_step = None
        paired_ids = set()

    for rec in coalesced:
        rtype = rec.get("type")
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        ts = str(rec.get("timestamp") or "")

        if rtype == "assistant":
            _close_pending_dangling()
            m_val = msg.get("model")
            if isinstance(m_val, str) and m_val.strip() and m_val != "<synthetic>":
                latest_model = m_val.strip()

            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            thinking_list: list[str] = []
            text_parts: list[str] = []
            tool_pairs: list[IRToolPair] = []

            for idx_b, blk in enumerate(blocks):
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "thinking":
                    th = blk.get("thinking")
                    if isinstance(th, str) and th.strip():
                        thinking_list.append(th)
                elif btype == "text":
                    tx = blk.get("text")
                    if isinstance(tx, str) and tx:
                        text_parts.append(tx)
                elif btype == "tool_use":
                    cid = str(blk.get("id") or f"toolu_missing_{len(turns)}_{idx_b}")
                    tname = str(blk.get("name") or "unknown_tool")
                    t_in = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    tool_pairs.append(
                        IRToolPair(
                            call_id=cid,
                            call_kind="function",
                            tool_name=tname,
                            arguments=dict(t_in),
                            output_text="",
                            status="ok",
                        )
                    )

            step = IRAssistantStep(
                thinking=thinking_list,
                text="\n\n".join(text_parts),
                tool_pairs=tool_pairs,
            )
            if current_turn is None:
                current_turn = IRTurn(
                    turn_index=len(turns),
                    timestamp=ts,
                    user_kind="human",
                    user_text="[Ported session: initial assistant message]",
                    steps=[],
                )
            if tool_pairs:
                pending_step = step
                paired_ids = set()
            else:
                current_turn.steps.append(step)

        elif rtype == "user":
            raw_c = msg.get("content")
            tr_blocks = (
                [b for b in raw_c if isinstance(b, dict) and b.get("type") == "tool_result"]
                if isinstance(raw_c, list)
                else []
            )
            non_tr_content = (
                [b for b in raw_c if not (isinstance(b, dict) and b.get("type") == "tool_result")]
                if isinstance(raw_c, list)
                else raw_c
            )
            human_text = _extract_content_text(non_tr_content)

            if tr_blocks:
                if pending_step is not None:
                    pair_map = {p.call_id: p for p in pending_step.tool_pairs}
                    for tr in tr_blocks:
                        tid = str(tr.get("tool_use_id") or "")
                        if tid in pair_map:
                            target_p = pair_map[tid]
                            target_p.output_text = _extract_content_text(tr.get("content"))
                            target_p.status = "error" if tr.get("is_error") is True else "ok"
                            paired_ids.add(tid)
                        elif emit_warnings:
                            warnings.append(
                                DiagnosticWarning(
                                    code="WARN_ORPHAN_TOOL_OUTPUT_DROPPED",
                                    severity="warning",
                                    message=f"Dropped orphan tool_result '{tid}'.",
                                    item_ref=tid or None,
                                )
                            )
                    if all(p.call_id in paired_ids for p in pending_step.tool_pairs):
                        assert current_turn is not None
                        current_turn.steps.append(pending_step)
                        pending_step = None
                        paired_ids = set()
                elif emit_warnings:
                    warnings.append(
                        DiagnosticWarning(
                            code="WARN_ORPHAN_TOOL_OUTPUT_DROPPED",
                            severity="warning",
                            message="Dropped orphan tool_result with no pending tool_use step.",
                        )
                    )
                if not human_text.strip():
                    continue

            _close_pending_dangling()
            if current_turn is not None:
                turns.append(current_turn)

            stripped_u = human_text.lstrip()
            is_sys_notif = bool(rec.get("isMeta")) or stripped_u.startswith(
                ("<task-notification>", "<local-command-", "<command-name>")
            )
            current_turn = IRTurn(
                turn_index=len(turns),
                timestamp=ts,
                user_kind="system_notification" if is_sys_notif else "human",
                user_text=human_text,
                steps=[],
            )

    _close_pending_dangling()
    if current_turn is not None:
        turns.append(current_turn)
    return turns, latest_model


def _upsert_sessions_index(
    proj_dir: Path,
    session_id: str,
    entry: dict[str, Any],
) -> None:
    idx_path = proj_dir / "sessions-index.json"
    doc: dict[str, Any] = {"version": 1, "entries": []}
    if idx_path.is_file():
        try:
            loaded = json.loads(idx_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, json.JSONDecodeError):
            doc = {"version": 1, "entries": []}
    raw_entries = doc.get("entries")
    entries = [e for e in raw_entries if isinstance(e, dict) and e.get("sessionId") != session_id] if isinstance(raw_entries, list) else []
    entries.append(entry)
    doc["version"] = doc.get("version", 1)
    doc["entries"] = entries
    if "projectPath" not in doc and entry.get("projectPath"):
        doc["projectPath"] = entry["projectPath"]
    atomic_write_0600(idx_path, json.dumps(doc, indent=2) + "\n")


def _prune_sessions_index(proj_dir: Path, session_id: str) -> dict[str, Any] | None:
    idx_path = proj_dir / "sessions-index.json"
    if not idx_path.is_file():
        return None
    try:
        doc = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        return None
    removed: dict[str, Any] | None = None
    kept: list[dict[str, Any]] = []
    for ent in doc["entries"]:
        if isinstance(ent, dict) and ent.get("sessionId") == session_id:
            removed = ent
        elif isinstance(ent, dict):
            kept.append(ent)
    if removed is not None:
        doc["entries"] = kept
        atomic_write_0600(idx_path, json.dumps(doc, indent=2) + "\n")
    return removed


def _parse_claude_permission_str(
    decision: Literal["allow", "ask", "deny"],
    expr_raw: str,
) -> PermissionRule | None:
    s = expr_raw.strip()
    if not s:
        return None
    if s.startswith("mcp__"):
        return PermissionRule(decision=decision, kind="mcp_tool", target_expr=s)
    m = re.match(r"^([A-Za-z0-9_]+)(?:\(([\s\S]*)\))?$", s)
    if not m:
        return None
    tool, arg = m.group(1), (m.group(2) or "").strip()
    if tool == "Bash":
        return PermissionRule(decision=decision, kind="command", target_expr=arg or "*")
    if tool in ("Read", "Glob", "Grep"):
        return PermissionRule(decision=decision, kind="file_read", target_expr=arg or "./**")
    if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return PermissionRule(decision=decision, kind="file_write", target_expr=arg or "./**")
    if tool in ("WebFetch", "WebSearch"):
        dom = arg.removeprefix("domain:").strip() or "*"
        return PermissionRule(decision=decision, kind="web_domain", target_expr=dom)
    return None


def _parse_hooks_from_doc(
    hooks_obj: Any,
    orig_hook_dir_rel: str = "",
    plugin_root_dir: str | None = None,
) -> list[HookItem]:
    if not isinstance(hooks_obj, dict):
        return []
    out: list[HookItem] = []
    for ev_name, groups in hooks_obj.items():
        if not isinstance(ev_name, str) or not isinstance(groups, list):
            continue
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            matcher = str(grp.get("matcher") or "")
            inner_list = grp.get("hooks") if isinstance(grp.get("hooks"), list) else [grp]
            for h in inner_list:
                if not isinstance(h, dict):
                    continue
                htype_raw = str(h.get("type") or "command")
                if htype_raw not in ("command", "http", "prompt", "agent", "mcp_tool"):
                    htype_raw = "command"
                cmd = str(h.get("command") or "")
                status_msg = str(h.get("statusMessage") or "")
                if status_msg.startswith("ps-") or "/.port_session/ps-" in cmd:
                    continue
                t_raw = h.get("timeout", h.get("timeoutSec", 30))
                timeout_sec = int(t_raw) if isinstance(t_raw, (int, float)) and t_raw > 0 else 30
                raw_digest = _sha256_str(json.dumps({"event": ev_name, "matcher": matcher, "hook": h}, sort_keys=True))
                out.append(
                    HookItem(
                        event=ev_name,
                        handler_type=htype_raw,  # type: ignore[arg-type]
                        matcher=matcher,
                        command=cmd,
                        prompt=str(h.get("prompt") or ""),
                        model=str(h["model"]) if isinstance(h.get("model"), str) else None,
                        url=str(h["url"]) if isinstance(h.get("url"), str) else None,
                        headers={str(k): str(v) for k, v in (h.get("headers") or {}).items()}
                        if isinstance(h.get("headers"), dict)
                        else {},
                        allowed_env_vars=[str(x) for x in (h.get("allowedEnvVars") or [])]
                        if isinstance(h.get("allowedEnvVars"), list)
                        else [],
                        timeout_sec=timeout_sec,
                        on_failure="block" if h.get("onFailure") == "block" else "continue",
                        orig_hook_dir_rel=orig_hook_dir_rel,
                        plugin_root_dir=plugin_root_dir,
                        sha256=raw_digest,
                    )
                )
    return out


def _parse_mcp_servers_from_doc(
    servers_obj: Any,
    scope: str,
    plugin_root_dir: str | None = None,
) -> list[MCPServerItem]:
    if not isinstance(servers_obj, dict):
        return []
    items: list[MCPServerItem] = []
    for s_name, cfg in servers_obj.items():
        if not isinstance(s_name, str) or not isinstance(cfg, dict):
            continue
        raw_t = str(cfg.get("type") or "").lower().strip()
        url_val = str(cfg["url"]) if isinstance(cfg.get("url"), str) else None
        cmd_val = str(cfg["command"]) if isinstance(cfg.get("command"), str) else None
        if raw_t in ("stdio", "http", "sse", "ws"):
            transport = raw_t
        elif cmd_val:
            transport = "stdio"
        elif url_val:
            if url_val.startswith(("ws://", "wss://")):
                transport = "ws"
            elif url_val.rstrip("/").endswith("/sse"):
                transport = "sse"
            else:
                transport = "http"
        else:
            continue

        env_d = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} if isinstance(cfg.get("env"), dict) else {}
        hdr_d = (
            {str(k): str(v) for k, v in (cfg.get("headers") or {}).items()}
            if isinstance(cfg.get("headers"), dict)
            else {}
        )
        passthrough = [k for k, v in env_d.items() if v.strip() == f"${{{k}}}"]
        digest = _sha256_str(json.dumps({"name": s_name, "scope": scope, "cfg": cfg}, sort_keys=True))
        items.append(
            MCPServerItem(
                name=s_name,
                scope=scope,  # type: ignore[arg-type]
                transport=transport,  # type: ignore[arg-type]
                sha256=digest,
                command=cmd_val,
                args=[str(a) for a in (cfg.get("args") or [])] if isinstance(cfg.get("args"), list) else [],
                url=url_val,
                env=env_d,
                env_vars_passthrough=passthrough,
                headers=hdr_d,
                cwd=str(cfg["cwd"]) if isinstance(cfg.get("cwd"), str) else None,
                plugin_root_dir=plugin_root_dir,
            )
        )
    return items


def _read_claude_tasks_dir(tasks_dir: Path) -> list[TaskChecklistItem]:
    if not tasks_dir.is_dir():
        return []
    files = sorted(
        tasks_dir.glob("*.json"),
        key=lambda p: (0, int(p.stem)) if p.stem.isdigit() else (1, p.stem),
    )
    items: list[TaskChecklistItem] = []
    for tf in files:
        try:
            d = json.loads(tf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(d, dict):
            continue
        st = str(d.get("status") or "pending")
        if st not in ("pending", "in_progress", "completed"):
            st = "pending"
        subj = str(d.get("subject") or d.get("content") or "").strip()
        if not subj:
            continue
        items.append(
            TaskChecklistItem(
                item_id=str(d.get("id") or tf.stem),
                subject=subj,
                description=str(d.get("description") or ""),
                status=st,  # type: ignore[arg-type]
                blocked_by=[str(x) for x in (d.get("blockedBy") or [])] if isinstance(d.get("blockedBy"), list) else [],
            )
        )
    return items


class ClaudeAdapter:
    """Anthropic Claude Code (`claude` v2.1.x) session & environment adapter."""

    vendor: VendorId = "claude"

    def _claude_dir(self) -> Path:
        env_val = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        return Path(env_val) if env_val else (Path.home() / ".claude")

    def _claude_tmpdir(self) -> Path:
        env_val = os.environ.get("CLAUDE_CODE_TMPDIR", "").strip()
        return Path(env_val) if env_val else Path(f"/tmp/claude-{os.getuid()}")

    def detect_cli_version(self) -> str | None:
        try:
            proc = subprocess.run(
                ["claude", "--version"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        out = (proc.stdout or proc.stderr or "").strip()
        if not out:
            return None
        m = re.search(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)\b", out)
        return m.group(1) if m else out.split()[0]

    def _locate_session_file(self, session_ref: str) -> tuple[str, Path]:
        claude_dir = self._claude_dir()
        projects_dir = claude_dir / "projects"

        def _bootstrap_fallback() -> tuple[str, Path] | None:
            if claude_dir.name == "claude" and "/" not in session_ref and os.sep not in session_ref and ".." not in session_ref:
                boot_cand = claude_dir.parent / "claude-bootstrap" / f"{session_ref}.jsonl"
                if boot_cand.is_file():
                    return boot_cand.stem, boot_cand
            return None

        if not projects_dir.is_dir():
            boot_hit = _bootstrap_fallback()
            if boot_hit is not None:
                return boot_hit
            raise PortSessionError(
                "ERR_SESSION_NOT_FOUND",
                f"Claude session '{session_ref}' not found (no projects directory).",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        exact_matches = [
            p
            for p in sorted(projects_dir.glob(f"*/{session_ref}.jsonl"))
            if not p.name.startswith("agent-")
        ]
        if exact_matches:
            chosen = max(exact_matches, key=lambda p: p.stat().st_mtime)
            return chosen.stem, chosen

        prefix_matches: list[Path] = []
        title_matches: list[Path] = []
        for proj_d in sorted(projects_dir.iterdir()):
            if not proj_d.is_dir():
                continue
            idx_map: dict[str, dict[str, Any]] = {}
            idx_file = proj_d / "sessions-index.json"
            if idx_file.is_file():
                try:
                    idx_doc = json.loads(idx_file.read_text(encoding="utf-8"))
                    if isinstance(idx_doc, dict) and isinstance(idx_doc.get("entries"), list):
                        for ent in idx_doc["entries"]:
                            if isinstance(ent, dict) and isinstance(ent.get("sessionId"), str):
                                idx_map[ent["sessionId"]] = ent
                except (OSError, json.JSONDecodeError):
                    pass

            for jf in sorted(proj_d.glob("*.jsonl")):
                if jf.name.startswith("agent-"):
                    continue
                sid = jf.stem
                if sid.startswith(session_ref):
                    prefix_matches.append(jf)
                ent = idx_map.get(sid, {})
                if ent.get("customTitle") == session_ref:
                    title_matches.append(jf)
                    continue
                recs, _ = _parse_jsonl_lines(jf)
                if any(r.get("type") == "custom-title" and r.get("customTitle") == session_ref for r in recs):
                    title_matches.append(jf)

        if len(title_matches) == 1:
            return title_matches[0].stem, title_matches[0]
        if len(prefix_matches) == 1:
            return prefix_matches[0].stem, prefix_matches[0]
        if len(prefix_matches) > 1 or len(title_matches) > 1:
            raise PortSessionError(
                "ERR_AMBIGUOUS_SESSION_PREFIX",
                f"Ambiguous Claude session reference '{session_ref}'.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        boot_hit = _bootstrap_fallback()
        if boot_hit is not None:
            return boot_hit
        raise PortSessionError(
            "ERR_SESSION_NOT_FOUND",
            f"Claude session '{session_ref}' not found.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    def discover_sessions(
        self,
        cwd_realpath: str | None,
        include_all: bool = False,
        include_exec: bool = False,
    ) -> list[SessionSummary]:
        del include_exec  # Claude transcripts are interactive/print JSONL files
        claude_dir = self._claude_dir()
        projects_dir = claude_dir / "projects"
        if not projects_dir.is_dir():
            return []

        real_cwd = canonical_path(cwd_realpath) if (cwd_realpath and not include_all) else None
        if real_cwd is not None:
            proj_dirs = find_claude_project_dirs(claude_dir, real_cwd)
        else:
            proj_dirs = [d for d in sorted(projects_dir.iterdir()) if d.is_dir()]

        summaries: list[SessionSummary] = []
        for proj_d in proj_dirs:
            idx_map: dict[str, dict[str, Any]] = {}
            idx_proj_path = ""
            idx_file = proj_d / "sessions-index.json"
            if idx_file.is_file():
                try:
                    idx_doc = json.loads(idx_file.read_text(encoding="utf-8"))
                    if isinstance(idx_doc, dict):
                        if isinstance(idx_doc.get("projectPath"), str):
                            idx_proj_path = idx_doc["projectPath"]
                        if isinstance(idx_doc.get("entries"), list):
                            for ent in idx_doc["entries"]:
                                if isinstance(ent, dict) and isinstance(ent.get("sessionId"), str):
                                    idx_map[ent["sessionId"]] = ent
                except (OSError, json.JSONDecodeError):
                    pass

            for jf in sorted(proj_d.glob("*.jsonl")):
                if jf.name.startswith("agent-"):
                    continue
                records, _ = _parse_jsonl_lines(jf)
                if not records:
                    continue

                msg_recs = [r for r in records if r.get("type") in ("user", "assistant")]
                if not msg_recs:
                    continue

                sidechain_recs = [r for r in records if "isSidechain" in r]
                if sidechain_recs and sidechain_recs[-1].get("isSidechain") is True:
                    continue
                if all(r.get("isSidechain") is True for r in msg_recs):
                    continue

                sid = jf.stem
                idx_ent = idx_map.get(sid, {})

                sess_cwd = ""
                for r in reversed(records):
                    rcwd = r.get("cwd")
                    if isinstance(rcwd, str) and rcwd:
                        if r.get("type") == "user":
                            sess_cwd = rcwd
                            break
                        if not sess_cwd:
                            sess_cwd = rcwd
                if not sess_cwd:
                    sess_cwd = str(idx_ent.get("projectPath") or idx_proj_path or "")
                sess_cwd_real = canonical_path(sess_cwd) if sess_cwd else ""

                if real_cwd is not None and sess_cwd_real != real_cwd:
                    continue

                custom_title = ""
                git_branch: str | None = None
                first_preview = ""
                for r in records:
                    if r.get("type") == "custom-title" and isinstance(r.get("customTitle"), str):
                        custom_title = r["customTitle"].strip()
                    gb = r.get("gitBranch")
                    if isinstance(gb, str) and gb.strip():
                        git_branch = gb.strip()
                    if not first_preview and r.get("type") == "user" and not r.get("isCompactSummary"):
                        txt = _extract_content_text(r.get("message", {}).get("content")).strip()
                        if txt:
                            first_preview = " ".join(txt.splitlines()[0].split())[:160]

                if not custom_title:
                    custom_title = str(idx_ent.get("customTitle") or idx_ent.get("summary") or "").strip()
                if git_branch is None and isinstance(idx_ent.get("gitBranch"), str) and idx_ent["gitBranch"].strip():
                    git_branch = idx_ent["gitBranch"].strip()

                try:
                    mtime_ms = int(jf.stat().st_mtime * 1000)
                except OSError:
                    mtime_ms = int(idx_ent.get("fileMtime") or 0)

                liveness = self.check_liveness(sid, str(jf))
                summaries.append(
                    SessionSummary(
                        vendor="claude",
                        session_id=sid,
                        cwd_realpath=sess_cwd_real,
                        ledger_path=str(jf),
                        title=custom_title,
                        preview=first_preview,
                        updated_at_ms=mtime_ms,
                        git_branch=git_branch,
                        liveness=liveness.status,
                    )
                )

        summaries.sort(key=lambda s: (-s.updated_at_ms, s.session_id))
        return summaries

    def check_liveness(self, session_id: str, ledger_path: str | None = None) -> LivenessReport:
        claude_dir = self._claude_dir()
        claude_tmp = self._claude_tmpdir()
        now = time.time()
        signals: list[str] = []
        fg_live = False
        bg_live = False
        recent_lock = False

        ledger: Path | None = Path(ledger_path) if ledger_path else None
        if ledger is None:
            try:
                _, ledger = self._locate_session_file(session_id)
            except PortSessionError:
                ledger = None

        # 1. Foreground process check with OS PID-reuse guard
        sessions_reg = claude_dir / "sessions"
        if sessions_reg.is_dir():
            for pf in sorted(sessions_reg.glob("*.json")):
                try:
                    pdata = json.loads(pf.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(pdata, dict) or pdata.get("sessionId") != session_id:
                    continue
                raw_pid = pdata.get("pid")
                if not isinstance(raw_pid, int):
                    try:
                        raw_pid = int(pf.stem)
                    except ValueError:
                        continue
                if raw_pid > 0 and _pid_is_live_claude(raw_pid):
                    fg_live = True
                    signals.append(f"claude_pid:{raw_pid}")

        # 2. Background task .output & tasks/.lock check
        if claude_tmp.is_dir():
            bg_candidates = [
                *claude_tmp.glob(f"*/{session_id}/tasks/*.output"),
                *claude_tmp.glob(f"{session_id}/tasks/*.output"),
            ]
            for out_f in sorted(set(bg_candidates)):
                try:
                    if (now - out_f.stat().st_mtime) < 5.0:
                        bg_live = True
                        signals.append(f"bg_task:{out_f.name}")
                except OSError:
                    continue

        task_lock = claude_dir / "tasks" / session_id / ".lock"
        if task_lock.is_file():
            try:
                lock_txt = task_lock.read_text(encoding="utf-8").strip()
                lock_pid = int(lock_txt) if lock_txt.isdigit() else 0
                if (lock_pid > 0 and _pid_is_live_claude(lock_pid)) or (now - task_lock.stat().st_mtime) < 5.0:
                    bg_live = True
                    signals.append("tasks_lock_active")
            except OSError:
                pass

        # 3. Recent .jsonl mtime (< 3s) or active-leaf unpaired tool_use
        if ledger is not None and ledger.is_file():
            try:
                if (now - ledger.stat().st_mtime) < 3.0:
                    recent_lock = True
                    signals.append("ledger_mtime_lt_3s")
            except OSError:
                pass
            recs, _ = _parse_jsonl_lines(ledger)
            if recs and _has_dangling_tool_on_active_chain(recs):
                recent_lock = True
                signals.append("dangling_tool_use")

        status: LivenessStatus = "IDLE"
        if fg_live:
            status = "LIVE_FOREGROUND"
        elif bg_live:
            status = "LIVE_BACKGROUND_TASK"
        elif recent_lock:
            status = "RECENT_WRITE_LOCK"

        return LivenessReport(status=status, signals=signals, has_background_tasks=bg_live)

    def backup_source(self, session_id: str, backup_dir: Path, allow_active: bool = False) -> dict[str, Any]:
        sid, ledger_path = self._locate_session_file(session_id)
        liveness = self.check_liveness(sid, str(ledger_path))
        if liveness.status != "IDLE" and not allow_active:
            raise PortSessionError(
                "ERR_SOURCE_SESSION_ACTIVE",
                f"Source Claude session '{sid}' is active ({liveness.status}: {', '.join(liveness.signals)}). "
                "Exit the session or pass --allow-active.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        claude_dir = self._claude_dir()
        proj_dir = ledger_path.parent
        ensure_dir_0700(backup_dir)

        files_manifest: dict[str, dict[str, str]] = {}

        def _copy_single(src_file: Path, rel_dest: str) -> None:
            if not src_file.is_file():
                return
            raw = src_file.read_bytes()
            dst_f = backup_dir / rel_dest
            ensure_dir_0700(dst_f.parent)
            sha = atomic_write_0600(dst_f, raw)
            files_manifest[rel_dest] = {"orig_abs_path": str(src_file), "sha256": sha}

        def _copy_tree(src_root: Path, rel_prefix: str) -> None:
            if not src_root.is_dir():
                return
            for root, _, fnames in os.walk(src_root):
                rel_sub = Path(root).relative_to(src_root)
                for fn in sorted(fnames):
                    sf = Path(root) / fn
                    if sf.is_file():
                        rel_d = str(Path(rel_prefix) / rel_sub / fn)
                        _copy_single(sf, rel_d)

        _copy_single(ledger_path, f"ledger/{sid}.jsonl")
        _copy_tree(proj_dir / sid, "session_dir")
        _copy_tree(claude_dir / "tasks" / sid, "tasks")
        _copy_tree(claude_dir / "file-history" / sid, "file_history")

        todos_dir = claude_dir / "todos"
        if todos_dir.is_dir():
            for tf in sorted(todos_dir.glob(f"{sid}*.json")):
                if tf.name == f"{sid}.json" or tf.name.startswith(f"{sid}-"):
                    _copy_single(tf, f"todos/{tf.name}")

        index_entry: dict[str, Any] | None = None
        idx_file = proj_dir / "sessions-index.json"
        if idx_file.is_file():
            try:
                idx_doc = json.loads(idx_file.read_text(encoding="utf-8"))
                if isinstance(idx_doc, dict) and isinstance(idx_doc.get("entries"), list):
                    for ent in idx_doc["entries"]:
                        if isinstance(ent, dict) and ent.get("sessionId") == sid:
                            index_entry = ent
                            break
            except (OSError, json.JSONDecodeError):
                pass

        state: dict[str, Any] = {
            "vendor": "claude",
            "session_id": sid,
            "project_dir": str(proj_dir),
            "ledger_abs_path": str(ledger_path),
            "liveness": liveness.model_dump(),
            "index_entry": index_entry,
            "files": files_manifest,
        }
        atomic_write_0600(backup_dir / "source-state.json", json.dumps(state, indent=2) + "\n")
        return state

    def read_session(
        self,
        session_id: str,
        backup_dir: Path | None = None,
        allow_active: bool = False,
    ) -> tuple[SessionIR, list[DiagnosticWarning]]:
        claude_dir = self._claude_dir()
        warnings: list[DiagnosticWarning] = []

        if backup_dir is not None and (backup_dir / "source-state.json").is_file():
            state = json.loads((backup_dir / "source-state.json").read_text(encoding="utf-8"))
            sid = str(state["session_id"])
            liveness = LivenessReport.model_validate(state.get("liveness") or {"status": "IDLE"})
            if liveness.status != "IDLE" and not allow_active:
                raise PortSessionError(
                    "ERR_SOURCE_SESSION_ACTIVE",
                    f"Source Claude session '{sid}' is active ({liveness.status}).",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            read_ledger = backup_dir / "ledger" / f"{sid}.jsonl"
            proj_dir = Path(state.get("project_dir") or read_ledger.parent)
            index_entry = state.get("index_entry") if isinstance(state.get("index_entry"), dict) else {}
        else:
            sid, live_ledger = self._locate_session_file(session_id)
            liveness = self.check_liveness(sid, str(live_ledger))
            if liveness.status != "IDLE" and not allow_active:
                raise PortSessionError(
                    "ERR_SOURCE_SESSION_ACTIVE",
                    f"Source Claude session '{sid}' is active ({liveness.status}: {', '.join(liveness.signals)}).",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            proj_dir = live_ledger.parent
            index_entry = {}
            if backup_dir is not None:
                b_state = self.backup_source(sid, backup_dir, allow_active=allow_active)
                if isinstance(b_state.get("index_entry"), dict):
                    index_entry = b_state["index_entry"]
                read_ledger = backup_dir / "ledger" / f"{sid}.jsonl"
            else:
                read_ledger = live_ledger

        if liveness.status != "IDLE" and allow_active:
            warnings.append(
                DiagnosticWarning(
                    code="WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT",
                    severity="warning",
                    message=f"Snapshotted active Claude session '{sid}' ({liveness.status}) via --allow-active.",
                    item_ref=sid,
                )
            )
            if liveness.has_background_tasks:
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_ORPHAN_BACKGROUND_TASK",
                        severity="warning",
                        message=f"Active background task(s) in Claude session '{sid}' remain running in source harness.",
                        item_ref=sid,
                    )
                )

        records, dropped_events = _parse_jsonl_lines(read_ledger)
        if backup_dir is not None and dropped_events > 0 and read_ledger.is_file():
            clean_txt = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + ("\n" if records else "")
            atomic_write_0600(read_ledger, clean_txt)

        cli_version = ""
        sess_cwd = ""
        custom_title = ""
        plan_slug = ""
        for r in records:
            if isinstance(r.get("version"), str) and r["version"].strip():
                cli_version = r["version"].strip()
            if r.get("type") == "custom-title" and isinstance(r.get("customTitle"), str):
                custom_title = r["customTitle"].strip()
            if isinstance(r.get("slug"), str) and r["slug"].strip():
                plan_slug = r["slug"].strip()
            rcwd = r.get("cwd")
            if isinstance(rcwd, str) and rcwd:
                if r.get("type") == "user":
                    sess_cwd = rcwd
                elif not sess_cwd:
                    sess_cwd = rcwd

        if not custom_title:
            custom_title = str(index_entry.get("customTitle") or index_entry.get("summary") or "").strip()
        if not cli_version:
            cli_version = self.detect_cli_version() or "2.1.7"
        real_src_cwd = canonical_path(sess_cwd) if sess_cwd else canonical_path(os.getcwd())

        active_chain, pre_chain, checkpoints = _walk_active_dag(records)
        archival_turns, pre_model = _records_to_turns(pre_chain, warnings, emit_warnings=False)
        active_turns, active_model = _records_to_turns(active_chain, warnings, emit_warnings=True)

        tasks_src = (
            (backup_dir / "tasks")
            if (backup_dir is not None and (backup_dir / "tasks").is_dir())
            else (claude_dir / "tasks" / sid)
        )
        tasks = _read_claude_tasks_dir(tasks_src)

        plan_md: str | None = None
        if plan_slug:
            cand_plans: list[Path] = []
            for s_p in (Path(real_src_cwd) / ".claude" / "settings.local.json", Path(real_src_cwd) / ".claude" / "settings.json"):
                if s_p.is_file():
                    try:
                        s_doc = json.loads(s_p.read_text(encoding="utf-8"))
                        pdir = s_doc.get("plansDirectory") if isinstance(s_doc, dict) else None
                        if isinstance(pdir, str) and pdir.strip():
                            base_p = Path(pdir) if os.path.isabs(pdir) else (Path(real_src_cwd) / pdir)
                            cand_plans.append(base_p / f"{plan_slug}.md")
                    except (OSError, json.JSONDecodeError):
                        pass
            cand_plans.append(claude_dir / "plans" / f"{plan_slug}.md")
            for cp in cand_plans:
                if cp.is_file():
                    plan_md = cp.read_text(encoding="utf-8", errors="replace")
                    break

        source_effort: str | None = None
        for eff_p in (
            Path(real_src_cwd) / ".claude" / "settings.local.json",
            Path(real_src_cwd) / ".claude" / "settings.json",
            claude_dir / "settings.json",
        ):
            if eff_p.is_file():
                try:
                    edoc = json.loads(eff_p.read_text(encoding="utf-8"))
                    if isinstance(edoc, dict) and isinstance(edoc.get("effortLevel"), str) and edoc["effortLevel"].strip():
                        source_effort = edoc["effortLevel"].strip()
                        break
                except (OSError, json.JSONDecodeError):
                    pass

        del proj_dir
        ir = SessionIR(
            source_vendor="claude",
            source_cli_version=cli_version,
            session_id=sid,
            source_cwd_realpath=real_src_cwd,
            title=custom_title,
            source_model=active_model or pre_model,
            source_effort=source_effort,
            plan_markdown=plan_md,
            dropped_events=dropped_events,
            compaction_checkpoints=checkpoints,
            tasks=tasks,
            turns=active_turns,
            archival_pre_compaction_turns=archival_turns,
        )
        return ir, warnings

    def read_environment(
        self,
        session_ir: SessionIR,
        src_roots: GitRoots,
        opts: PortOptions,
    ) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]:
        claude_dir = self._claude_dir()
        wt = Path(canonical_path(src_roots.worktree_root))
        real_cwd = canonical_path(session_ir.source_cwd_realpath or opts.cwd_realpath)
        warnings: list[DiagnosticWarning] = []

        rules: list[RuleItem] = []
        for root_rel, r_scope in (
            ("CLAUDE.md", "workspace_root"),
            (".claude/CLAUDE.md", "workspace_root"),
            ("CLAUDE.local.md", "workspace_local"),
        ):
            rp = wt / root_rel
            if rp.is_file():
                raw = rp.read_text(encoding="utf-8", errors="replace")
                rules.append(
                    RuleItem(
                        logical_name=root_rel,
                        source_abs_path=str(rp),
                        rel_dir="",
                        body_markdown=raw,
                        sha256=_sha256_str(raw),
                        source_scope=r_scope,  # type: ignore[arg-type]
                        trigger="always_on",
                    )
                )

        if wt.is_dir():
            for d_root, dirs, fnames in os.walk(wt):
                dirs[:] = sorted(d for d in dirs if d not in _PRUNE_WALK_DIRS)
                cur_d = Path(d_root)
                if cur_d == wt:
                    continue
                rel_d = cur_d.relative_to(wt).as_posix()
                for sub_name in ("CLAUDE.md", "CLAUDE.local.md"):
                    sp = cur_d / sub_name
                    if sp.is_file():
                        raw = sp.read_text(encoding="utf-8", errors="replace")
                        rules.append(
                            RuleItem(
                                logical_name=f"{rel_d}/{sub_name}",
                                source_abs_path=str(sp),
                                rel_dir=rel_d,
                                body_markdown=raw,
                                sha256=_sha256_str(raw),
                                source_scope="workspace_subdir",
                                trigger="always_on",
                            )
                        )

        mod_rules_dir = wt / ".claude" / "rules"
        if mod_rules_dir.is_dir():
            for mp in sorted(mod_rules_dir.rglob("*.md")):
                if mp.name.startswith("ps-"):
                    continue
                raw = mp.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                raw_paths = meta.get("paths")
                globs = (
                    [str(g) for g in raw_paths if str(g).strip()]
                    if isinstance(raw_paths, list)
                    else ([str(raw_paths)] if isinstance(raw_paths, str) and raw_paths.strip() else [])
                )
                rules.append(
                    RuleItem(
                        logical_name=mp.relative_to(wt).as_posix(),
                        source_abs_path=str(mp),
                        rel_dir="",
                        body_markdown=body,
                        sha256=_sha256_str(raw),
                        source_scope="modular",
                        trigger="glob" if globs else "always_on",
                        globs=globs,
                        description=str(meta.get("description") or ""),
                    )
                )

        if opts.include_global_memory != "off":
            g_claude_md = claude_dir / "CLAUDE.md"
            if g_claude_md.is_file():
                raw = g_claude_md.read_text(encoding="utf-8", errors="replace")
                rules.append(
                    RuleItem(
                        logical_name="~/.claude/CLAUDE.md",
                        source_abs_path=str(g_claude_md),
                        body_markdown=raw,
                        sha256=_sha256_str(raw),
                        source_scope="global",
                        trigger="always_on",
                    )
                )
            g_rules_dir = claude_dir / "rules"
            if g_rules_dir.is_dir():
                for gp in sorted(g_rules_dir.rglob("*.md")):
                    if gp.name.startswith("ps-"):
                        continue
                    raw = gp.read_text(encoding="utf-8", errors="replace")
                    _, body = parse_frontmatter(raw)
                    rules.append(
                        RuleItem(
                            logical_name=f"~/.claude/rules/{gp.relative_to(g_rules_dir).as_posix()}",
                            source_abs_path=str(gp),
                            body_markdown=body,
                            sha256=_sha256_str(raw),
                            source_scope="global",
                            trigger="always_on",
                        )
                    )

        memories: list[MemoryItem] = []
        common_slug = encode_claude_project_slug(src_roots.common_repo_id_path)
        mem_dirs: list[Path] = []
        exact_mem = claude_dir / "projects" / common_slug / "memory"
        if exact_mem.is_dir():
            mem_dirs.append(exact_mem)
        for pd in find_claude_project_dirs(claude_dir, src_roots.common_repo_id_path):
            cand_m = pd / "memory"
            if cand_m.is_dir() and cand_m not in mem_dirs:
                mem_dirs.append(cand_m)

        seen_mem_names: set[str] = set()
        for mdir in mem_dirs:
            idx_md = mdir / "MEMORY.md"
            if idx_md.is_file() and "MEMORY.md" not in seen_mem_names:
                seen_mem_names.add("MEMORY.md")
                txt = idx_md.read_text(encoding="utf-8", errors="replace")
                memories.append(
                    MemoryItem(
                        logical_name="MEMORY.md",
                        content=txt,
                        sha256=_sha256_str(txt),
                        source_abs_path=str(idx_md),
                        kind="auto_index",
                        scope="repo_shared",
                    )
                )
            for tp in sorted(mdir.glob("*.md")):
                if tp.name == "MEMORY.md" or tp.name.startswith("ps-") or tp.name in seen_mem_names:
                    continue
                seen_mem_names.add(tp.name)
                txt = tp.read_text(encoding="utf-8", errors="replace")
                memories.append(
                    MemoryItem(
                        logical_name=tp.name,
                        content=txt,
                        sha256=_sha256_str(txt),
                        source_abs_path=str(tp),
                        kind="topic",
                        scope="repo_shared",
                    )
                )

        for ag_base, ag_scope in (
            (wt / ".claude" / "agent-memory", "subagent_project"),
            (wt / ".claude" / "agent-memory-local", "subagent_local"),
        ):
            if ag_base.is_dir():
                for ag_dir in sorted(d for d in ag_base.iterdir() if d.is_dir()):
                    for mf in sorted(ag_dir.rglob("*.md")):
                        txt = mf.read_text(encoding="utf-8", errors="replace")
                        memories.append(
                            MemoryItem(
                                logical_name=mf.relative_to(ag_dir).as_posix(),
                                content=txt,
                                sha256=_sha256_str(txt),
                                agent_name=ag_dir.name,
                                source_abs_path=str(mf),
                                kind="subagent",
                                scope=ag_scope,  # type: ignore[arg-type]
                            )
                        )

        if opts.include_global_memory != "off" and (claude_dir / "agent-memory").is_dir():
            for ag_dir in sorted(d for d in (claude_dir / "agent-memory").iterdir() if d.is_dir()):
                for mf in sorted(ag_dir.rglob("*.md")):
                    txt = mf.read_text(encoding="utf-8", errors="replace")
                    memories.append(
                        MemoryItem(
                            logical_name=f"agent-memory/{ag_dir.name}/{mf.relative_to(ag_dir).as_posix()}",
                            content=txt,
                            sha256=_sha256_str(txt),
                            agent_name=ag_dir.name,
                            source_abs_path=str(mf),
                            kind="global",
                            scope="global",
                        )
                    )

        def _collect_skills(skills_root: Path, cmds_root: Path, scope: str) -> list[SkillItem]:
            found: list[SkillItem] = []
            if skills_root.is_dir():
                for sk_d in sorted(d for d in skills_root.iterdir() if d.is_dir() and not d.name.startswith("ps-")):
                    sk_f = sk_d / "SKILL.md"
                    if not sk_f.is_file():
                        continue
                    raw = sk_f.read_text(encoding="utf-8", errors="replace")
                    meta, body = parse_frontmatter(raw)
                    found.append(
                        SkillItem(
                            name=str(meta.get("name") or sk_d.name),
                            scope=scope,  # type: ignore[arg-type]
                            source_dir=str(sk_d),
                            description=str(meta.get("description") or ""),
                            body_markdown=body,
                            sha256=_sha256_str(raw),
                            disable_model_invocation=bool(meta.get("disable-model-invocation", False)),
                            user_invocable=bool(meta.get("user-invocable", True)),
                            is_legacy_command=False,
                            extra_frontmatter=dict(meta),
                        )
                    )
            if cmds_root.is_dir():
                for cmd_f in sorted(cmds_root.rglob("*.md")):
                    if cmd_f.name.startswith("ps-"):
                        continue
                    rel_stem = cmd_f.relative_to(cmds_root).with_suffix("").as_posix().replace("/", "-")
                    raw = cmd_f.read_text(encoding="utf-8", errors="replace")
                    meta, body = parse_frontmatter(raw)
                    found.append(
                        SkillItem(
                            name=str(meta.get("name") or rel_stem),
                            scope=scope,  # type: ignore[arg-type]
                            source_dir="",
                            description=str(meta.get("description") or ""),
                            body_markdown=body,
                            sha256=_sha256_str(raw),
                            disable_model_invocation=bool(meta.get("disable-model-invocation", False)),
                            user_invocable=True,
                            is_legacy_command=True,
                            extra_frontmatter=dict(meta),
                        )
                    )
            return found

        skills = _collect_skills(wt / ".claude" / "skills", wt / ".claude" / "commands", "workspace")
        if opts.include_global_skills:
            skills.extend(_collect_skills(claude_dir / "skills", claude_dir / "commands", "global"))

        subagents: list[SubagentItem] = []
        ag_roots: list[tuple[Path, str]] = [(wt / ".claude" / "agents", "workspace")]
        if opts.include_global_skills:
            ag_roots.append((claude_dir / "agents", "global"))
        for ag_r, ag_sc in ag_roots:
            if not ag_r.is_dir():
                continue
            for af in sorted(ag_r.glob("*.md")):
                if af.name.startswith("ps-"):
                    continue
                raw = af.read_text(encoding="utf-8", errors="replace")
                meta, body = parse_frontmatter(raw)
                raw_tools = meta.get("tools")
                parsed_tools: list[str] | None = None
                if isinstance(raw_tools, str):
                    parsed_tools = [t.strip() for t in raw_tools.split(",") if t.strip()]
                elif isinstance(raw_tools, list):
                    parsed_tools = [str(t).strip() for t in raw_tools if str(t).strip()]
                raw_dis = meta.get("disallowedTools", meta.get("disallowed-tools"))
                dis_tools: list[str] = []
                if isinstance(raw_dis, str):
                    dis_tools = [t.strip() for t in raw_dis.split(",") if t.strip()]
                elif isinstance(raw_dis, list):
                    dis_tools = [str(t).strip() for t in raw_dis if str(t).strip()]
                subagents.append(
                    SubagentItem(
                        name=str(meta.get("name") or af.stem),
                        scope=ag_sc,  # type: ignore[arg-type]
                        description=str(meta.get("description") or ""),
                        body_markdown=body,
                        sha256=_sha256_str(raw),
                        tools=parsed_tools,
                        disallowed_tools=dis_tools,
                        model=str(meta["model"]) if isinstance(meta.get("model"), str) else None,
                        permission_mode=str(meta["permissionMode"])
                        if isinstance(meta.get("permissionMode"), str)
                        else None,
                    )
                )

        enabled_plugins_cfg: dict[str, bool] = {}
        for ep_cand in (
            claude_dir / "settings.json",
            wt / ".claude" / "settings.json",
            wt / ".claude" / "settings.local.json",
        ):
            if ep_cand.is_file():
                try:
                    ep_doc = json.loads(ep_cand.read_text(encoding="utf-8"))
                    if isinstance(ep_doc, dict) and isinstance(ep_doc.get("enabledPlugins"), dict):
                        for pk, pv in ep_doc["enabledPlugins"].items():
                            if isinstance(pv, bool):
                                enabled_plugins_cfg[str(pk)] = pv
                except (OSError, json.JSONDecodeError):
                    pass

        _CLAUDE_INTERNAL_PLUGIN_CONTAINERS = {"cache", "data", "marketplaces", "repos", "logs", "tmp"}
        _SENSITIVE_PLUGIN_ROOT_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".kube"})
        wt_real = Path(canonical_path(wt))

        def _is_unsafe_plugin_root(real_p: Path) -> bool:
            home_real = Path(canonical_path(Path.home()))
            if real_p == Path("/") or real_p == home_real:
                return True
            for sens in _SENSITIVE_PLUGIN_ROOT_NAMES:
                for sens_p in (home_real / sens, Path(canonical_path(home_real / sens))):
                    if real_p == sens_p or sens_p in real_p.parents:
                        return True
            return False

        def _looks_like_claude_plugin_dir(cand_d: Path) -> bool:
            has_manifest = (cand_d / ".claude-plugin" / "plugin.json").is_file() or (cand_d / "plugin.json").is_file()
            if has_manifest:
                return True
            if cand_d.name in _CLAUDE_INTERNAL_PLUGIN_CONTAINERS or cand_d.name.startswith("."):
                return False
            return any(
                (
                    (cand_d / "skills").is_dir(),
                    (cand_d / "commands").is_dir(),
                    (cand_d / "agents").is_dir(),
                    (cand_d / "hooks" / "hooks.json").is_file(),
                    (cand_d / "hooks.json").is_file(),
                    (cand_d / ".mcp.json").is_file(),
                    (cand_d / "mcp.json").is_file(),
                    (cand_d / "CLAUDE.md").is_file(),
                )
            )

        def _accept_plugin_dir(cand_d: Path, scope_kind: str) -> bool:
            if not cand_d.is_dir() or not _looks_like_claude_plugin_dir(cand_d):
                return False
            cand_real = Path(canonical_path(cand_d))
            if _is_unsafe_plugin_root(cand_real):
                return False
            if scope_kind == "workspace":
                return cand_real == wt_real or wt_real in cand_real.parents
            return True

        plugins: list[PluginItem] = []
        plug_roots: list[tuple[Path, str]] = [(wt / ".claude" / "plugins", "workspace")]
        if opts.import_user_plugins:
            plug_roots.append((claude_dir / "plugins", "global"))
        seen_plug_realpaths: set[str] = set()
        seen_plug_names: set[tuple[str, str]] = set()
        for pr_dir, p_sc in plug_roots:
            if not pr_dir.is_dir():
                continue
            cand_plug_dirs: list[Path] = []
            inst_manifest = pr_dir / "installed_plugins.json"
            if inst_manifest.is_file():
                try:
                    inst_doc = json.loads(inst_manifest.read_text(encoding="utf-8"))
                    raw_plugs = inst_doc.get("plugins") if isinstance(inst_doc, dict) else None
                    if isinstance(raw_plugs, dict):
                        for plug_key, entries in sorted(raw_plugs.items()):
                            if enabled_plugins_cfg.get(str(plug_key)) is False:
                                continue
                            entry_list = entries if isinstance(entries, list) else ([entries] if isinstance(entries, dict) else [])
                            valid_for_key: list[Path] = []
                            for ent in entry_list:
                                if not isinstance(ent, dict) or not isinstance(ent.get("installPath"), str):
                                    continue
                                if p_sc == "global" and ent.get("scope") in ("project", "local") and "projectPath" in ent:
                                    proj_raw = ent.get("projectPath")
                                    if not isinstance(proj_raw, str) or not proj_raw.strip():
                                        continue
                                    if canonical_path(Path(proj_raw.strip()).expanduser()) != str(wt_real):
                                        continue
                                ip = Path(ent["installPath"]).expanduser()
                                if _accept_plugin_dir(ip, p_sc):
                                    valid_for_key.append(ip)
                            if valid_for_key:
                                cand_plug_dirs.append(valid_for_key[-1])
                except (OSError, json.JSONDecodeError):
                    pass
            for d in sorted(x for x in pr_dir.iterdir() if x.is_dir()):
                if _accept_plugin_dir(d, p_sc):
                    cand_plug_dirs.append(d)

            for pd in cand_plug_dirs:
                pd_real = canonical_path(pd)
                if pd_real in seen_plug_realpaths:
                    continue
                manifest_p = pd / ".claude-plugin" / "plugin.json"
                if not manifest_p.is_file():
                    manifest_p = pd / "plugin.json"
                p_name = pd.name
                if manifest_p.is_file():
                    try:
                        pdoc = json.loads(manifest_p.read_text(encoding="utf-8"))
                        if isinstance(pdoc, dict) and isinstance(pdoc.get("name"), str) and pdoc["name"].strip():
                            p_name = pdoc["name"].strip()
                    except (OSError, json.JSONDecodeError):
                        pass
                if (p_sc, p_name) in seen_plug_names:
                    continue
                seen_plug_realpaths.add(pd_real)
                seen_plug_names.add((p_sc, p_name))
                p_skills = _collect_skills(pd / "skills", pd / "commands", p_sc)
                p_hooks: list[HookItem] = []
                for hp in (pd / "hooks" / "hooks.json", pd / "hooks.json"):
                    if hp.is_file():
                        try:
                            hdoc = json.loads(hp.read_text(encoding="utf-8"))
                            h_root = hdoc.get("hooks", hdoc) if isinstance(hdoc, dict) else {}
                            p_hooks.extend(_parse_hooks_from_doc(h_root, plugin_root_dir=str(pd)))
                        except (OSError, json.JSONDecodeError):
                            pass
                p_mcps: list[MCPServerItem] = []
                for mp in (pd / ".mcp.json", pd / "mcp.json"):
                    if mp.is_file():
                        try:
                            mdoc = json.loads(mp.read_text(encoding="utf-8"))
                            m_root = mdoc.get("mcpServers", mdoc) if isinstance(mdoc, dict) else {}
                            p_mcps.extend(
                                _parse_mcp_servers_from_doc(
                                    m_root,
                                    "workspace" if p_sc == "workspace" else "global_user",
                                    plugin_root_dir=str(pd),
                                )
                            )
                        except (OSError, json.JSONDecodeError):
                            pass
                p_rules = ""
                if (pd / "CLAUDE.md").is_file():
                    p_rules = (pd / "CLAUDE.md").read_text(encoding="utf-8", errors="replace")
                plugins.append(
                    PluginItem(
                        name=p_name,
                        scope=p_sc,  # type: ignore[arg-type]
                        source_dir=str(pd),
                        rules_markdown=p_rules,
                        sha256=_sha256_str(f"{p_name}:{pd}:{len(p_skills)}:{len(p_hooks)}:{len(p_mcps)}"),
                        skills=p_skills,
                        hooks=p_hooks,
                        mcp_servers=p_mcps,
                    )
                )

        # Settings, 5-tier permissions, & hooks
        default_mode = ""
        net_restricted = False
        add_dirs: list[str] = []
        perm_rules: list[PermissionRule] = []
        hooks: list[HookItem] = []

        g_settings = claude_dir / "settings.json"
        if g_settings.is_file():
            try:
                gs_doc = json.loads(g_settings.read_text(encoding="utf-8"))
                g_perms = gs_doc.get("permissions") if isinstance(gs_doc, dict) else None
                if isinstance(g_perms, dict) and isinstance(g_perms.get("defaultMode"), str):
                    default_mode = g_perms["defaultMode"]
            except (OSError, json.JSONDecodeError):
                pass

        for sp in (wt / ".claude" / "settings.json", wt / ".claude" / "settings.local.json"):
            if not sp.is_file():
                continue
            try:
                sdoc = json.loads(sp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(sdoc, dict):
                continue
            p_obj = sdoc.get("permissions")
            if isinstance(p_obj, dict):
                if isinstance(p_obj.get("defaultMode"), str) and p_obj["defaultMode"].strip():
                    default_mode = p_obj["defaultMode"].strip()
                if isinstance(p_obj.get("additionalDirectories"), list):
                    for ad in p_obj["additionalDirectories"]:
                        if isinstance(ad, str) and ad.strip() and ad.strip() not in add_dirs:
                            add_dirs.append(ad.strip())
                for dec_k in ("deny", "ask", "allow"):
                    raw_l = p_obj.get(dec_k)
                    if isinstance(raw_l, list):
                        for expr_s in raw_l:
                            if isinstance(expr_s, str):
                                pr = _parse_claude_permission_str(dec_k, expr_s)  # type: ignore[arg-type]
                                if pr is not None and pr not in perm_rules:
                                    perm_rules.append(pr)
            sb_obj = sdoc.get("sandbox")
            if isinstance(sb_obj, dict) and sb_obj.get("networkRestricted") is True:
                net_restricted = True
            hooks.extend(_parse_hooks_from_doc(sdoc.get("hooks")))

        tier_map: dict[str, SecurityTier] = {
            "plan": 0,
            "default": 1,
            "dontAsk": 1,
            "acceptEdits": 2,
            "auto": 3,
            "bypassPermissions": 4,
        }
        perm_profile = PermissionProfile(
            tier=tier_map.get(default_mode, 1),
            network_restricted=net_restricted,
            additional_dirs=add_dirs,
            rules=perm_rules,
        )

        # MCP servers: .mcp.json (workspace) + ~/.claude.json (local_project + opt-in global_user)
        mcp_servers: list[MCPServerItem] = []
        ws_mcp = wt / ".mcp.json"
        if ws_mcp.is_file():
            try:
                wdoc = json.loads(ws_mcp.read_text(encoding="utf-8"))
                m_obj = wdoc.get("mcpServers", wdoc) if isinstance(wdoc, dict) else {}
                mcp_servers.extend(_parse_mcp_servers_from_doc(m_obj, "workspace"))
            except (OSError, json.JSONDecodeError):
                pass

        user_cl_json = Path.home() / ".claude.json"
        if user_cl_json.is_file():
            try:
                udoc = json.loads(user_cl_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                udoc = {}
            if isinstance(udoc, dict):
                proj_map = udoc.get("projects")
                if isinstance(proj_map, dict):
                    seen_local: set[str] = set()
                    for cand_key in (real_cwd, str(wt)):
                        p_cfg = proj_map.get(cand_key)
                        if isinstance(p_cfg, dict):
                            for item in _parse_mcp_servers_from_doc(p_cfg.get("mcpServers"), "local_project"):
                                if item.name not in seen_local:
                                    seen_local.add(item.name)
                                    mcp_servers.append(item)
                if opts.include_user_mcp:
                    mcp_servers.extend(_parse_mcp_servers_from_doc(udoc.get("mcpServers"), "global_user"))

        tasks_list = list(session_ir.tasks) or _read_claude_tasks_dir(claude_dir / "tasks" / session_ir.session_id)
        bundle = EnvironmentBundle(
            source_vendor="claude",
            source_session_id=session_ir.session_id,
            src_roots=src_roots,
            source_model=session_ir.source_model,
            source_effort=session_ir.source_effort,
            tasks=tasks_list,
            plan_markdown=session_ir.plan_markdown,
            rules=rules,
            memories=memories,
            skills=skills,
            subagents=subagents,
            plugins=plugins,
            hooks=hooks,
            mcp_servers=mcp_servers,
            permissions=perm_profile,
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
        r1 = translate_rules_and_memories(bundle, "claude", dst_roots, target_cwd, ids, tx, opts)
        r2 = compile_skills_subagents_plugins(bundle, "claude", dst_roots, ids, tx, opts)
        r3 = translate_mcp_and_permissions(bundle, "claude", dst_roots, target_cwd, ids, tx, opts)
        all_hooks = [*bundle.hooks, *r2.generated_hooks, *r3.generated_hooks]
        r4 = translate_hooks(all_hooks, bundle.source_vendor, "claude", dst_roots, r3.mcp_server_map, ids, tx, opts)

        merged = EnvWriteResult()
        for part in (r1, r2, r3, r4):
            merged.manifest_items.extend(part.manifest_items)
            merged.warnings.extend(part.warnings)
            merged.cli_flags.extend(part.cli_flags)
            for ep in part.ephemeral_paths:
                if ep not in merged.ephemeral_paths:
                    merged.ephemeral_paths.append(ep)
            for ap in part.agy_plugin_ids:
                if ap not in merged.agy_plugin_ids:
                    merged.agy_plugin_ids.append(ap)
            merged.mcp_server_map.update(part.mcp_server_map)
        merged.generated_hooks.extend([*r2.generated_hooks, *r3.generated_hooks])
        return merged

    def _synthesize_jsonl_records(
        self,
        normalized_turns: list[IRTurn],
        target_cwd: str,
        session_id: str,
        title: str,
        cli_version: str,
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        prev_uuid: str | None = None

        def _append_msg(role: str, content: str | list[dict[str, Any]], ts: str, stop_reason: str | None = None) -> None:
            nonlocal prev_uuid
            uid = generate_uuid4()
            if role == "user":
                msg_body: dict[str, Any] = {"role": "user", "content": content}
            else:
                msg_body = {
                    "id": f"msg_{uid.replace('-', '')[:24]}",
                    "type": "message",
                    "role": "assistant",
                    "model": "<synthetic>",
                    "content": content,
                    "stop_reason": stop_reason or "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                }
            rec: dict[str, Any] = {
                "parentUuid": prev_uuid,
                "isSidechain": False,
                "userType": "external",
                "cwd": target_cwd,
                "sessionId": session_id,
                "version": cli_version,
                "type": role,
                "message": msg_body,
                "uuid": uid,
                "timestamp": ts or "1970-01-01T00:00:00Z",
            }
            records.append(rec)
            prev_uuid = uid

        for t_idx, turn in enumerate(normalized_turns):
            ts = turn.timestamp or "1970-01-01T00:00:00Z"
            u_text = turn.user_text if turn.user_text.strip() else "[Ported session: user prompt]"
            _append_msg("user", u_text, ts)

            steps = list(turn.steps)
            if not steps:
                steps = [IRAssistantStep(text="[Ported session: turn completed]", tool_pairs=[])]

            for s_idx, step in enumerate(steps):
                asst_blocks: list[dict[str, Any]] = []
                if step.text.strip():
                    asst_blocks.append({"type": "text", "text": step.text})

                mapped_pairs: list[tuple[IRToolPair, str]] = []
                for p_idx, pair in enumerate(step.tool_pairs):
                    if _TOOLU_ID_RE.match(pair.call_id):
                        tid = pair.call_id
                    else:
                        digest24 = _sha256_str(f"{session_id}:{t_idx}:{s_idx}:{p_idx}:{pair.call_id}")[:24]
                        tid = f"toolu_{digest24}"
                    mapped_pairs.append((pair, tid))
                    asst_blocks.append(
                        {
                            "type": "tool_use",
                            "id": tid,
                            "name": pair.tool_name or "tool",
                            "input": dict(pair.arguments),
                        }
                    )

                if not asst_blocks:
                    asst_blocks.append({"type": "text", "text": "[Ported session: reasoning step completed]"})

                _append_msg("assistant", asst_blocks, ts, stop_reason="tool_use" if mapped_pairs else "end_turn")

                if mapped_pairs:
                    tr_blocks: list[dict[str, Any]] = []
                    for pair, tid in mapped_pairs:
                        out_str = pair.output_text
                        if not out_str:
                            out_str = (
                                f"[Ported session: self-contained {pair.tool_name} completed]"
                                if pair.call_kind == "builtin_self_contained"
                                else "[OK]"
                            )
                        tr_blocks.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tid,
                                "content": out_str,
                                "is_error": pair.status in ("error", "interrupted_repaired"),
                            }
                        )
                    _append_msg("user", tr_blocks, ts)
                    if s_idx == len(steps) - 1:
                        _append_msg(
                            "assistant",
                            [{"type": "text", "text": "[Ported session: tool step completed prior to next input]"}],
                            ts,
                            stop_reason="end_turn",
                        )

        if title.strip():
            records.append(
                {
                    "type": "custom-title",
                    "customTitle": title.strip(),
                    "sessionId": session_id,
                }
            )
        return records

    def _validate_claude_ledger(
        self,
        ledger_path: Path,
        target_cwd: str,
        session_id: str,
        index_path: Path | None,
    ) -> None:
        if not ledger_path.is_file():
            raise ValueError(f"Synthesized Claude ledger missing at '{ledger_path}'.")
        mode = stat.S_IMODE(ledger_path.stat().st_mode)
        if mode != 0o600:
            raise ValueError(f"Synthesized Claude ledger mode {oct(mode)} != 0o600.")

        raw_lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not raw_lines:
            raise ValueError("Synthesized Claude ledger is empty.")

        parsed_lines: list[dict[str, Any]] = []
        for idx_l, ln in enumerate(raw_lines):
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON at line {idx_l + 1}: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError(f"Non-object JSON record at line {idx_l + 1}.")
            parsed_lines.append(obj)

        msg_recs = [r for r in parsed_lines if r.get("type") in ("user", "assistant")]
        if len(msg_recs) < 2:
            raise ValueError("Synthesized Claude ledger must contain at least 1 user + 1 assistant turn.")
        if msg_recs[0].get("parentUuid") is not None:
            raise ValueError("Line 0 message parentUuid must be null.")
        if msg_recs[0].get("type") != "user":
            raise ValueError("First message record must be role 'user'.")
        if msg_recs[-1].get("type") != "assistant":
            raise ValueError("Final message record must be role 'assistant'.")

        open_tool_ids: list[str] = []
        for idx_m, rec in enumerate(msg_recs):
            if idx_m > 0:
                if rec.get("parentUuid") != msg_recs[idx_m - 1].get("uuid"):
                    raise ValueError(f"Broken parentUuid chain at message index {idx_m}.")
                if rec.get("type") == msg_recs[idx_m - 1].get("type"):
                    raise ValueError(f"Same-role adjacency ('{rec.get('type')}') at message index {idx_m}.")
            if rec.get("sessionId") != session_id:
                raise ValueError(f"Mismatched sessionId '{rec.get('sessionId')}' != '{session_id}'.")
            if rec.get("cwd") != target_cwd:
                raise ValueError(f"Mismatched cwd '{rec.get('cwd')}' != '{target_cwd}'.")

            msg = rec.get("message")
            if not isinstance(msg, dict):
                raise ValueError(f"Missing message dict at index {idx_m}.")
            content = msg.get("content")
            if content is None or content == "" or content == []:
                raise ValueError(f"Empty content in message index {idx_m}.")

            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        raise ValueError(f"Non-dict content block at index {idx_m}.")
                    btype = blk.get("type")
                    if btype in ("thinking", "redacted_thinking"):
                        if not isinstance(blk.get("signature"), str) or not blk.get("signature"):
                            raise ValueError("Unsigned thinking block in synthesized Claude ledger.")

            if rec.get("type") == "assistant":
                if open_tool_ids:
                    raise ValueError(f"Unpaired tool_use IDs {open_tool_ids} before assistant message {idx_m}.")
                if isinstance(content, list):
                    for blk in content:
                        if blk.get("type") == "tool_use":
                            tid = blk.get("id")
                            if not isinstance(tid, str) or not tid.strip():
                                raise ValueError("Empty tool_use.id in assistant message.")
                            open_tool_ids.append(tid)
            else:
                if open_tool_ids:
                    if not isinstance(content, list):
                        raise ValueError("Expected tool_result list following assistant tool_use.")
                    tr_ids = [str(b.get("tool_use_id") or "") for b in content if b.get("type") == "tool_result"]
                    if tr_ids != open_tool_ids:
                        raise ValueError(f"1:1 tool_use_id bijection mismatch: {tr_ids} != {open_tool_ids}.")
                    open_tool_ids = []
                elif isinstance(content, list) and any(b.get("type") == "tool_result" for b in content):
                    raise ValueError(f"Orphan tool_result at message index {idx_m}.")

        if open_tool_ids:
            raise ValueError(f"Dangling unpaired tool_use IDs at EOF: {open_tool_ids}.")

        if index_path is not None:
            if not index_path.is_file():
                raise ValueError(f"Missing sessions-index.json at '{index_path}'.")
            idx_doc = json.loads(index_path.read_text(encoding="utf-8"))
            if not isinstance(idx_doc, dict) or not isinstance(idx_doc.get("entries"), list):
                raise ValueError("Malformed sessions-index.json structure.")
            if not any(isinstance(e, dict) and e.get("sessionId") == session_id for e in idx_doc["entries"]):
                raise ValueError(f"Target session '{session_id}' missing from sessions-index.json.")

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
        real_wt = canonical_path(target_wt)
        real_cwd = canonical_path(target_cwd)
        warnings: list[DiagnosticWarning] = []

        if not opts.dry_run:
            ps_root = Path(real_wt) / ".port_session"
            tx.record_created_dir(ps_root)
            tx.record_created_dir(capsule_path.parent)
            tx.write_created_file(capsule_path, capsule_md, mode=0o600)
            ensure_dir_0700(ps_root)
            ensure_dir_0700(capsule_path.parent)
            _register_exclude_paths(real_wt, real_cwd, ids.port_id, [], opts.commit_env, tx, opts.dry_run)

        if opts.strategy == "capsule":
            if tx.journal is not None and not opts.dry_run:
                tx.journal.source_disposition.target_injected_turns = 0
                tx._flush()
            return SessionWriteResult(
                target_session_id=ids.target_session_id,
                strategy_executed="capsule",
                injected_turns=0,
                warnings=warnings,
            )

        handoff_note = (
            f"[Ported Session Handoff ({ids.port_id})] Context capsule is active via "
            f"--append-system-prompt-file ({capsule_path})."
        )
        norm_turns = normalize_turns_for_target(tail_turns, "claude", handoff_note)
        cli_ver = self.detect_cli_version() or "2.1.7"

        claude_dir = self._claude_dir()
        slug = encode_claude_project_slug(real_cwd)
        existing_proj_dirs = find_claude_project_dirs(claude_dir, real_cwd)

        if len(slug) <= 200 or existing_proj_dirs:
            proj_dir = existing_proj_dirs[0] if existing_proj_dirs else (claude_dir / "projects" / slug)
            ledger_path = proj_dir / f"{ids.target_session_id}.jsonl"
            idx_path: Path | None = proj_dir / "sessions-index.json"
            resume_arg = ids.target_session_id
        else:
            proj_dir = tx.archive_root / "claude-bootstrap"
            ledger_path = proj_dir / f"{ids.target_session_id}.jsonl"
            idx_path = None
            resume_arg = str(ledger_path)
            warnings.append(
                DiagnosticWarning(
                    code="INFO_CLAUDE_LONG_PATH_DIRECT_RESUME",
                    severity="info",
                    message=(
                        f"Target CWD slug exceeds 200 chars; staged bootstrap ledger for direct "
                        f"'claude --resume {ledger_path}'."
                    ),
                    item_ref=str(ledger_path),
                )
            )

        if opts.dry_run:
            return SessionWriteResult(
                target_session_id=ids.target_session_id,
                strategy_executed="hybrid",
                injected_turns=len(norm_turns),
                ledger_abs_path=str(ledger_path),
                bootstrap_resume_arg=resume_arg,
                warnings=warnings,
            )

        orig_idx_bytes = idx_path.read_bytes() if (idx_path is not None and idx_path.is_file()) else None
        orig_idx_mode = (
            stat.S_IMODE(idx_path.stat().st_mode) if (idx_path is not None and idx_path.is_file()) else 0o600
        )

        try:
            synth_recs = self._synthesize_jsonl_records(
                norm_turns,
                real_cwd,
                ids.target_session_id,
                scrubbed_ir.title,
                cli_ver,
            )
            payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in synth_recs) + "\n"
            ensure_dir_0700(proj_dir)
            ledger_sha = atomic_write_0600(ledger_path, payload)

            if idx_path is not None:
                mtime_ms = int(ledger_path.stat().st_mtime_ns // 1_000_000)
                _upsert_sessions_index(
                    proj_dir,
                    ids.target_session_id,
                    {
                        "sessionId": ids.target_session_id,
                        "fullPath": str(ledger_path),
                        "fileMtime": mtime_ms,
                        "customTitle": scrubbed_ir.title or f"ported-{ids.port_id}",
                        "projectPath": real_cwd,
                        "isSidechain": False,
                    },
                )

            self._validate_claude_ledger(ledger_path, real_cwd, ids.target_session_id, idx_path)
        except Exception as exc:  # noqa: BLE001
            ledger_path.unlink(missing_ok=True)
            if idx_path is not None:
                if orig_idx_bytes is not None:
                    atomic_write_0600(idx_path, orig_idx_bytes)
                    os.chmod(idx_path, orig_idx_mode)
                else:
                    idx_path.unlink(missing_ok=True)

            reason = str(exc)
            warnings.append(
                DiagnosticWarning(
                    code="WARN_HYBRID_DOWNGRADED_TO_CAPSULE",
                    severity="warning",
                    message=f"Claude hybrid ledger read-back validation failed ({reason}); downgraded to capsule.",
                    item_ref=ids.target_session_id,
                )
            )
            if tx.journal is not None:
                tx.journal.source_disposition.target_injected_turns = 0
                tx._flush()
            return SessionWriteResult(
                target_session_id=ids.target_session_id,
                strategy_executed="capsule",
                fallback_reason=reason,
                injected_turns=0,
                warnings=warnings,
            )

        if tx.journal is not None:
            tx.journal.source_disposition.target_injected_turns = len(norm_turns)
            tx._flush()

        return SessionWriteResult(
            target_session_id=ids.target_session_id,
            strategy_executed="hybrid",
            injected_turns=len(norm_turns),
            ledger_abs_path=str(ledger_path),
            ledger_sha256=ledger_sha,
            bootstrap_resume_arg=resume_arg,
            warnings=warnings,
        )

    def validate_target(
        self,
        session_res: SessionWriteResult,
        env_res: EnvWriteResult,
        capsule_path: Path,
        target_wt: str,
        target_cwd: str,
    ) -> None:
        real_wt = Path(canonical_path(target_wt))
        real_cwd = canonical_path(target_cwd)

        try:
            if not capsule_path.is_file() or not capsule_path.read_text(encoding="utf-8").strip():
                raise ValueError(f"Capsule file missing or empty at '{capsule_path}'.")

            if session_res.strategy_executed == "hybrid":
                if not session_res.ledger_abs_path:
                    raise ValueError("Hybrid Claude session result missing ledger_abs_path.")
                lp = Path(session_res.ledger_abs_path)
                is_bootstrap = lp.parent.name == "claude-bootstrap"
                idx_p = None if is_bootstrap else (lp.parent / "sessions-index.json")
                self._validate_claude_ledger(lp, real_cwd, session_res.target_session_id, idx_p)

            mcp_files: list[Path] = []
            if (real_wt / ".mcp.json").is_file():
                mcp_files.append(real_wt / ".mcp.json")
            for idx_f, fl in enumerate(env_res.cli_flags):
                if fl == "--mcp-config" and idx_f + 1 < len(env_res.cli_flags):
                    ep = Path(env_res.cli_flags[idx_f + 1])
                    if ep.is_file():
                        mcp_files.append(ep)

            for mf in mcp_files:
                mdoc = json.loads(mf.read_text(encoding="utf-8"))
                if not isinstance(mdoc, dict):
                    raise ValueError(f"Invalid MCP JSON object in '{mf}'.")
                srvs = mdoc.get("mcpServers", {})
                if not isinstance(srvs, dict):
                    raise ValueError(f"'mcpServers' in '{mf}' must be a JSON object.")
                for s_name, s_cfg in srvs.items():
                    if not isinstance(s_cfg, dict):
                        raise ValueError(f"MCP server '{s_name}' in '{mf}' must be a JSON object.")
                    if "url" in s_cfg and s_cfg.get("type") not in ("http", "sse", "ws"):
                        raise ValueError(
                            f"MCP server '{s_name}' in '{mf}' defines 'url' without mandatory 'type' ('http'|'sse'|'ws')."
                        )

            settings_files: list[Path] = []
            if (real_wt / ".claude" / "settings.local.json").is_file():
                settings_files.append(real_wt / ".claude" / "settings.local.json")
            for idx_f, fl in enumerate(env_res.cli_flags):
                if fl == "--settings" and idx_f + 1 < len(env_res.cli_flags):
                    sp = Path(env_res.cli_flags[idx_f + 1])
                    if sp.is_file():
                        settings_files.append(sp)
            for sf in settings_files:
                sdoc = json.loads(sf.read_text(encoding="utf-8"))
                if not isinstance(sdoc, dict):
                    raise ValueError(f"Settings file '{sf}' must be a JSON object.")
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, PortSessionError):
                raise
            raise PortSessionError(
                "ERR_TARGET_VALIDATION_FAILED",
                f"Claude target validation failed: {exc}",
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
        del session_ir, target_cwd
        existing_prompt_files: list[Path] = []
        other_flags: list[str] = []
        idx = 0
        while idx < len(env_res.cli_flags):
            tok = env_res.cli_flags[idx]
            if tok == "--append-system-prompt-file" and idx + 1 < len(env_res.cli_flags):
                existing_prompt_files.append(Path(env_res.cli_flags[idx + 1]))
                idx += 2
            else:
                other_flags.append(tok)
                idx += 1

        if existing_prompt_files:
            parts: list[str] = []
            for pf in existing_prompt_files:
                if pf.is_file():
                    txt = pf.read_text(encoding="utf-8", errors="replace").strip()
                    if txt:
                        parts.append(txt)
            if capsule_path.is_file():
                cap_txt = capsule_path.read_text(encoding="utf-8", errors="replace").strip()
                if cap_txt:
                    parts.append(cap_txt)
            merged_dir = existing_prompt_files[0].parent
            merged_file = merged_dir / f"merged-system-prompt-{ids.port_id}.md"
            if not opts.dry_run:
                ensure_dir_0700(merged_dir)
                atomic_write_0600(merged_file, "\n\n---\n\n".join(parts) + "\n")
            if str(merged_file) not in env_res.ephemeral_paths:
                env_res.ephemeral_paths.append(str(merged_file))
            prompt_file_arg = str(merged_file)
        else:
            prompt_file_arg = str(capsule_path)

        if opts.expose_archive:
            arch_dir = str(Path.home() / ".port_session" / "archives" / ids.port_uuid)
            if arch_dir not in other_flags:
                other_flags.extend(["--add-dir", arch_dir])

        if session_res.strategy_executed == "hybrid":
            resume_target = session_res.bootstrap_resume_arg or session_res.target_session_id
            return [
                "claude",
                "--resume",
                resume_target,
                "--append-system-prompt-file",
                prompt_file_arg,
                *other_flags,
            ]

        return [
            "claude",
            "--session-id",
            ids.target_session_id,
            "--append-system-prompt-file",
            prompt_file_arg,
            *other_flags,
            f"Session ported ({ids.port_id}). Review the injected context capsule and confirm readiness.",
        ]

    def cleanup_target_session(
        self,
        journal: RollbackJournalV2,
        force: bool = False,
    ) -> list[DiagnosticWarning]:
        claude_dir = self._claude_dir()
        target_sid = journal.source_disposition.target_session_id
        expected_turns = journal.source_disposition.target_injected_turns
        real_workdir = canonical_path(journal.workdir_realpath)
        slug = encode_claude_project_slug(real_workdir)
        warnings: list[DiagnosticWarning] = []

        candidates: list[Path] = []
        projects_dir = claude_dir / "projects"
        if projects_dir.is_dir():
            if len(slug) <= 200:
                p_exact = projects_dir / slug / f"{target_sid}.jsonl"
                if p_exact.is_file():
                    candidates.append(p_exact)
            for p_glob in sorted(projects_dir.glob(f"{slug[:200]}*/{target_sid}.jsonl")):
                if p_glob not in candidates:
                    candidates.append(p_glob)
            for p_any in sorted(projects_dir.glob(f"*/{target_sid}.jsonl")):
                if p_any not in candidates:
                    candidates.append(p_any)

        for target_jsonl in candidates:
            if not target_jsonl.is_file():
                continue
            if not force:
                recs, _ = _parse_jsonl_lines(target_jsonl)
                user_turn_count = 0
                for r in recs:
                    if r.get("type") != "user" or r.get("isSidechain") is True or r.get("isCompactSummary") is True:
                        continue
                    mc = r.get("message", {}).get("content") if isinstance(r.get("message"), dict) else None
                    if isinstance(mc, list) and mc and all(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in mc
                    ):
                        continue
                    user_turn_count += 1
                if user_turn_count > expected_turns:
                    warnings.append(
                        DiagnosticWarning(
                            code="WARN_TARGET_SESSION_MODIFIED_PRESERVED",
                            severity="warning",
                            message=(
                                f"Preserved modified target Claude session '{target_sid}' "
                                f"({user_turn_count} turns > {expected_turns} injected; pass --force to delete)."
                            ),
                            item_ref=str(target_jsonl),
                        )
                    )
                    return warnings

            proj_d = target_jsonl.parent
            target_jsonl.unlink(missing_ok=True)
            if (proj_d / target_sid).is_dir():
                shutil.rmtree(proj_d / target_sid, ignore_errors=True)
            _prune_sessions_index(proj_d, target_sid)

        for extra_d in (claude_dir / "tasks" / target_sid, claude_dir / "file-history" / target_sid):
            if extra_d.is_dir():
                shutil.rmtree(extra_d, ignore_errors=True)
        todos_d = claude_dir / "todos"
        if todos_d.is_dir():
            for tf in sorted(todos_d.glob(f"{target_sid}*.json")):
                if tf.name == f"{target_sid}.json" or tf.name.startswith(f"{target_sid}-"):
                    tf.unlink(missing_ok=True)

        bootstrap_jsonl = (
            Path.home() / ".port_session" / "archives" / journal.port_uuid / "claude-bootstrap" / f"{target_sid}.jsonl"
        )
        bootstrap_jsonl.unlink(missing_ok=True)
        return warnings

    def dispose_source(
        self,
        session_id: str,
        mode: DispositionMode,
        archived_sources_root: Path,
        opts: PortOptions,
    ) -> tuple[str | None, list[DiagnosticWarning]]:
        if mode == "keep":
            return None, []

        sid, ledger_path = self._locate_session_file(session_id)
        claude_dir = self._claude_dir()
        proj_dir = ledger_path.parent

        if opts.dry_run:
            return (str(archived_sources_root / "claude" / sid) if mode == "archive" else None), []

        removed_index = _prune_sessions_index(proj_dir, sid)
        sub_dir = proj_dir / sid
        tasks_dir = claude_dir / "tasks" / sid
        fh_dir = claude_dir / "file-history" / sid
        todos_dir = claude_dir / "todos"
        todo_files = (
            [
                tf
                for tf in sorted(todos_dir.glob(f"{sid}*.json"))
                if tf.name == f"{sid}.json" or tf.name.startswith(f"{sid}-")
            ]
            if todos_dir.is_dir()
            else []
        )

        if mode == "archive":
            dest_root = ensure_dir_0700(archived_sources_root / "claude" / sid)
            items_dir = ensure_dir_0700(dest_root / "items")
            moved_records: list[dict[str, Any]] = []

            def _move_path(src_p: Path, rel_name: str, is_dir: bool) -> None:
                if is_dir and not src_p.is_dir():
                    return
                if not is_dir and not src_p.is_file():
                    return
                dst_p = items_dir / rel_name
                ensure_dir_0700(dst_p.parent)
                if dst_p.exists():
                    if dst_p.is_dir():
                        shutil.rmtree(dst_p)
                    else:
                        dst_p.unlink()
                shutil.move(str(src_p), str(dst_p))
                moved_records.append(
                    {
                        "rel_path": rel_name,
                        "orig_abs_path": str(src_p),
                        "is_dir": is_dir,
                    }
                )

            _move_path(ledger_path, f"ledger/{sid}.jsonl", is_dir=False)
            _move_path(sub_dir, "session_dir", is_dir=True)
            _move_path(tasks_dir, "tasks", is_dir=True)
            _move_path(fh_dir, "file_history", is_dir=True)
            for tf in todo_files:
                _move_path(tf, f"todos/{tf.name}", is_dir=False)

            origin_doc = {
                "vendor": "claude",
                "session_id": sid,
                "project_dir": str(proj_dir),
                "index_entry": removed_index,
                "moved": moved_records,
            }
            atomic_write_0600(dest_root / "origin.json", json.dumps(origin_doc, indent=2) + "\n")
            return str(dest_root), []

        # mode == "delete" (never touches proj_dir / "memory"!)
        ledger_path.unlink(missing_ok=True)
        for d_rm in (sub_dir, tasks_dir, fh_dir):
            if d_rm.is_dir():
                shutil.rmtree(d_rm)
        for tf in todo_files:
            tf.unlink(missing_ok=True)
        return None, []

    def restore_source(
        self,
        disp: SourceDispositionJournal,
        strict_db_restore: bool = False,
    ) -> list[DiagnosticWarning]:
        del strict_db_restore
        if disp.mode == "keep":
            return []

        warnings: list[DiagnosticWarning] = []
        arch_dir = Path(disp.archived_source_dir) if disp.archived_source_dir else None

        if arch_dir is not None and (arch_dir / "origin.json").is_file():
            origin = json.loads((arch_dir / "origin.json").read_text(encoding="utf-8"))
            items_dir = arch_dir / "items"
            proj_dir = Path(str(origin["project_dir"]))
            sid = str(origin.get("session_id") or disp.session_id)
            for mv in origin.get("moved", []):
                if not isinstance(mv, dict):
                    continue
                src_item = items_dir / str(mv["rel_path"])
                orig_abs = Path(str(mv["orig_abs_path"]))
                if not src_item.exists():
                    continue
                orig_abs.parent.mkdir(parents=True, exist_ok=True)
                if orig_abs.exists():
                    if orig_abs.is_dir():
                        shutil.rmtree(orig_abs)
                    else:
                        orig_abs.unlink()
                shutil.move(str(src_item), str(orig_abs))

            idx_ent = origin.get("index_entry")
            ledger_p = proj_dir / f"{sid}.jsonl"
            if isinstance(idx_ent, dict):
                restored_ent = dict(idx_ent)
                if ledger_p.is_file():
                    restored_ent["fileMtime"] = int(ledger_p.stat().st_mtime * 1000)
                _upsert_sessions_index(proj_dir, sid, restored_ent)
            shutil.rmtree(arch_dir, ignore_errors=True)
            return warnings

        state_file = Path(disp.backup_dir) / "source-state.json"
        if not state_file.is_file():
            warnings.append(
                DiagnosticWarning(
                    code="WARN_SOURCE_BACKUP_MISSING",
                    severity="warning",
                    message=f"Cannot restore Claude session '{disp.session_id}': '{state_file}' missing.",
                    item_ref=disp.session_id,
                )
            )
            return warnings

        state = json.loads(state_file.read_text(encoding="utf-8"))
        proj_dir = Path(str(state["project_dir"]))
        sid = str(state.get("session_id") or disp.session_id)
        files_map = state.get("files") if isinstance(state.get("files"), dict) else {}

        for rel_b, meta in files_map.items():
            if not isinstance(meta, dict):
                continue
            bak_f = Path(disp.backup_dir) / rel_b
            orig_f = Path(str(meta["orig_abs_path"]))
            if not bak_f.is_file():
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_SOURCE_BACKUP_FILE_MISSING",
                        severity="warning",
                        message=f"Missing backed-up file '{bak_f}' during restore.",
                        item_ref=str(orig_f),
                    )
                )
                continue
            raw = bak_f.read_bytes()
            expected_sha = meta.get("sha256")
            if isinstance(expected_sha, str) and _sha256_bytes(raw) != expected_sha:
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_SOURCE_BACKUP_DIGEST_MISMATCH",
                        severity="warning",
                        message=f"SHA-256 mismatch on backed-up file '{bak_f}'.",
                        item_ref=str(orig_f),
                    )
                )
            orig_f.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_0600(orig_f, raw)

        idx_ent = state.get("index_entry")
        ledger_p = proj_dir / f"{sid}.jsonl"
        if isinstance(idx_ent, dict):
            restored_ent = dict(idx_ent)
            if ledger_p.is_file():
                restored_ent["fileMtime"] = int(ledger_p.stat().st_mtime * 1000)
            _upsert_sessions_index(proj_dir, sid, restored_ent)
        return warnings
