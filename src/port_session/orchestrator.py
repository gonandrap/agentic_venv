"""Two-Phase Commit (2PC) Orchestrator, read-only inspectors, and supervised child launcher (ARCH-01 §7, SPEC-01..03)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from port_session.adapters.agy import AgyAdapter
from port_session.adapters.base import VendorAdapter
from port_session.adapters.claude import ClaudeAdapter
from port_session.adapters.codex import CodexAdapter
from port_session.git_ops import (
    clone_dirty_worktree,
    clone_plain_dir_cow,
    compute_porcelain_v2_digest,
    inspect_git_state,
    resolve_worktree_plan,
)
from port_session.models import (
    DiagnosticWarning,
    DispositionMode,
    EnvironmentBundle,
    EnvWriteResult,
    ExitCode,
    GitWorktreeState,
    LifecycleState,
    ManifestV2,
    MutationRecord,
    PortIds,
    PortOptions,
    PortResult,
    PortSessionError,
    RollbackJournalV2,
    SessionIR,
    SessionSummary,
    SessionWriteResult,
    SourceDispositionJournal,
    TaskChecklistItem,
    VendorId,
    WorktreeJournal,
)
from port_session.transactions import TransactionManager
from port_session.translators.capsule import (
    _infer_blob_metadata,
    estimate_tokens,
    render_archival_transcript,
    render_capsule_markdown,
    slice_tail_window,
)
from port_session.utils.paths import (
    atomic_write_0600,
    canonical_path,
    derive_port_ids,
    ensure_dir_0700,
    resolve_git_roots,
    sqlite_ro_backup,
)
from port_session.utils.redact import externalize_and_scrub_ir, scrub_ir_leaves

_ALL_VENDORS: tuple[VendorId, VendorId, VendorId] = ("claude", "codex", "agy")


class _DryRunTransactionStub:
    """Zero-disk-IO TransactionManager stub used strictly for `--dry-run` simulation."""

    def __init__(self, archive_root: Path, ids: PortIds) -> None:
        self.archive_root = archive_root
        self.ids = ids
        self.journal: RollbackJournalV2 | None = None

    def initialize(self, journal: RollbackJournalV2) -> None:
        self.journal = journal

    def transition(self, state: LifecycleState) -> None:
        if self.journal is not None:
            self.journal.lifecycle_state = state

    def _flush(self) -> None:
        return

    def record_created_dir(self, path: Path) -> None:
        del path

    def write_created_file(self, path: Path, content: bytes | str, mode: int = 0o600) -> MutationRecord:
        del mode
        raw = content.encode("utf-8") if isinstance(content, str) else content
        return MutationRecord(
            abs_path=str(path),
            existed_before=False,
            action="created",
            post_sha256=hashlib.sha256(raw).hexdigest(),
        )

    write_file_tracked = write_created_file

    def apply_fenced_edit(self, path: Path, fence_id: str, new_text: str) -> MutationRecord:
        return MutationRecord(
            abs_path=str(path),
            existed_before=path.exists(),
            action="fenced_edit",
            fence_id=fence_id,
            post_sha256=hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
        )

    def write_fenced_block(
        self,
        path: Path,
        port_id: str,
        body: str,
        meta_kv: str = "",
        before_heading: str | None = None,
    ) -> MutationRecord:
        del meta_kv, before_heading
        return self.apply_fenced_edit(path, port_id, body)

    def apply_json_merge(
        self,
        path: Path,
        tracked_key_paths: list[list[str]],
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
        array_match_substr: str | None = None,
        mode: int | None = None,
    ) -> MutationRecord:
        del mutator, mode
        return MutationRecord(
            abs_path=str(path),
            existed_before=path.exists(),
            action="json_merge",
            tracked_key_paths=tracked_key_paths,
            array_match_substr=array_match_substr,
            post_sha256=hashlib.sha256(b"{}").hexdigest(),
        )

    def apply_toml_merge(
        self,
        path: Path,
        tracked_key_paths: list[list[str]],
        new_toml: str,
        mode: int | None = None,
    ) -> MutationRecord:
        del mode
        return MutationRecord(
            abs_path=str(path),
            existed_before=path.exists(),
            action="toml_merge",
            tracked_key_paths=tracked_key_paths,
            post_sha256=hashlib.sha256(new_toml.encode("utf-8")).hexdigest(),
        )


def _dedupe_warnings(items: list[DiagnosticWarning]) -> list[DiagnosticWarning]:
    out: list[DiagnosticWarning] = []
    seen: set[tuple[str, str, str | None]] = set()
    for w in items:
        key = (w.code, w.message, w.item_ref)
        if key not in seen:
            seen.add(key)
            out.append(w)
    return out


def _sync_tasks_and_plan(ir: SessionIR, bundle: EnvironmentBundle) -> tuple[SessionIR, EnvironmentBundle]:
    merged_tasks: list[TaskChecklistItem] = []
    seen_subjects: set[str] = set()
    for t in [*ir.tasks, *bundle.tasks]:
        norm_subj = t.subject.strip().lower()
        if norm_subj and norm_subj not in seen_subjects:
            seen_subjects.add(norm_subj)
            merged_tasks.append(t)
    plan_md = ir.plan_markdown if (ir.plan_markdown and ir.plan_markdown.strip()) else bundle.plan_markdown
    return (
        ir.model_copy(update={"tasks": merged_tasks, "plan_markdown": plan_md}),
        bundle.model_copy(update={"tasks": merged_tasks, "plan_markdown": plan_md}),
    )


def _count_would_be_blobs(ir: SessionIR) -> int:
    seen_rels: set[str] = set()
    for turn in [*ir.archival_pre_compaction_turns, *ir.turns]:
        for step in turn.steps:
            for pair in step.tool_pairs:
                rel, _, _ = _infer_blob_metadata(pair)
                if rel:
                    seen_rels.add(rel)
    return len(seen_rels)


def _vendor_home_roots() -> list[Path]:
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    codex_dir = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    gemini_dir = Path.home() / ".gemini"
    return [claude_dir, codex_dir, gemini_dir]


def _snapshot_vendor_dirs() -> set[str]:
    existing: set[str] = set()
    for root_p in _vendor_home_roots():
        try:
            if not root_p.is_dir():
                continue
        except OSError:
            continue
        existing.add(canonical_path(root_p))
        for dirpath, dirnames, _ in os.walk(root_p, followlinks=False):
            existing.add(canonical_path(dirpath))
            for dn in dirnames:
                existing.add(canonical_path(Path(dirpath) / dn))
    return existing


def _record_newly_created_vendor_dirs(pre_dirs: set[str], tx: TransactionManager) -> None:
    if tx.journal is None:
        return
    changed = False
    for root_p in _vendor_home_roots():
        try:
            if not root_p.is_dir():
                continue
        except OSError:
            continue
        for dirpath, _, _ in os.walk(root_p, followlinks=False):
            real_d = canonical_path(dirpath)
            if real_d not in pre_dirs and real_d not in tx.journal.created_dirs:
                tx.journal.created_dirs.append(real_d)
                changed = True
    if changed:
        tx._flush()


def _resolve_git_exclude_file(wt_root: str) -> str | None:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    proc = subprocess.run(
        ["git", "-C", wt_root, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        raw_p = Path(proc.stdout.strip())
        if raw_p.parent.exists():
            return str(Path(canonical_path(raw_p.parent)) / raw_p.name)
        return str(raw_p)
    return None


def _render_preflight_box(
    ids: PortIds,
    src_vendor: VendorId,
    src_ver: str,
    src_sid: str,
    dst_vendor: VendorId,
    dst_ver: str,
    target_cwd: str,
    wt_mode: str,
    target_branch: str | None,
    git_state: GitWorktreeState,
    opts: PortOptions,
    ir_turns: int,
    tail_turns: int,
    capsule_tokens: int,
    redaction_count: int,
    blob_count: int,
    env_items_count: int,
    tasks_count: int,
    warnings: list[DiagnosticWarning],
    liveness_status: str,
) -> str:
    br_note = f", branch: {target_branch}" if target_branch else ""
    dirty_str = (
        f"{len(git_state.staged_files)} staged, "
        f"{len(git_state.unstaged_files)} unstaged, "
        f"{len(git_state.untracked_files)} untracked"
    )
    inner_w = 93

    def _box_row(body: str) -> str:
        clipped = body if len(body) <= inner_w else (body[: inner_w - 3] + "...")
        return f"│ {clipped:<{inner_w}} │"

    header_title = f"─ port-session preflight ({ids.port_id}) "
    top_border = "┌" + header_title + "─" * max(1, (inner_w + 2) - len(header_title)) + "┐"
    bot_border = "└" + "─" * (inner_w + 2) + "┘"

    rows = [
        top_border,
        _box_row(
            f"Lineage        : {src_vendor}@{src_ver} ({src_sid[:8]})  ──►  {dst_vendor}@{dst_ver} ({ids.target_session_id[:18]}...)"
        ),
        _box_row(f"Workspace      : {target_cwd} ({wt_mode}{br_note})"),
        _box_row(f"Dirty Tree     : {dirty_str}"),
        _box_row(
            f"Strategy       : {opts.strategy} ({tail_turns}/{ir_turns} turns + ~{capsule_tokens}-tok capsule.md; fallback: on)"
        ),
        _box_row(f"Scrub & Blobs  : {redaction_count} leaf secrets redacted | {blob_count} outputs (>16 KB) -> blobs/"),
        _box_row(
            f"Environment    : {env_items_count} items | {tasks_count} tasks -> capsule §3 | {len(warnings)} warning(s)"
        ),
    ]
    for w in warnings[:4]:
        desc = w.message if w.message and w.message != w.code else "diagnostic notice"
        rows.append(_box_row(f"                 • {w.code} ({desc[:56]})"))
    rows.extend(
        [
            _box_row(f"Source Action  : {opts.on_source} (source status: {liveness_status}; worktree: {wt_mode})"),
            _box_row(f"Undo Command   : port-session rollback {ids.port_id}"),
            bot_border,
        ]
    )
    return "\n".join(rows) + "\n"


class Orchestrator:
    """Coordinates Phase 1A-2 cross-vendor session porting, rollback, inspection, and child launch."""

    def __init__(
        self,
        adapters: dict[VendorId, VendorAdapter] | None = None,
        port_home: Path | None = None,
    ) -> None:
        self.adapters: dict[VendorId, VendorAdapter] = (
            dict(adapters)
            if adapters is not None
            else {
                "claude": ClaudeAdapter(),
                "codex": CodexAdapter(),
                "agy": AgyAdapter(),
            }
        )
        self._explicit_port_home = Path(port_home) if port_home is not None else None

    def _port_home(self) -> Path:
        if self._explicit_port_home is not None:
            return self._explicit_port_home
        env_ph = os.environ.get("PORT_SESSION_HOME", "").strip()
        if env_ph:
            return Path(env_ph)
        return Path.home() / ".port_session"

    def _resolve_source_session(self, opts: PortOptions) -> tuple[VendorId, str, str | None]:
        real_cwd = canonical_path(opts.cwd_realpath)
        candidates: list[VendorId] = (
            list(_ALL_VENDORS) if opts.source_vendor == "auto" else [opts.source_vendor]
        )

        if opts.session_ref is None or opts.session_ref.strip() in ("", "latest"):
            discovered: list[SessionSummary] = []
            for v in candidates:
                ad = self.adapters.get(v)
                if ad is not None:
                    discovered.extend(ad.discover_sessions(real_cwd, include_all=False, include_exec=False))
            discovered.sort(key=lambda s: s.updated_at_ms, reverse=True)
            if opts.source_vendor == "auto" and opts.target_vendor is not None:
                cross = [s for s in discovered if s.vendor != opts.target_vendor]
                if cross:
                    discovered = cross
            if not discovered:
                raise PortSessionError(
                    "ERR_SESSION_NOT_FOUND",
                    f"No source sessions discovered for workspace '{real_cwd}'.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            top = discovered[0]
            return top.vendor, top.session_id, top.ledger_path

        ref = opts.session_ref.strip()
        if opts.source_vendor != "auto":
            ad = self.adapters[opts.source_vendor]
            for s in ad.discover_sessions(None, include_all=True, include_exec=True):
                if s.session_id == ref or s.title == ref:
                    return opts.source_vendor, s.session_id, s.ledger_path
            return opts.source_vendor, ref, None

        matched: list[tuple[VendorId, str, str | None]] = []
        for v in candidates:
            ad = self.adapters.get(v)
            if ad is None:
                continue
            try:
                ir_probe, _ = ad.read_session(ref, backup_dir=None, allow_active=True)
                matched.append((v, ir_probe.session_id, None))
            except PortSessionError as exc:
                if exc.code == "ERR_AMBIGUOUS_SESSION_PREFIX":
                    raise
                continue
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            raise PortSessionError(
                "ERR_AMBIGUOUS_SESSION_PREFIX",
                f"Session reference '{ref}' matched multiple vendors: {', '.join(m[0] for m in matched)}.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        raise PortSessionError(
            "ERR_SESSION_NOT_FOUND",
            f"Session '{ref}' not found across claude, codex, or agy.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    def _simulate_dry_run_or_preview(
        self,
        src_vendor: VendorId,
        dst_vendor: VendorId,
        src_session_id: str,
        git_state: GitWorktreeState,
        wt_mode: Literal["in-place", "new"],
        target_wt: str,
        target_cwd: str,
        wt_warnings: list[DiagnosticWarning],
        liveness_status: str,
        has_bg_tasks: bool,
        ids: PortIds,
        opts: PortOptions,
    ) -> tuple[PortResult, int, int, list[DiagnosticWarning]]:
        src_adapter = self.adapters[src_vendor]
        dst_adapter = self.adapters[dst_vendor]
        port_home = self._port_home()
        archive_dir = port_home / "archives" / ids.port_uuid

        raw_ir, read_warns = src_adapter.read_session(src_session_id, backup_dir=None, allow_active=opts.allow_active)
        env_bundle, env_r_warns = src_adapter.read_environment(raw_ir, git_state.roots, opts)
        raw_ir, env_bundle = _sync_tasks_and_plan(raw_ir, env_bundle)

        _, spanned_turns = render_archival_transcript(raw_ir)
        raw_ir = raw_ir.model_copy(update={"turns": spanned_turns})
        ir_json_bytes = (raw_ir.model_dump_json(indent=2) + "\n").encode("utf-8")
        session_ir_sha = hashlib.sha256(ir_json_bytes).hexdigest()

        blob_count = _count_would_be_blobs(raw_ir)
        if opts.no_redact:
            scrubbed_ir, redaction_count = raw_ir.model_copy(deep=True), 0
        else:
            scrubbed_ir, redaction_count = scrub_ir_leaves(raw_ir)

        sim_opts = opts.model_copy(update={"dry_run": True})
        dst_roots = (
            git_state.roots
            if wt_mode == "in-place"
            else git_state.roots.model_copy(update={"worktree_root": target_wt})
        )
        dry_tx = _DryRunTransactionStub(archive_dir, ids)
        env_res = dst_adapter.write_environment(env_bundle, dst_roots, target_cwd, ids, dry_tx, sim_opts)  # type: ignore[arg-type]
        _, disp_warns = src_adapter.dispose_source(raw_ir.session_id, sim_opts.on_source, port_home / "archived-sources", sim_opts)

        extra_warns: list[DiagnosticWarning] = []
        if liveness_status != "IDLE" and opts.allow_active:
            extra_warns.append(
                DiagnosticWarning(
                    code="WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT",
                    severity="warning",
                    message="Ported live snapshot of active source session via --allow-active.",
                    item_ref=raw_ir.session_id,
                )
            )
            if has_bg_tasks:
                extra_warns.append(
                    DiagnosticWarning(
                        code="WARN_ORPHAN_BACKGROUND_TASK",
                        severity="warning",
                        message="Active background task remains in source harness.",
                        item_ref=raw_ir.session_id,
                    )
                )
        if opts.expose_archive:
            if not any(w.code == "WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX" for w in env_res.warnings):
                extra_warns.append(
                    DiagnosticWarning(
                        code="WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX",
                        severity="security",
                        message=f"Exposed unredacted archive {archive_dir} to target sandbox.",
                    )
                )
            if str(archive_dir) not in env_res.cli_flags:
                env_res.cli_flags.extend(["--add-dir", str(archive_dir)])

        dst_ver = dst_adapter.detect_cli_version() or "unknown"
        capsule_path = Path(target_wt) / ".port_session" / ids.port_id / "capsule.md"
        all_warnings = _dedupe_warnings([*wt_warnings, *read_warns, *env_r_warns, *extra_warns, *env_res.warnings, *disp_warns])
        capsule_md = render_capsule_markdown(
            raw_ir,
            git_state,
            env_res,
            all_warnings,
            ids,
            dst_vendor,
            dst_ver,
            opts.strategy,
            target_cwd,
            wt_mode,
            archive_dir,
            opts.expose_archive,
            redact=not opts.no_redact,
        )
        tail_turns = slice_tail_window(scrubbed_ir.turns)
        session_res = dst_adapter.write_session(
            scrubbed_ir, tail_turns, capsule_md, capsule_path, target_wt, target_cwd, ids, dry_tx, sim_opts  # type: ignore[arg-type]
        )
        all_warnings = _dedupe_warnings([*all_warnings, *session_res.warnings])
        if session_res.strategy_executed != opts.strategy or session_res.warnings:
            capsule_md = render_capsule_markdown(
                raw_ir,
                git_state,
                env_res,
                all_warnings,
                ids,
                dst_vendor,
                dst_ver,
                session_res.strategy_executed,
                target_cwd,
                wt_mode,
                archive_dir,
                opts.expose_archive,
                fallback_reason=session_res.fallback_reason,
                redact=not opts.no_redact,
            )

        eff_disp: DispositionMode = (
            "keep" if any(w.code == "WARN_AGY_OFFLINE_ARCHIVE_KEPT" for w in disp_warns) else opts.on_source
        )
        repaired_cnt = sum(
            1 for t in raw_ir.turns for s in t.steps for p in s.tool_pairs if p.status == "interrupted_repaired"
        )
        manifest = ManifestV2(
            port_id=ids.port_id,
            port_uuid=ids.port_uuid,
            direction=f"{src_vendor}->{dst_vendor}",
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            source={
                "vendor": src_vendor,
                "cli_version": raw_ir.source_cli_version,
                "session_id": raw_ir.session_id,
                "disposition": eff_disp,
            },
            target={
                "vendor": dst_vendor,
                "cli_version": dst_ver,
                "session_id": session_res.target_session_id,
                "target_cwd": target_cwd,
            },
            strategy_requested=opts.strategy,
            strategy_executed=session_res.strategy_executed,
            fallback_reason=session_res.fallback_reason,
            rolled_back=False,
            counts={
                "ir_turns": len(raw_ir.turns),
                "injected_turns": session_res.injected_turns,
                "repaired_dangling_tools": repaired_cnt,
                "externalized_blobs": blob_count,
                "redactions": redaction_count,
                "dropped_events": raw_ir.dropped_events,
            },
            redaction_disabled=opts.no_redact,
            environment_items=env_res.manifest_items,
            degradation_codes=list(dict.fromkeys(w.code for w in all_warnings)),
            digests={
                "capsule_sha256": hashlib.sha256(capsule_md.encode("utf-8")).hexdigest(),
                "session_ir_sha256": session_ir_sha,
                "target_ledger_sha256": session_res.ledger_sha256,
            },
        )
        launch_argv = dst_adapter.build_launch_command(
            scrubbed_ir, session_res, env_res, capsule_path, target_cwd, ids, sim_opts
        )
        return (
            PortResult(
                manifest=manifest,
                capsule_path=str(capsule_path),
                archive_dir=str(archive_dir),
                launch_argv=launch_argv,
                exit_code=ExitCode.SUCCESS,
            ),
            estimate_tokens(capsule_md),
            len(raw_ir.tasks),
            all_warnings,
        )


    def port(self, opts: PortOptions) -> PortResult:
        real_cwd = canonical_path(opts.cwd_realpath)
        opts = opts.model_copy(update={"cwd_realpath": real_cwd})

        # Early active-session safety clamps (SPEC-01 §1.3)
        if opts.allow_active and opts.on_source in ("archive", "delete"):
            raise PortSessionError(
                "ERR_ACTIVE_DISPOSITION_FORBIDDEN",
                f"Cannot combine --allow-active with --on-source {opts.on_source}; only --on-source keep is permitted.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        if opts.allow_active and opts.worktree_mode == "in-place":
            raise PortSessionError(
                "ERR_ACTIVE_INPLACE_FORBIDDEN",
                "Cannot combine --allow-active with --worktree in-place.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        if opts.target_vendor is None:
            raise PortSessionError(
                "ERR_MISSING_TARGET_VENDOR",
                "Target vendor (--to claude|codex|agy) is required.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        dst_vendor = opts.target_vendor
        src_vendor, src_session_id, src_ledger_path = self._resolve_source_session(opts)
        src_adapter = self.adapters[src_vendor]
        dst_adapter = self.adapters[dst_vendor]

        liveness = src_adapter.check_liveness(src_session_id, src_ledger_path)
        git_state = inspect_git_state(real_cwd)
        codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        agy_cfg_dir = Path.home() / ".gemini" / "config"
        ids = derive_port_ids(git_state.roots, dst_vendor, opts.worktree_dir, codex_home, agy_cfg_dir)
        wt_mode, target_wt, target_cwd, wt_warnings = resolve_worktree_plan(opts, git_state, liveness, ids)

        if opts.dry_run:
            dry_res, _, _, _ = self._simulate_dry_run_or_preview(
                src_vendor,
                dst_vendor,
                src_session_id,
                git_state,
                wt_mode,
                target_wt,
                target_cwd,
                wt_warnings,
                liveness.status,
                liveness.has_background_tasks,
                ids,
                opts,
            )
            return dry_res

        if not opts.yes:
            if not opts.interactive_tty:
                raise PortSessionError(
                    "ERR_CONFIRMATION_REQUIRED",
                    "Non-interactive execution requires --yes (-y) to confirm port.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            preview_res, preview_cap_tok, preview_tasks_cnt, preview_warns = self._simulate_dry_run_or_preview(
                src_vendor,
                dst_vendor,
                src_session_id,
                git_state,
                wt_mode,
                target_wt,
                target_cwd,
                wt_warnings,
                liveness.status,
                liveness.has_background_tasks,
                ids,
                opts,
            )
            pm = preview_res.manifest
            est_branch = opts.target_branch or (
                f"port/{ids.port_id}/{git_state.branch}" if (wt_mode == "new" and git_state.branch) else git_state.branch
            )
            box = _render_preflight_box(
                ids=ids,
                src_vendor=src_vendor,
                src_ver=str(pm.source.get("cli_version") if pm else "unknown"),
                src_sid=str(pm.source.get("session_id") if pm else src_session_id),
                dst_vendor=dst_vendor,
                dst_ver=str(pm.target.get("cli_version") if pm else "unknown"),
                target_cwd=target_cwd,
                wt_mode=wt_mode,
                target_branch=est_branch,
                git_state=git_state,
                opts=opts,
                ir_turns=int(pm.counts.get("ir_turns", 0) if pm else 0),
                tail_turns=int(pm.counts.get("injected_turns", 0) if pm else 0),
                capsule_tokens=preview_cap_tok,
                redaction_count=int(pm.counts.get("redactions", 0) if pm else 0),
                blob_count=int(pm.counts.get("externalized_blobs", 0) if pm else 0),
                env_items_count=len(pm.environment_items) if pm else 0,
                tasks_count=preview_tasks_cnt,
                warnings=preview_warns,
                liveness_status=liveness.status,
            )
            sys.stderr.write(box)
            sys.stderr.flush()
            try:
                ans = input(f"Proceed with port {ids.port_id}? [Y/n]: ").strip().lower()
            except EOFError:
                ans = "n"
            if ans not in ("", "y", "yes"):
                raise PortSessionError(
                    "ERR_USER_DECLINED",
                    "Port cancelled at preflight confirmation.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )

        # Phase 1A: Pre-Port Source Backup (INIT -> BACKED_UP)
        pre_vendor_dirs = _snapshot_vendor_dirs()
        port_home = self._port_home()
        try:
            archive_dir = ensure_dir_0700(port_home / "archives" / ids.port_uuid)
            backup_source_dir = ensure_dir_0700(archive_dir / "backup" / "source")
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError):
                raise PortSessionError(
                    "ERR_SANDBOX_HOST_REQUIRED",
                    f"Cannot write to '{port_home}' due to sandbox restriction ({exc}); run port-session on the host.",
                    ExitCode.PREFLIGHT_BLOCKED,
                ) from exc
            raise
        src_adapter.backup_source(src_session_id, backup_source_dir, allow_active=opts.allow_active)

        raw_ir, read_warns = src_adapter.read_session(
            src_session_id, backup_dir=backup_source_dir, allow_active=opts.allow_active
        )
        canonical_src_sid = raw_ir.session_id
        env_bundle, env_read_warns = src_adapter.read_environment(raw_ir, git_state.roots, opts)
        raw_ir, env_bundle = _sync_tasks_and_plan(raw_ir, env_bundle)

        transcript_md, spanned_turns = render_archival_transcript(raw_ir)
        raw_ir = raw_ir.model_copy(update={"turns": spanned_turns})
        atomic_write_0600(archive_dir / "transcript.md", transcript_md)
        session_ir_sha = atomic_write_0600(
            archive_dir / "session_ir.json", raw_ir.model_dump_json(indent=2) + "\n"
        )

        active_warns: list[DiagnosticWarning] = []
        if liveness.status != "IDLE" and opts.allow_active:
            active_warns.append(
                DiagnosticWarning(
                    code="WARN_SOURCE_SESSION_ACTIVE_SNAPSHOT",
                    severity="warning",
                    message="Ported live snapshot of active source session via --allow-active.",
                    item_ref=canonical_src_sid,
                )
            )
            if liveness.has_background_tasks:
                active_warns.append(
                    DiagnosticWarning(
                        code="WARN_ORPHAN_BACKGROUND_TASK",
                        severity="warning",
                        message="Source background task remained running in source harness.",
                        item_ref=canonical_src_sid,
                    )
                )

        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tx = TransactionManager(archive_dir, ids)
        journal = RollbackJournalV2(
            port_uuid=ids.port_uuid,
            port_id=ids.port_id,
            lifecycle_state="INIT",
            created_at=created_at,
            source_vendor=src_vendor,
            target_vendor=dst_vendor,
            workdir_realpath=target_cwd,
            git_worktree=WorktreeJournal(
                mode=wt_mode,
                is_git=git_state.roots.is_git,
                main_checkout_root=git_state.roots.main_checkout_root if git_state.roots.is_git else None,
            ),
            source_disposition=SourceDispositionJournal(
                session_id=canonical_src_sid,
                source_cwd_realpath=real_cwd,
                mode="keep",
                was_active=(liveness.status != "IDLE"),
                backup_dir=str(backup_source_dir),
                target_session_id=ids.target_session_id,
            ),
        )
        tx.initialize(journal)
        tx.transition("BACKED_UP")

        capsule_path = Path(target_wt) / ".port_session" / ids.port_id / "capsule.md"
        dst_ver = dst_adapter.detect_cli_version() or "unknown"
        blob_count = 0
        redaction_count = 0
        env_res = EnvWriteResult()
        session_res = SessionWriteResult(target_session_id=ids.target_session_id, strategy_executed=opts.strategy)
        all_warnings: list[DiagnosticWarning] = list(wt_warnings)

        # Phase 1B & 1C: Target Materialization & Hard Validation Barrier
        try:
            clone_warns: list[DiagnosticWarning] = []
            if wt_mode == "new":
                if git_state.roots.is_git:
                    created_branch, post_porcelain_sha, copied_ignored, clone_warns = clone_dirty_worktree(
                        git_state.roots.worktree_root, target_wt, ids, archive_dir / "patches", opts
                    )
                    git_state = git_state.model_copy(update={"copied_ignored_files": copied_ignored})
                    assert tx.journal is not None
                    tx.journal.git_worktree.created_worktree_path = target_wt
                    tx.journal.git_worktree.created_branch = created_branch
                    tx.journal.git_worktree.post_clone_porcelain_sha256 = post_porcelain_sha
                    excl_file = _resolve_git_exclude_file(git_state.roots.worktree_root)
                    if excl_file:
                        tx.journal.git_exclude_path = excl_file
                    tx._flush()
                else:
                    cow_warn = clone_plain_dir_cow(
                        git_state.roots.worktree_root, target_wt, shallow=opts.shallow_dir_clone
                    )
                    clone_warns = [cow_warn]
                    assert tx.journal is not None
                    tx.journal.git_worktree.created_worktree_path = target_wt
                    tx._flush()
                Path(target_cwd).mkdir(parents=True, exist_ok=True)

            dst_roots = resolve_git_roots(target_cwd)
            scrubbed_ir, blob_count, redaction_count = externalize_and_scrub_ir(
                raw_ir, archive_dir / "blobs", redact=not opts.no_redact
            )
            if opts.no_redact:
                sys.stderr.write(
                    f"[WARN] --no-redact set: secrets may be written to {capsule_path}\n"
                )

            env_res = dst_adapter.write_environment(env_bundle, dst_roots, target_cwd, ids, tx, opts)
            expose_warns: list[DiagnosticWarning] = []
            if opts.expose_archive:
                if not any(w.code == "WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX" for w in env_res.warnings):
                    expose_warns.append(
                        DiagnosticWarning(
                            code="WARN_UNREDACTED_ARCHIVE_EXPOSED_TO_SANDBOX",
                            severity="security",
                            message=f"Exposed unredacted archive {archive_dir} to target sandbox via --add-dir.",
                        )
                    )
                if str(archive_dir) not in env_res.cli_flags:
                    env_res.cli_flags.extend(["--add-dir", str(archive_dir)])

            all_warnings = _dedupe_warnings(
                [*wt_warnings, *clone_warns, *read_warns, *env_read_warns, *active_warns, *env_res.warnings, *expose_warns]
            )
            capsule_md = render_capsule_markdown(
                raw_ir,
                git_state,
                env_res,
                all_warnings,
                ids,
                dst_vendor,
                dst_ver,
                opts.strategy,
                target_cwd,
                wt_mode,
                archive_dir,
                opts.expose_archive,
                redact=not opts.no_redact,
            )
            tail_turns = slice_tail_window(scrubbed_ir.turns)
            session_res = dst_adapter.write_session(
                scrubbed_ir, tail_turns, capsule_md, capsule_path, target_wt, target_cwd, ids, tx, opts
            )
            _record_newly_created_vendor_dirs(pre_vendor_dirs, tx)

            if session_res.strategy_executed != opts.strategy or session_res.warnings or session_res.fallback_reason:
                all_warnings = _dedupe_warnings([*all_warnings, *session_res.warnings])
                capsule_md = render_capsule_markdown(
                    raw_ir,
                    git_state,
                    env_res,
                    all_warnings,
                    ids,
                    dst_vendor,
                    dst_ver,
                    session_res.strategy_executed,
                    target_cwd,
                    wt_mode,
                    archive_dir,
                    opts.expose_archive,
                    fallback_reason=session_res.fallback_reason,
                    redact=not opts.no_redact,
                )
                tx.write_created_file(capsule_path, capsule_md, mode=0o600)

            tx.transition("TARGET_MATERIALIZED")
            dst_adapter.validate_target(session_res, env_res, capsule_path, target_wt, target_cwd)
            tx.transition("TARGET_VALIDATED")
        except BaseException as exc:
            if (
                isinstance(exc, PortSessionError)
                and exc.exit_code == ExitCode.PREFLIGHT_BLOCKED
                and tx.journal is not None
                and not tx.journal.mutations
                and not tx.journal.git_worktree.created_worktree_path
            ):
                shutil.rmtree(archive_dir, ignore_errors=True)
                raise

            _record_newly_created_vendor_dirs(pre_vendor_dirs, tx)
            err_code = exc.code if isinstance(exc, PortSessionError) else "ERR_TARGET_VALIDATION_FAILED"
            err_msg = exc.message if isinstance(exc, PortSessionError) else str(exc)
            try:
                self.rollback(ids.port_uuid, force=True, restore_source=False)
            except Exception:  # noqa: BLE001
                pass

            err_manifest = ManifestV2(
                port_id=ids.port_id,
                port_uuid=ids.port_uuid,
                direction=f"{src_vendor}->{dst_vendor}",
                created_at=created_at,
                source={"vendor": src_vendor, "cli_version": raw_ir.source_cli_version, "session_id": canonical_src_sid, "disposition": "keep"},
                target={"vendor": dst_vendor, "cli_version": dst_ver, "session_id": ids.target_session_id, "target_cwd": target_cwd},
                strategy_requested=opts.strategy,
                strategy_executed=session_res.strategy_executed,
                fallback_reason=session_res.fallback_reason or err_msg,
                rolled_back=True,
                counts={"ir_turns": len(raw_ir.turns), "injected_turns": 0, "repaired_dangling_tools": 0, "externalized_blobs": blob_count, "redactions": redaction_count, "dropped_events": raw_ir.dropped_events},
                redaction_disabled=opts.no_redact,
                environment_items=env_res.manifest_items,
                degradation_codes=list(dict.fromkeys([*(w.code for w in all_warnings), err_code])),
                digests={"capsule_sha256": None, "session_ir_sha256": session_ir_sha, "target_ledger_sha256": None},
            )
            atomic_write_0600(archive_dir / "manifest.json", err_manifest.model_dump_json(indent=2) + "\n")
            err_res = PortResult(
                manifest=err_manifest,
                capsule_path=str(capsule_path),
                archive_dir=str(archive_dir),
                exit_code=ExitCode.AUTO_ROLLED_BACK,
                error_code=err_code,
            )
            raise PortSessionError(err_code, err_msg, ExitCode.AUTO_ROLLED_BACK, result=err_res) from exc

        # Phase 2: Source Disposition, Audit Manifests, & Supervised Launch
        archived_dir, disp_warns = src_adapter.dispose_source(
            canonical_src_sid, opts.on_source, port_home / "archived-sources", opts
        )
        _record_newly_created_vendor_dirs(pre_vendor_dirs, tx)
        effective_disposition: DispositionMode = (
            "keep" if any(w.code == "WARN_AGY_OFFLINE_ARCHIVE_KEPT" for w in disp_warns) else opts.on_source
        )
        if disp_warns:
            all_warnings = _dedupe_warnings([*all_warnings, *disp_warns])
            capsule_md = render_capsule_markdown(
                raw_ir,
                git_state,
                env_res,
                all_warnings,
                ids,
                dst_vendor,
                dst_ver,
                session_res.strategy_executed,
                target_cwd,
                wt_mode,
                archive_dir,
                opts.expose_archive,
                fallback_reason=session_res.fallback_reason,
                redact=not opts.no_redact,
            )
            tx.write_created_file(capsule_path, capsule_md, mode=0o600)

        capsule_sha = hashlib.sha256(capsule_path.read_bytes()).hexdigest()
        repaired_cnt = sum(
            1 for t in raw_ir.turns for s in t.steps for p in s.tool_pairs if p.status == "interrupted_repaired"
        )
        manifest = ManifestV2(
            port_id=ids.port_id,
            port_uuid=ids.port_uuid,
            direction=f"{src_vendor}->{dst_vendor}",
            created_at=created_at,
            source={
                "vendor": src_vendor,
                "cli_version": raw_ir.source_cli_version,
                "session_id": canonical_src_sid,
                "disposition": effective_disposition,
            },
            target={
                "vendor": dst_vendor,
                "cli_version": dst_ver,
                "session_id": session_res.target_session_id,
                "target_cwd": target_cwd,
            },
            strategy_requested=opts.strategy,
            strategy_executed=session_res.strategy_executed,
            fallback_reason=session_res.fallback_reason,
            rolled_back=False,
            counts={
                "ir_turns": len(raw_ir.turns),
                "injected_turns": session_res.injected_turns,
                "repaired_dangling_tools": repaired_cnt,
                "externalized_blobs": blob_count,
                "redactions": redaction_count,
                "dropped_events": raw_ir.dropped_events,
            },
            redaction_disabled=opts.no_redact,
            environment_items=env_res.manifest_items,
            degradation_codes=list(dict.fromkeys(w.code for w in all_warnings)),
            digests={
                "capsule_sha256": capsule_sha,
                "session_ir_sha256": session_ir_sha,
                "target_ledger_sha256": session_res.ledger_sha256,
            },
        )
        manifest_raw = manifest.model_dump_json(indent=2) + "\n"
        ws_manifest_path = Path(target_wt) / ".port_session" / ids.port_id / "manifest.json"
        tx.write_created_file(ws_manifest_path, manifest_raw, mode=0o600)
        atomic_write_0600(archive_dir / "manifest.json", manifest_raw)

        assert tx.journal is not None
        tx.journal.source_disposition.mode = effective_disposition
        tx.journal.source_disposition.archived_source_dir = archived_dir
        tx._flush()

        if effective_disposition in ("archive", "delete"):
            tx.transition("SOURCE_DISPOSED")
        else:
            tx.create_by_id_symlink()

        launch_argv = dst_adapter.build_launch_command(
            scrubbed_ir, session_res, env_res, capsule_path, target_cwd, ids, opts
        )
        should_launch = not opts.no_launch and (opts.force_launch or not opts.json_output)
        if should_launch:
            child_exit = self.launch_supervised_child(
                launch_argv, target_cwd, env_res.ephemeral_paths, tx.journal, opts
            )
            if child_exit == ExitCode.AUTO_ROLLED_BACK:
                rb_manifest = manifest.model_copy(update={"rolled_back": True})
                crash_res = PortResult(
                    manifest=rb_manifest,
                    capsule_path=str(capsule_path),
                    archive_dir=str(archive_dir),
                    launch_argv=launch_argv,
                    exit_code=ExitCode.AUTO_ROLLED_BACK,
                    error_code="ERR_TARGET_EARLY_CRASH",
                )
                raise PortSessionError(
                    "ERR_TARGET_EARLY_CRASH",
                    f"Target CLI '{launch_argv[0]}' crashed in <5.0s; automatically rolled back port {ids.port_id}.",
                    ExitCode.AUTO_ROLLED_BACK,
                    result=crash_res,
                )

        tx.transition("COMPLETED")
        return PortResult(
            manifest=manifest,
            capsule_path=str(capsule_path),
            archive_dir=str(archive_dir),
            launch_argv=launch_argv,
            exit_code=ExitCode.SUCCESS,
        )


    def rollback(
        self,
        port_ref: str,
        force: bool = False,
        restore_snapshot: bool = False,
        restore_source: bool = True,
        strict_db_restore: bool = False,
    ) -> tuple[RollbackJournalV2, list[DiagnosticWarning]]:
        port_home = self._port_home()
        journal, warnings = TransactionManager.execute_rollback(
            port_ref=port_ref,
            adapters=self.adapters,
            archive_base=port_home,
            force=force,
            restore_snapshot=restore_snapshot,
            restore_source=restore_source,
            strict_db_restore=strict_db_restore,
        )

        # Clean empty sessions-index.json in newly created Claude project dirs & prune empty created_dirs post-Step-6
        created_set = set(journal.created_dirs)
        if journal.target_vendor == "claude":
            claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
            projects_dir = claude_dir / "projects"
            if projects_dir.is_dir():
                for proj_d in list(projects_dir.iterdir()):
                    if not proj_d.is_dir():
                        continue
                    real_proj = canonical_path(proj_d)
                    idx_f = proj_d / "sessions-index.json"
                    if real_proj in created_set and idx_f.is_file():
                        try:
                            idx_doc = json.loads(idx_f.read_text(encoding="utf-8"))
                            if isinstance(idx_doc, dict) and idx_doc.get("entries") == []:
                                idx_f.unlink()
                        except (OSError, json.JSONDecodeError):
                            pass

        for dir_str in sorted(created_set, key=lambda d: (len(Path(d).parts), d), reverse=True):
            try:
                dp = Path(dir_str)
                if dp.is_dir() and not os.path.islink(dp):
                    dp.rmdir()
            except OSError:
                pass

        return journal, warnings

    def list_sessions(
        self,
        vendor: VendorId | Literal["all"],
        cwd: str | None,
        include_all: bool,
        include_exec: bool,
        limit: int,
    ) -> list[SessionSummary]:
        real_cwd = canonical_path(cwd) if (cwd and not include_all) else None
        vendors: list[VendorId] = list(_ALL_VENDORS) if vendor == "all" else [vendor]
        items: list[SessionSummary] = []
        for v in vendors:
            ad = self.adapters.get(v)
            if ad is not None:
                items.extend(ad.discover_sessions(real_cwd, include_all=include_all, include_exec=include_exec))
        items.sort(key=lambda s: s.updated_at_ms, reverse=True)
        return items[:limit] if limit > 0 else items

    def inspect_target(self, ref: str, vendor: VendorId | None, cwd: str) -> dict[str, Any]:
        port_home = self._port_home()
        real_cwd = canonical_path(cwd)
        ref_s = ref.strip()

        is_port_ref = (
            ref_s.startswith("ps-")
            or (port_home / "by-id" / ref_s / "rollback.json").is_file()
            or (port_home / "archives" / ref_s / "rollback.json").is_file()
        )
        if is_port_ref and vendor is None:
            archive_dir = TransactionManager._resolve_archive_dir(ref_s, port_home)
            rb_path = archive_dir / "rollback.json"
            journal = RollbackJournalV2.model_validate_json(rb_path.read_text(encoding="utf-8"))
            m_path = archive_dir / "manifest.json"
            manifest_dict = json.loads(m_path.read_text(encoding="utf-8")) if m_path.is_file() else None

            latest_by_path: dict[str, MutationRecord] = {}
            for rec in journal.mutations:
                latest_by_path[rec.abs_path] = rec
            modified_files: list[str] = []
            for abs_p, rec in latest_by_path.items():
                mp = Path(abs_p)
                if mp.is_file():
                    cur_sha = hashlib.sha256(mp.read_bytes()).hexdigest()
                    if cur_sha != rec.post_sha256:
                        modified_files.append(abs_p)

            wt_dirty = False
            if (
                journal.git_worktree.mode == "new"
                and journal.git_worktree.is_git
                and journal.git_worktree.created_worktree_path
                and journal.git_worktree.post_clone_porcelain_sha256
                and os.path.isdir(journal.git_worktree.created_worktree_path)
            ):
                wt_dirty = (
                    compute_porcelain_v2_digest(journal.git_worktree.created_worktree_path)
                    != journal.git_worktree.post_clone_porcelain_sha256
                )

            return {
                "kind": "port",
                "port_id": journal.port_id,
                "port_uuid": journal.port_uuid,
                "manifest": manifest_dict,
                "rollback": journal.model_dump(),
                "drift": {
                    "modified_files": modified_files,
                    "worktree_dirty": wt_dirty,
                },
            }

        # Read-only session inspection (zero disk writes / zero archive dirs!)
        probe_opts = PortOptions(
            source_vendor=vendor or "auto",
            session_ref=ref_s,
            cwd_realpath=real_cwd,
            dry_run=True,
        )
        src_vendor, sid, ledger_p = self._resolve_source_session(probe_opts)
        src_adapter = self.adapters[src_vendor]
        liveness = src_adapter.check_liveness(sid, ledger_p)
        ir, r_warns = src_adapter.read_session(sid, backup_dir=None, allow_active=True)
        eff_cwd = ir.source_cwd_realpath or real_cwd
        git_state = inspect_git_state(eff_cwd)
        bundle, e_warns = src_adapter.read_environment(
            ir, git_state.roots, probe_opts.model_copy(update={"cwd_realpath": eff_cwd})
        )
        ir, bundle = _sync_tasks_and_plan(ir, bundle)
        return {
            "kind": "session",
            "vendor": src_vendor,
            "session_id": ir.session_id,
            "title": ir.title,
            "cwd_realpath": eff_cwd,
            "liveness": liveness.model_dump(),
            "turns": len(ir.turns),
            "tasks": len(ir.tasks),
            "environment_counts": {
                "rules": len(bundle.rules),
                "memories": len(bundle.memories),
                "skills": len(bundle.skills),
                "subagents": len(bundle.subagents),
                "plugins": len(bundle.plugins),
                "hooks": len(bundle.hooks),
                "mcp_servers": len(bundle.mcp_servers) + sum(len(p.mcp_servers) for p in bundle.plugins),
            },
            "warnings": [w.model_dump() for w in _dedupe_warnings([*r_warns, *e_warns])],
        }

    def history(self, cwd: str | None, include_all: bool, limit: int) -> list[ManifestV2]:
        port_home = self._port_home()
        archives_dir = port_home / "archives"
        if not archives_dir.is_dir():
            return []
        real_cwd = canonical_path(cwd) if (cwd and not include_all) else None
        out: list[ManifestV2] = []
        for mf in sorted(archives_dir.glob("*/manifest.json"), reverse=True):
            try:
                m = ManifestV2.model_validate_json(mf.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if real_cwd is not None:
                t_cwd = str(m.target.get("target_cwd") or "")
                matches_cwd = t_cwd == real_cwd or t_cwd.startswith(real_cwd + os.sep)
                if not matches_cwd:
                    rb_f = mf.parent / "rollback.json"
                    if rb_f.is_file():
                        try:
                            rb_d = json.loads(rb_f.read_text(encoding="utf-8"))
                            s_cwd = str(rb_d.get("source_disposition", {}).get("source_cwd_realpath") or "")
                            matches_cwd = s_cwd == real_cwd
                        except (OSError, json.JSONDecodeError):
                            pass
                if not matches_cwd:
                    continue
            out.append(m)
        out.sort(key=lambda item: (item.created_at, item.port_uuid), reverse=True)
        return out[:limit] if limit > 0 else out

    def doctor(self, cwd: str) -> dict[str, Any]:
        real_cwd = canonical_path(cwd)
        port_home = self._port_home()
        sandbox_blocked = False
        ph_mode = 0
        try:
            ensure_dir_0700(port_home)
            ph_mode = stat.S_IMODE(port_home.stat().st_mode)
            port_home = Path(canonical_path(port_home))
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError):
                sandbox_blocked = True
            else:
                raise

        binaries: dict[str, str | None] = {}
        for v in _ALL_VENDORS:
            ad = self.adapters.get(v)
            binaries[v] = ad.detect_cli_version() if ad is not None else None

        agy_conv_dir = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
        try:
            if agy_conv_dir.exists():
                os.listdir(agy_conv_dir)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError):
                sandbox_blocked = True

        sqlite_checks: dict[str, bool] = {}
        codex_db = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "state_5.sqlite"
        try:
            if codex_db.is_file():
                c = sqlite_ro_backup(codex_db)
                c.close()
                sqlite_checks["codex_state_5"] = True
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError):
                sandbox_blocked = True
            else:
                sqlite_checks["codex_state_5"] = False
        except Exception:  # noqa: BLE001
            sqlite_checks["codex_state_5"] = False

        agy_db_cands = [
            Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db",
            Path.home() / ".gemini" / "config" / "conversation_summaries.db",
            Path.home() / ".gemini" / "conversation_summaries.db",
        ]
        try:
            for agy_db in agy_db_cands:
                if agy_db.is_file():
                    c = sqlite_ro_backup(agy_db)
                    c.close()
                    sqlite_checks["agy_summaries"] = True
                    break
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError):
                sandbox_blocked = True
            else:
                sqlite_checks["agy_summaries"] = False
        except Exception:  # noqa: BLE001
            sqlite_checks["agy_summaries"] = False

        roots = resolve_git_roots(real_cwd)
        excl_path = _resolve_git_exclude_file(roots.worktree_root) if roots.is_git else None
        ok = (ph_mode == 0o700) and not sandbox_blocked and all(sqlite_checks.values())
        return {
            "ok": ok,
            "cwd_realpath": real_cwd,
            "binaries": binaries,
            "port_home": {"path": str(port_home), "mode": oct(ph_mode), "mode_0700": ph_mode == 0o700},
            "sqlite_ro": sqlite_checks,
            "git_exclude_path": excl_path,
            "sandbox_blocked": sandbox_blocked,
        }

    def launch_supervised_child(
        self,
        argv: list[str],
        target_cwd: str,
        ephemeral_paths: list[str],
        journal: RollbackJournalV2,
        opts: PortOptions,
    ) -> ExitCode:
        saved_handlers: dict[int, Any] = {}
        for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    saved_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, signal.SIG_IGN if sig == signal.SIGINT else signal.SIG_DFL)
                except (OSError, ValueError):
                    pass

        t0 = time.monotonic()
        returncode = 1
        try:
            proc = subprocess.run(argv, cwd=target_cwd, check=False)
            returncode = proc.returncode
        finally:
            for sig, prev in saved_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (OSError, ValueError):
                    pass

            for ep_str in ephemeral_paths:
                ep = Path(ep_str)
                if ep.name.startswith("pu-") and opts.persist_user_mcp:
                    continue
                try:
                    if os.path.isdir(ep) and not os.path.islink(ep):
                        shutil.rmtree(ep, ignore_errors=True)
                    elif os.path.lexists(ep):
                        ep.unlink()
                except OSError:
                    pass

                if ep.name.startswith("pu-"):
                    agy_cfg_json = Path.home() / ".gemini" / "config" / "config.json"
                    if agy_cfg_json.is_file():
                        try:
                            cfg_doc = json.loads(agy_cfg_json.read_text(encoding="utf-8"))
                            if isinstance(cfg_doc, dict):
                                changed = False
                                if ep.name in cfg_doc:
                                    del cfg_doc[ep.name]
                                    changed = True
                                plugs = cfg_doc.get("plugins")
                                if isinstance(plugs, dict) and ep.name in plugs:
                                    del plugs[ep.name]
                                    changed = True
                                if changed:
                                    atomic_write_0600(agy_cfg_json, json.dumps(cfg_doc, indent=2) + "\n")
                        except (OSError, json.JSONDecodeError):
                            pass

        elapsed = time.monotonic() - t0
        if returncode != 0 and elapsed < 5.0:
            if opts.auto_rollback_on_crash:
                self.rollback(journal.port_uuid, force=True, restore_source=True)
                return ExitCode.AUTO_ROLLED_BACK
            if journal.source_disposition.mode in ("archive", "delete") and opts.interactive_tty:
                try:
                    ans = input(
                        f"Target CLI exited {returncode} after {elapsed:.1f}s. "
                        f"Roll back source session {journal.source_disposition.session_id} now? [Y/n]: "
                    ).strip().lower()
                except EOFError:
                    ans = "n"
                if ans in ("", "y", "yes"):
                    self.rollback(journal.port_uuid, force=True, restore_source=True)
                    return ExitCode.AUTO_ROLLED_BACK

        return ExitCode.SUCCESS
