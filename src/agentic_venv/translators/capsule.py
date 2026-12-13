"""Strategy C Context Capsule renderer, lossless archive transcript renderer, and Turn Normalizer (SPEC-03)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from pathlib import Path

from agentic_venv.models import (
    DiagnosticWarning,
    EnvWriteResult,
    GitWorktreeState,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    PortIds,
    SessionIR,
    StrategyMode,
    VendorId,
)
from agentic_venv.utils.redact import scrub_ir_leaves, scrub_text

_CAPSULE_MAX_TOKENS = 8_000
_CAPSULE_MAX_BYTES = 32_768

_SEC1_BUDGET = 250
_SEC2_BUDGET = 600
_SEC3_BUDGET = 1_000
_SEC4_BUDGET = 1_200
_SEC5_BUDGET = 3_800
_SEC6_BUDGET = 550
_SEC7_BUDGET = 400

_BLOB_THRESHOLD_BYTES = 16_384
_CAPSULE_INLINE_OUTPUT_MAX_BYTES = 1_200

_DATA_URI_RE = re.compile(
    r"^\s*data:(image/[A-Za-z0-9.+-]+|application/pdf|audio/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)\s*$"
)
_MIME_EXT_MAP: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "application/pdf": "pdf",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
}
_UNICODE_LINEBREAK_RE = re.compile(r"[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_CAPSULE_BOILERPLATE_PREFIXES = (
    "[ported session context capsule]",
    "# ported session context capsule",
    "[ported session handoff]",
)


def estimate_tokens(text: str) -> int:
    """Estimate token count per SPEC-03 §1.2: max(ceil(utf8_bytes / 3.6), word_count)."""
    if not text:
        return 0
    utf8_bytes = len(text.encode("utf-8"))
    word_count = len(text.split())
    return max(math.ceil(utf8_bytes / 3.6), word_count)


def _split_physical_lines(text: str) -> list[str]:
    """Normalize CRLF/CR and rare Unicode linebreaks so physical line count never drifts."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _UNICODE_LINEBREAK_RE.sub(" ", normalized)
    return normalized.split("\n")


def _sanitize_inline_label(text: str) -> str:
    """Collapse any CR/LF or Unicode linebreak inside single-line archive header labels."""
    return " ".join(_split_physical_lines(text)).strip()


def _detect_text_ext(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith(("diff --git ", "--- a/")):
        return "diff"
    if stripped.startswith(("{", "[")):
        try:
            json.loads(stripped)
            return "json"
        except json.JSONDecodeError:
            pass
    return "txt"


def _infer_blob_metadata(pair: IRToolPair) -> tuple[str | None, int | None, str | None]:
    """Return (blob_rel_path, byte_size, media_stub_if_data_uri) deterministically without disk I/O."""
    if pair.output_text:
        m_media = _DATA_URI_RE.match(pair.output_text)
        if m_media:
            mime = m_media.group(1).lower()
            b64_payload = re.sub(r"\s+", "", m_media.group(2))
            try:
                raw_media = base64.b64decode(b64_payload, validate=False)
            except binascii.Error:
                raw_media = None
            if raw_media is not None:
                ext = _MIME_EXT_MAP.get(mime, mime.split("/")[-1][:8] or "bin")
                sha = pair.blob_sha256 or hashlib.sha256(raw_media).hexdigest()
                rel = pair.blob_rel_path or f"blobs/{sha}.{ext}"
                stub = f"[Externalized {mime} ({len(raw_media)} B, sha256:{sha[:12]}) -> {rel}]"
                return rel, len(raw_media), stub

    if pair.blob_rel_path:
        return pair.blob_rel_path, pair.blob_bytes, None

    if pair.output_text:
        raw_utf8 = pair.output_text.encode("utf-8")
        if len(raw_utf8) > _BLOB_THRESHOLD_BYTES:
            ext = _detect_text_ext(pair.output_text)
            sha = pair.blob_sha256 or hashlib.sha256(raw_utf8).hexdigest()
            return f"blobs/{sha}.{ext}", len(raw_utf8), None

    return None, None, None


def _render_turn_into_archive_lines(raw_lines: list[str], turn: IRTurn, heading_prefix: str) -> tuple[int, int]:
    start_line = len(raw_lines) + 1
    ts_label = _sanitize_inline_label(turn.timestamp) or "unknown-time"
    raw_lines.append(f"### {heading_prefix} {turn.turn_index + 1} [{turn.user_kind}] @ {ts_label}")
    raw_lines.append("User:")
    for u_line in _split_physical_lines(turn.user_text):
        raw_lines.append(f"  {u_line}" if u_line else "")

    for step_idx, step in enumerate(turn.steps, start=1):
        for th_idx, thought in enumerate(step.thinking, start=1):
            raw_lines.append(f"Assistant Thinking (Step {step_idx}.{th_idx}):")
            for th_line in _split_physical_lines(thought):
                raw_lines.append(f"  {th_line}" if th_line else "")

        if step.text:
            raw_lines.append(f"Assistant (Step {step_idx}):")
            for tx_line in _split_physical_lines(step.text):
                raw_lines.append(f"  {tx_line}" if tx_line else "")

        for pair in step.tool_pairs:
            safe_tool = _sanitize_inline_label(pair.tool_name)
            safe_cid = _sanitize_inline_label(pair.call_id)
            args_json = json.dumps(pair.arguments, ensure_ascii=False, sort_keys=True)
            raw_lines.append(
                f"Tool Call (Step {step_idx}) [{safe_tool} | id={safe_cid} "
                f"| kind={pair.call_kind} | status={pair.status}]:"
            )
            for arg_line in _split_physical_lines(args_json):
                raw_lines.append(f"  Arguments: {arg_line}")

            blob_rel, blob_bytes, media_stub = _infer_blob_metadata(pair)
            if media_stub is not None:
                raw_lines.append(f"Tool Output [{safe_tool} | id={safe_cid} | blob={blob_rel}]:")
                raw_lines.append(f"  {media_stub}")
            else:
                ref_suffix = f" | blob={blob_rel} ({blob_bytes} B)" if blob_rel else ""
                raw_lines.append(f"Tool Output [{safe_tool} | id={safe_cid}{ref_suffix}]:")
                for out_line in _split_physical_lines(pair.output_text):
                    raw_lines.append(f"  {out_line}" if out_line else "")

    end_line = len(raw_lines)
    return start_line, end_line


def render_archival_transcript(ir: SessionIR) -> tuple[str, list[IRTurn]]:
    """Render full untruncated line-numbered archival transcript.md and return updated turn spans."""
    safe_ver = _sanitize_inline_label(ir.source_cli_version)
    safe_sid = _sanitize_inline_label(ir.session_id)
    safe_cwd = _sanitize_inline_label(ir.source_cwd_realpath)
    raw_lines: list[str] = [
        "# Port-Session Lossless Archival Transcript",
        f"Source: {ir.source_vendor}@{safe_ver} | Session ID: {safe_sid} | CWD: {safe_cwd}",
    ]
    if ir.title:
        for t_line in _split_physical_lines(f"Title: {ir.title}"):
            raw_lines.append(t_line)
    raw_lines.append("")

    if ir.archival_pre_compaction_turns:
        raw_lines.append("## Pre-Compaction Archival Turns")
        for pre_turn in ir.archival_pre_compaction_turns:
            _render_turn_into_archive_lines(raw_lines, pre_turn, "Pre-Compaction Turn")
            raw_lines.append("")

    if ir.compaction_checkpoints:
        raw_lines.append("## Compaction Checkpoints")
        for cp_idx, cp in enumerate(ir.compaction_checkpoints, start=1):
            cp_ts = f" @ {_sanitize_inline_label(cp.timestamp)}" if cp.timestamp else ""
            raw_lines.append(f"### Checkpoint {cp_idx}{cp_ts}")
            for cp_line in _split_physical_lines(cp.summary_text):
                raw_lines.append(f"  {cp_line}" if cp_line else "")
            raw_lines.append("")

    raw_lines.append("## Active Session Turns")
    spanned_turns: list[IRTurn] = []
    for turn in ir.turns:
        span = _render_turn_into_archive_lines(raw_lines, turn, "Turn")
        spanned_turns.append(turn.model_copy(deep=True, update={"transcript_line_span": span}))
        raw_lines.append("")

    width = max(4, len(str(len(raw_lines))))
    numbered_lines = [f"L{idx:0{width}d}: {line}" for idx, line in enumerate(raw_lines, start=1)]
    return "\n".join(numbered_lines) + "\n", spanned_turns


# Compatibility alias
render_archive_transcript = render_archival_transcript


def _starts_with_capsule_boilerplate(text: str) -> bool:
    low = text.lstrip().lower()
    return any(low.startswith(prefix) for prefix in _CAPSULE_BOILERPLATE_PREFIXES)


def _is_nonhuman_or_boilerplate_turn(turn: IRTurn) -> bool:
    return (
        not turn.user_text.strip()
        or turn.user_kind != "human"
        or _starts_with_capsule_boilerplate(turn.user_text)
    )


def _extract_bounded_preview_line(text: str, max_bytes: int = 240) -> str:
    first_line = next((ln.strip() for ln in _split_physical_lines(text) if ln.strip()), "")
    return _compact_single_line(first_line, max_bytes)


def _coalesce_steps(steps: list[IRAssistantStep]) -> list[IRAssistantStep]:
    """Coalesce adjacent steps where earlier step has tool_pairs == [] so every 0..K-2 step has tool_pairs."""
    merged: list[IRAssistantStep] = []
    pending: IRAssistantStep | None = None
    for st in steps:
        if pending is None:
            pending = st
        else:
            joined_thinking = [*pending.thinking, *st.thinking]
            p_txt = pending.text.strip()
            s_txt = st.text.strip()
            if p_txt and s_txt:
                joined_text = f"{p_txt}\n\n{s_txt}"
            elif p_txt:
                joined_text = pending.text
            else:
                joined_text = st.text
            pending = IRAssistantStep(
                thinking=joined_thinking,
                text=joined_text,
                tool_pairs=st.tool_pairs,
            )

        if pending.tool_pairs:
            merged.append(pending)
            pending = None

    if pending is not None:
        merged.append(pending)
    return merged


def _repair_tool_pair(pair: IRToolPair, t_idx: int, s_idx: int, p_idx: int) -> IRToolPair:
    repaired = pair.model_copy(deep=True)
    if not repaired.call_id.strip():
        repaired.call_id = f"call_repaired_{t_idx}_{s_idx}_{p_idx}"

    if repaired.status == "interrupted_repaired" and not repaired.output_text:
        repaired.output_text = "[Ported session: tool execution was interrupted/in-progress at port time]"
    elif repaired.status == "running_detached" and not repaired.output_text:
        repaired.output_text = (
            f"[Ported session: background task {repaired.call_id} spawned; status=RUNNING at step time]"
        )
    elif repaired.status == "cleared" and not repaired.output_text:
        repaired.output_text = "[Ported session: historical tool output cleared by source harness]"
    elif repaired.call_kind == "builtin_self_contained" and not repaired.output_text:
        repaired.output_text = (
            f"[Ported session: self-contained {repaired.tool_name} completed (status={repaired.status})]"
        )
    return repaired


def normalize_turns_for_target(turns: list[IRTurn], dst: VendorId, handoff_note: str) -> list[IRTurn]:
    """Normalize IRTurns per SPEC-03 §2.2 & §2.3 for strict target role alternation and 1:1 tool bijection."""
    if not turns:
        if not handoff_note.strip():
            return []
        return [
            IRTurn(
                turn_index=0,
                timestamp="1970-01-01T00:00:00Z",
                user_kind="human",
                user_text=handoff_note.strip(),
                steps=[
                    IRAssistantStep(
                        text="[Ported session: context capsule ready; awaiting instructions.]",
                        thinking=[],
                        tool_pairs=[],
                    )
                ],
                transcript_line_span=(1, 1),
            )
        ]

    prepared: list[IRTurn] = []
    for t_idx, raw_turn in enumerate(turns):
        turn = raw_turn.model_copy(deep=True)
        orig_had_steps = len(turn.steps) > 0
        filtered_steps: list[IRAssistantStep] = []
        for s_idx, step in enumerate(turn.steps):
            repaired_pairs = [
                _repair_tool_pair(pair, t_idx, s_idx, p_idx)
                for p_idx, pair in enumerate(step.tool_pairs)
            ]
            thinking = [] if dst == "claude" else [th for th in step.thinking if th.strip()]
            if not thinking and not step.text.strip() and not repaired_pairs:
                continue
            filtered_steps.append(
                IRAssistantStep(
                    thinking=thinking,
                    text=step.text,
                    tool_pairs=repaired_pairs,
                )
            )

        cleaned_steps = _coalesce_steps(filtered_steps)
        if orig_had_steps and not cleaned_steps:
            cleaned_steps.append(
                IRAssistantStep(
                    thinking=[],
                    text="[Ported session: reasoning step completed]",
                    tool_pairs=[],
                )
            )
        elif (
            orig_had_steps
            and len(cleaned_steps) == 1
            and not cleaned_steps[0].tool_pairs
            and not cleaned_steps[0].text.strip()
        ):
            cleaned_steps[0].text = "[Ported session: reasoning step completed]"

        turn.steps = cleaned_steps
        prepared.append(turn)

    # Rule 1 (SPEC-03 §2.3): Coalesce consecutive turns where earlier turn has steps == []
    coalesced: list[IRTurn] = []
    pending: IRTurn | None = None
    for turn in prepared:
        if pending is None:
            pending = turn
        else:
            p_has_text = bool(pending.user_text.strip())
            t_has_text = bool(turn.user_text.strip())
            if not p_has_text:
                merged_text = turn.user_text
                merged_ts = turn.timestamp or pending.timestamp
            elif not t_has_text:
                merged_text = pending.user_text
                merged_ts = pending.timestamp or turn.timestamp
            elif (
                dst == "codex"
                and len(coalesced) == 0
                and _is_nonhuman_or_boilerplate_turn(pending)
                and not _is_nonhuman_or_boilerplate_turn(turn)
            ):
                sep_ts = pending.timestamp or turn.timestamp
                merged_text = f"{turn.user_text}\n\n### [System Notification @ {sep_ts}]\n{pending.user_text}"
                merged_ts = turn.timestamp or pending.timestamp
            else:
                sep_ts = turn.timestamp or pending.timestamp
                merged_text = f"{pending.user_text}\n\n### [System Notification @ {sep_ts}]\n{turn.user_text}"
                merged_ts = pending.timestamp or turn.timestamp

            merged_kind = "human" if "human" in (pending.user_kind, turn.user_kind) else pending.user_kind
            merged_span = (
                min(pending.transcript_line_span[0], turn.transcript_line_span[0]),
                max(pending.transcript_line_span[1], turn.transcript_line_span[1]),
            )
            pending = IRTurn(
                turn_index=pending.turn_index,
                timestamp=merged_ts,
                user_kind=merged_kind,
                user_text=merged_text,
                steps=turn.steps,
                transcript_line_span=merged_span,
            )

        if pending.steps:
            coalesced.append(pending)
            pending = None

    if pending is not None:
        coalesced.append(pending)

    # Codex Turn-0 threads.preview guard (SPEC-03 §1.3.B.2)
    if dst == "codex" and coalesced and _is_nonhuman_or_boilerplate_turn(coalesced[0]):
        first_real_human = next(
            (
                _extract_bounded_preview_line(t.user_text, 240)
                for t in coalesced
                if t.user_kind == "human" and t.user_text.strip() and not _starts_with_capsule_boilerplate(t.user_text)
            ),
            None,
        )
        if first_real_human:
            existing_t0 = coalesced[0].user_text.strip()
            coalesced[0].user_text = f"{first_real_human}\n\n{existing_t0}" if existing_t0 else first_real_human
            coalesced[0].user_kind = "human"

    # Rule 3 (SPEC-03 §2.3): Fold handoff note into trailing unanswered user turn & append assistant step
    if coalesced[-1].steps == []:
        note = handoff_note.strip()
        if note:
            if coalesced[-1].user_text.strip():
                coalesced[-1].user_text = f"{coalesced[-1].user_text}\n\n{note}"
            else:
                coalesced[-1].user_text = note
        coalesced[-1].steps.append(
            IRAssistantStep(
                thinking=[],
                text="[Ported session: context capsule ready; awaiting instructions.]",
                tool_pairs=[],
            )
        )

    # Rule 2 (SPEC-03 §2.3): Append bridge assistant step after trailing tool_pairs on -> claude
    if dst == "claude":
        for turn in coalesced:
            if turn.steps and turn.steps[-1].tool_pairs:
                turn.steps.append(
                    IRAssistantStep(
                        thinking=[],
                        text="[Ported session: tool step completed prior to next input]",
                        tool_pairs=[],
                    )
                )

    for idx, turn in enumerate(coalesced):
        if not turn.user_text.strip():
            turn.user_text = "[Ported session: non-text or empty user input]"
        turn.turn_index = idx

    return coalesced


def _estimate_turn_budget_cost(turn: IRTurn) -> tuple[int, int]:
    """Return (estimated_tokens, serialized_utf8_bytes) for an intact IRTurn."""
    json_bytes = len(turn.model_dump_json().encode("utf-8"))
    words = len(turn.user_text.split())
    for step in turn.steps:
        for th in step.thinking:
            words += len(th.split())
        words += len(step.text.split())
        for pair in step.tool_pairs:
            words += len(pair.tool_name.split())
            words += len(json.dumps(pair.arguments, ensure_ascii=False).split())
            words += len(pair.output_text.split())
    tokens = max(math.ceil(json_bytes / 3.6), words)
    return tokens, json_bytes


def slice_tail_window(
    turns: list[IRTurn],
    max_tokens: int = 64_000,
    max_bytes: int = 262_144,
) -> list[IRTurn]:
    """Select the newest contiguous suffix of whole IRTurns within token and byte budgets (SPEC-03 §1.3)."""
    if not turns or max_tokens <= 0 or max_bytes <= 0:
        return []

    kept_reversed: list[IRTurn] = []
    acc_tokens = 0
    acc_bytes = 0

    for turn in reversed(turns):
        t_tokens, t_bytes = _estimate_turn_budget_cost(turn)
        if acc_tokens + t_tokens > max_tokens or acc_bytes + t_bytes > max_bytes:
            break
        kept_reversed.append(turn.model_copy(deep=True))
        acc_tokens += t_tokens
        acc_bytes += t_bytes

    kept_reversed.reverse()
    return kept_reversed


def _truncate_text_to_token_budget(text: str, max_tokens: int, suffix: str = " ... [condensed]") -> str:
    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text

    suffix_tokens = estimate_tokens(suffix)
    target_tokens = max(1, max_tokens - suffix_tokens)
    max_bytes = max(16, int(target_tokens * 3.4))
    encoded = text.encode("utf-8")
    clipped = encoded[:max_bytes].decode("utf-8", errors="ignore")
    words = clipped.split()
    if len(words) > target_tokens:
        clipped = " ".join(words[:target_tokens])

    def _build_candidate(body: str) -> str:
        trimmed = body.rstrip()
        if trimmed.count("`") % 2 == 1:
            trimmed += "`"
        return f"{trimmed}{suffix}"

    candidate = _build_candidate(clipped)
    while estimate_tokens(candidate) > max_tokens and len(clipped) > 8:
        clipped = clipped[: max(8, int(len(clipped) * 0.8))].rstrip()
        candidate = _build_candidate(clipped)
    return candidate


def _compact_single_line(text: str, max_bytes: int = _CAPSULE_INLINE_OUTPUT_MAX_BYTES) -> str:
    collapsed = " ".join(text.split())
    encoded = collapsed.encode("utf-8")
    if len(encoded) <= max_bytes:
        return collapsed
    half = max(64, (max_bytes - 48) // 2)
    head = encoded[:half].decode("utf-8", errors="ignore")
    tail_slice = encoded[-half:]
    idx = 0
    while idx < len(tail_slice) and (tail_slice[idx] & 0xC0) == 0x80:
        idx += 1
    tail = tail_slice[idx:].decode("utf-8", errors="ignore")
    return f"{head} ... [{len(encoded):,} B truncated in capsule] ... {tail}"


def _format_path_sample(paths: list[str], limit: int = 5) -> str:
    if not paths:
        return "`0`"
    shown = ", ".join(f"`{p}`" for p in paths[:limit])
    extra = f" (+{len(paths) - limit} more)" if len(paths) > limit else ""
    return f"`{len(paths)}` ({shown}{extra})"


def _resolve_capsule_timestamp(ir: SessionIR) -> str:
    for turn in reversed(ir.turns):
        if turn.timestamp:
            return turn.timestamp
    for cp in reversed(ir.compaction_checkpoints):
        if cp.timestamp:
            return cp.timestamp
    return "1970-01-01T00:00:00Z"


def _render_sec1_lineage(
    ir: SessionIR,
    ids: PortIds,
    dst: VendorId,
    dst_ver: str,
    strategy: StrategyMode,
    fallback_reason: str | None,
    budget: int = _SEC1_BUDGET,
) -> str:
    at_ts = _resolve_capsule_timestamp(ir)
    direction = f"{ir.source_vendor}->{dst}"
    lines = [
        "## 1. Session Lineage",
        f"- **Port ID / UUID**: `{ids.port_id}` (`{ids.port_uuid}`) | **At**: `{at_ts}`",
        (
            f"- **Direction**: `{direction}` (`{ir.source_vendor}@{ir.source_cli_version}` "
            f"[`{ir.session_id}`] -> `{dst}@{dst_ver}` [`{ids.target_session_id}`]) "
            f"| **Strategy**: `{strategy}`"
        ),
    ]
    if fallback_reason:
        lines.append(f"- **Fallback Reason**: `{fallback_reason}`")
    return _truncate_text_to_token_budget("\n".join(lines), budget)


def _render_sec2_git(
    git_state: GitWorktreeState,
    target_cwd: str,
    wt_mode: str,
    budget: int = _SEC2_BUDGET,
) -> str:
    if not git_state.roots.is_git:
        lines = [
            "## 2. Git, Worktree & Dirty-State Summary",
            f"- **Workdir**: `{target_cwd}` (`mode: {wt_mode}`, `non-git directory`)",
            "- **Dirty State**: Do NOT revert or delete pre-existing workspace changes.",
        ]
        return _truncate_text_to_token_budget("\n".join(lines), budget)

    branch_label = git_state.branch or ("unborn" if git_state.is_unborn else "detached")
    head_label = git_state.head_sha[:12] if git_state.head_sha else ("unborn" if git_state.is_unborn else "none")
    dirty_parts = [
        f"{_format_path_sample(git_state.staged_files)} staged",
        f"{_format_path_sample(git_state.unstaged_files)} unstaged",
        f"{_format_path_sample(git_state.untracked_files)} untracked",
        f"{_format_path_sample(git_state.copied_ignored_files)} copied ignored",
    ]
    lines = [
        "## 2. Git, Worktree & Dirty-State Summary",
        f"- **Workdir**: `{target_cwd}` (`mode: {wt_mode}`, `branch: {branch_label}`, `HEAD: {head_label}`)",
        '- **Guardrail**: *"Do NOT revert or `git checkout` pre-existing dirty worktree changes."*',
        f"- **Dirty State**: {', '.join(dirty_parts)}",
    ]
    if git_state.submodule_statuses:
        sub_items = [f"`{k}`: `{v}`" for k, v in sorted(git_state.submodule_statuses.items())[:5]]
        lines.append(f"- **Submodules**: {', '.join(sub_items)}")
    return _truncate_text_to_token_budget("\n".join(lines), budget)


def _render_sec3_tasks(ir: SessionIR, budget: int = _SEC3_BUDGET) -> str:
    status_box = {"completed": "[x]", "in_progress": "[-]", "pending": "[ ]"}
    lines = ["## 3. Active Tasks & Plan Checklist"]
    if not ir.tasks and not (ir.plan_markdown and ir.plan_markdown.strip()):
        lines.append("- *(No active task checklist items recorded in source session)*")
        return "\n".join(lines)

    for idx, task in enumerate(ir.tasks):
        marker = status_box.get(task.status, "[ ]")
        blocked = f" *(blocked by: {', '.join(task.blocked_by)})*" if task.blocked_by else ""
        desc = f" — {_compact_single_line(task.description, 160)}" if task.description.strip() else ""
        candidate_line = f"- {marker} {task.subject.strip()}{blocked}{desc}"
        trial = "\n".join([*lines, candidate_line])
        if estimate_tokens(trial) > budget - 25:
            rem = len(ir.tasks) - idx
            lines.append(f"- *(+{rem} additional task items omitted for budget; see `session_ir.json`)*")
            break
        lines.append(candidate_line)

    if ir.plan_markdown and ir.plan_markdown.strip():
        rem_budget = budget - estimate_tokens("\n".join(lines)) - 15
        if rem_budget > 30:
            plan_excerpt = _truncate_text_to_token_budget(ir.plan_markdown.strip(), rem_budget)
            lines.append(f"- **Plan Summary**: {_compact_single_line(plan_excerpt, 800)}")

    return _truncate_text_to_token_budget("\n".join(lines), budget)


def _render_sec4_decisions(ir: SessionIR, budget: int = _SEC4_BUDGET) -> str:
    lines = ["## 4. Key Decisions & Compaction Context"]
    meta_bits: list[str] = []
    if ir.title:
        meta_bits.append(f"Title: `{ir.title}`")
    if ir.source_model:
        effort_str = f" (`effort={ir.source_effort}`)" if ir.source_effort else ""
        meta_bits.append(f"Source Model: `{ir.source_model}`{effort_str}")
    if meta_bits:
        lines.append(f"- {' | '.join(meta_bits)}")

    summaries: list[str] = []
    for cp in ir.compaction_checkpoints:
        if cp.summary_text.strip():
            ts = f" (`{cp.timestamp}`)" if cp.timestamp else ""
            summaries.append(f"- **Compaction Summary{ts}**: {cp.summary_text.strip()}")
    for turn in ir.turns:
        if turn.user_kind == "compaction_summary" and turn.user_text.strip():
            summaries.append(f"- **Turn {turn.turn_index + 1} Compaction**: {turn.user_text.strip()}")

    if not summaries:
        lines.append("- *(No prior compaction checkpoints recorded; full history preserved in archive)*")
    else:
        lines.extend(summaries)

    return _truncate_text_to_token_budget("\n".join(lines), budget)


def _format_single_turn_for_capsule(turn: IRTurn, archive_dir: Path) -> str:
    turn_num = turn.turn_index + 1
    kind_label = "User" if turn.user_kind == "human" else f"User/{turn.user_kind}"
    turn_lines = [f"- **Turn {turn_num} ({kind_label})**: {_compact_single_line(turn.user_text, 900)}"]

    for step_idx, step in enumerate(turn.steps, start=1):
        for pair in step.tool_pairs:
            blob_rel, blob_bytes, media_stub = _infer_blob_metadata(pair)
            if media_stub is not None:
                out_preview = media_stub
            elif blob_rel and pair.output_text and len(pair.output_text.encode("utf-8")) > _CAPSULE_INLINE_OUTPUT_MAX_BYTES:
                out_preview = (
                    f"{_compact_single_line(pair.output_text, 400)} "
                    f"[blob: `{archive_dir / blob_rel}` ({blob_bytes or 0:,} B)]"
                )
            else:
                out_preview = _compact_single_line(pair.output_text or "(empty)", 500)

            args_preview = _compact_single_line(json.dumps(pair.arguments, ensure_ascii=False, sort_keys=True), 240)
            kind_note = " [builtin 1:1]" if pair.call_kind == "builtin_self_contained" else ""
            turn_lines.append(
                f"- **Turn {turn_num} (Step {step_idx} `{pair.tool_name}`{kind_note} `{pair.call_id}` "
                f"args={args_preview} -> `{pair.status}`)**: {out_preview}"
            )

        if step.text.strip():
            turn_lines.append(
                f"- **Turn {turn_num} (Step {step_idx} Assistant)**: {_compact_single_line(step.text, 900)}"
            )

    return "\n".join(turn_lines)


def _select_sec5_turns(
    spanned_turns: list[IRTurn],
    archive_dir: Path,
    budget: int = _SEC5_BUDGET,
) -> list[int]:
    """Select indices of newest whole IRTurns fitting inside Section 5's budget."""
    if not spanned_turns:
        return []

    selected_rev: list[int] = []
    header_reserve = 75
    used_tokens = header_reserve

    for idx in range(len(spanned_turns) - 1, -1, -1):
        rendered = _format_single_turn_for_capsule(spanned_turns[idx], archive_dir)
        t_tok = estimate_tokens(rendered)
        if used_tokens + t_tok > budget:
            break
        selected_rev.append(idx)
        used_tokens += t_tok

    selected_rev.reverse()
    return selected_rev


def _render_sec5_turns(
    spanned_turns: list[IRTurn],
    kept_indices: list[int],
    archive_dir: Path,
) -> str:
    lines = ["## 5. Pair-Atomic Recent Turn Window"]
    if not spanned_turns:
        lines.append("- *(No conversation turns recorded in source session)*")
        return "\n".join(lines)

    transcript_path = archive_dir / "transcript.md"
    if not kept_indices:
        all_start = spanned_turns[0].transcript_line_span[0]
        all_end = spanned_turns[-1].transcript_line_span[1]
        turn_label = "Turn 1" if len(spanned_turns) == 1 else f"Turns 1–{len(spanned_turns)}"
        lines.append(
            f"- *({turn_label} exceeds inline window cap; archived at `{transcript_path}#L{all_start}-L{all_end}`)*"
        )
        return "\n".join(lines)

    first_kept = kept_indices[0]
    if first_kept > 0:
        elided = spanned_turns[:first_kept]
        span_start = elided[0].transcript_line_span[0]
        span_end = elided[-1].transcript_line_span[1]
        turn_label = "Turn 1" if first_kept == 1 else f"Turns 1–{first_kept}"
        lines.append(f"*({turn_label} archived at `{transcript_path}#L{span_start}-L{span_end}`)*")

    for idx in kept_indices:
        lines.append(_format_single_turn_for_capsule(spanned_turns[idx], archive_dir))

    return "\n".join(lines)


def _render_sec6_environment(
    env_res: EnvWriteResult,
    all_warnings: list[DiagnosticWarning],
    ids: PortIds,
    fallback_reason: str | None,
    budget: int = _SEC6_BUDGET,
) -> str:
    lines = ["## 6. Ported Environment & Degradations"]
    active_parts: list[str] = [f"Scope `{ids.port_id}`"]
    if env_res.agy_plugin_ids:
        active_parts.append(f"Plugins: {', '.join(f'`{pid}`' for pid in env_res.agy_plugin_ids)}")

    by_target: dict[str, list[str]] = {}
    for item in env_res.manifest_items:
        if item.status == "skipped":
            continue
        by_target.setdefault(item.target_rel_path, []).append(f"{item.category}:{item.logical_name}")

    for rel_path, names in list(by_target.items())[:8]:
        active_parts.append(f"`{rel_path}` (`{len(names)}` items)")

    if env_res.cli_flags:
        active_parts.append(f"Flags: `{' '.join(env_res.cli_flags[:8])}`")

    lines.append(f"- **Active**: {', '.join(active_parts)}")

    seen_codes: list[str] = []
    for w in all_warnings:
        entry = f"`{w.code}` ({_compact_single_line(w.message, 90)})"
        if entry not in seen_codes:
            seen_codes.append(entry)
    if fallback_reason:
        seen_codes.append(f"Fallback: `{fallback_reason}`")

    if seen_codes:
        lines.append(f"- **Warnings**: {'; '.join(seen_codes)}")
    else:
        lines.append("- **Warnings**: `None`")

    return _truncate_text_to_token_budget("\n".join(lines), budget)


def _collect_blobs_for_sec7(ir: SessionIR) -> list[tuple[str, str, int | None]]:
    """Collect unique (blob_rel_path, sha_prefix, byte_size) across archival and active turns."""
    seen: dict[str, tuple[str, int | None]] = {}
    for turn in [*ir.archival_pre_compaction_turns, *ir.turns]:
        for step in turn.steps:
            for pair in step.tool_pairs:
                rel, byte_len, _ = _infer_blob_metadata(pair)
                if rel and rel not in seen:
                    fname = rel.split("/")[-1]
                    sha_stem = fname.split(".")[0][:12]
                    seen[rel] = (pair.blob_sha256[:12] if pair.blob_sha256 else sha_stem, byte_len)
    return [(rel, meta[0], meta[1]) for rel, meta in seen.items()]


def _render_sec7_archive(
    ir: SessionIR,
    archive_dir: Path,
    expose_archive: bool,
    budget: int = _SEC7_BUDGET,
) -> str:
    lines = ["## 7. Archive & Externalized Blob Pointers"]
    if expose_archive:
        access_note = "sandbox read access enabled via `--expose-archive`"
    else:
        access_note = "host-isolated archive; re-run with `--expose-archive` to grant sandbox read access"

    lines.append(
        f"- **Archive** ({access_note}): `{archive_dir / 'transcript.md'}` | **IR**: `{archive_dir / 'session_ir.json'}`"
    )

    blobs = _collect_blobs_for_sec7(ir)
    if not blobs:
        lines.append("- **Blobs (`0`)**: *(none externalized)*")
    else:
        sample_entries: list[str] = []
        for rel, sha_prefix, byte_len in blobs[:8]:
            size_str = f"`{byte_len:,} B`, " if byte_len is not None else ""
            sample_entries.append(f"`{rel}` ({size_str}`sha256:{sha_prefix}`)")
        more = f" (+{len(blobs) - 8} more)" if len(blobs) > 8 else ""
        lines.append(f"- **Blobs (`{len(blobs)}`)**: {', '.join(sample_entries)}{more}")

    return _truncate_text_to_token_budget("\n".join(lines), budget)


def _prepopulate_stage2_blob_metadata(ir: SessionIR) -> None:
    """Populate Stage-2 unredacted blob_sha256 / blob_rel_path / blob_bytes & media stubs in-memory."""
    for turn in [*ir.archival_pre_compaction_turns, *ir.turns]:
        for step in turn.steps:
            for pair in step.tool_pairs:
                blob_rel, blob_bytes, media_stub = _infer_blob_metadata(pair)
                if blob_rel:
                    pair.blob_rel_path = blob_rel
                    if pair.blob_bytes is None and blob_bytes is not None:
                        pair.blob_bytes = blob_bytes
                    if pair.blob_sha256 is None:
                        fname = blob_rel.split("/")[-1]
                        pair.blob_sha256 = fname.split(".")[0]
                if media_stub is not None:
                    pair.output_text = media_stub


def render_capsule_markdown(
    ir: SessionIR,
    git_state: GitWorktreeState,
    env_res: EnvWriteResult,
    all_warnings: list[DiagnosticWarning],
    ids: PortIds,
    dst: VendorId,
    dst_ver: str,
    strategy: StrategyMode,
    target_cwd: str,
    wt_mode: str,
    archive_dir: Path,
    expose_archive: bool,
    fallback_reason: str | None = None,
    redact: bool = True,
) -> str:
    """Render deterministic 7-section secret-scrubbed capsule.md <= 8,000 tokens / 32 KB (SPEC-03 §1.2)."""
    # Stage 1 & Stage 2 (SPEC-03 §3.1): Compute archival spans and raw blob digests BEFORE Stage-3 redaction
    staged_ir = ir.model_copy(deep=True)
    if staged_ir.turns and all(t.transcript_line_span == (1, 1) for t in staged_ir.turns):
        _, unredacted_spanned = render_archival_transcript(staged_ir)
        staged_ir.turns = unredacted_spanned
    _prepopulate_stage2_blob_metadata(staged_ir)

    # Stage 3 (SPEC-03 §3.1): Leaf redaction on IR, warnings, fallback_reason, and CLI flags
    if redact:
        safe_ir, _ = scrub_ir_leaves(staged_ir)
        safe_warnings = [
            w.model_copy(update={"message": scrub_text(w.message)[0]})
            for w in all_warnings
        ]
        safe_env_res = env_res.model_copy(
            deep=True,
            update={"cli_flags": [scrub_text(fl)[0] for fl in env_res.cli_flags]},
        )
        safe_fallback = scrub_text(fallback_reason)[0] if fallback_reason else None
    else:
        safe_ir = staged_ir
        safe_warnings = [w.model_copy(deep=True) for w in all_warnings]
        safe_env_res = env_res.model_copy(deep=True)
        safe_fallback = fallback_reason

    if safe_fallback is None and strategy == "capsule":
        for w in safe_warnings:
            if "FALLBACK" in w.code.upper() or "downgrad" in w.message.lower():
                safe_fallback = _compact_single_line(w.message, 180)
                break

    spanned_turns = [t.model_copy(deep=True) for t in safe_ir.turns]

    title_line = f"# Ported Session Context Capsule (`{ids.port_id}`)"
    sec1 = _render_sec1_lineage(safe_ir, ids, dst, dst_ver, strategy, safe_fallback, _SEC1_BUDGET)
    sec2 = _render_sec2_git(git_state, target_cwd, wt_mode, _SEC2_BUDGET)
    sec3_budget = _SEC3_BUDGET
    sec4_budget = _SEC4_BUDGET
    sec6 = _render_sec6_environment(safe_env_res, safe_warnings, ids, safe_fallback, _SEC6_BUDGET)
    sec7 = _render_sec7_archive(safe_ir, archive_dir, expose_archive, _SEC7_BUDGET)

    kept_indices = _select_sec5_turns(spanned_turns, archive_dir, _SEC5_BUDGET)

    def _assemble(cur_kept: list[int], s3_cap: int, s4_cap: int) -> str:
        s3 = _render_sec3_tasks(safe_ir, s3_cap)
        s4 = _render_sec4_decisions(safe_ir, s4_cap)
        s5 = _render_sec5_turns(spanned_turns, cur_kept, archive_dir)
        return "\n\n".join([title_line, sec1, sec2, s3, s4, s5, sec6, sec7]) + "\n"

    doc = _assemble(kept_indices, sec3_budget, sec4_budget)

    # SPEC-03 §1.2 over-budget trimming: drop oldest whole IRTurns in §5 first, then condense §4 (never dropping §§1-3, 6-7)
    while estimate_tokens(doc) > _CAPSULE_MAX_TOKENS or len(doc.encode("utf-8")) > _CAPSULE_MAX_BYTES:
        if kept_indices:
            kept_indices = kept_indices[1:]
            doc = _assemble(kept_indices, sec3_budget, sec4_budget)
        elif sec4_budget > 120:
            sec4_budget = max(120, sec4_budget // 2)
            doc = _assemble(kept_indices, sec3_budget, sec4_budget)
        elif sec3_budget > 150:
            sec3_budget = max(150, sec3_budget // 2)
            doc = _assemble(kept_indices, sec3_budget, sec4_budget)
        else:
            break

    return doc
