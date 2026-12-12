"""CLI parser, 5-step interactive TTY wizard, preflight UX, and --json machine emitter (ARCH-01 §7, SPEC-03 §4)."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from typing import Any, NoReturn, cast

from port_session import __version__
from port_session.git_ops import inspect_git_state
from port_session.models import (
    DispositionMode,
    ExitCode,
    PortOptions,
    PortResult,
    PortSessionError,
    VendorId,
    WorktreeMode,
)
from port_session.orchestrator import Orchestrator
from port_session.utils.paths import canonical_path

_SUBCOMMANDS = frozenset({"port", "list", "inspect", "rollback", "history", "doctor"})
_PASSTHROUGH_TOP_FLAGS = frozenset({"-h", "--help", "--version"})
_VALID_VENDORS: tuple[VendorId, VendorId, VendorId] = ("claude", "codex", "agy")


class _PortArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass converting parse errors into Exit 2 `ERR_INVALID_ARGUMENTS`."""

    def error(self, message: str) -> NoReturn:
        raise PortSessionError("ERR_INVALID_ARGUMENTS", message, ExitCode.PREFLIGHT_BLOCKED)


def build_parser() -> argparse.ArgumentParser:
    """Build harmonized `port-session` CLI parser with all SPEC-01..03 flags & aliases."""
    parser = _PortArgumentParser(
        prog="port-session",
        description="Cross-vendor AI coding session & environment porter (claude <-> codex <-> agy).",
    )
    parser.add_argument("--version", action="version", version=f"port-session {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand", parser_class=_PortArgumentParser)

    # 1. `port` (default subcommand)
    p_port = subparsers.add_parser("port", help="Port a session and environment across harnesses.")
    p_port.add_argument("session_pos", nargs="?", default=None, help="Optional <session-id> to port.")
    p_port.add_argument("--from", dest="source_vendor", choices=["claude", "codex", "agy", "auto"], default="auto")
    p_port.add_argument("--to", dest="target_vendor", choices=["claude", "codex", "agy"], default=None)
    p_port.add_argument("--session", dest="session_opt", default=None, help="Session ID, prefix, title, or 'latest'.")
    p_port.add_argument("--cwd", "--workdir", dest="cwd", default=None, help="Workspace directory.")
    p_port.add_argument("--strategy", choices=["hybrid", "capsule"], default="hybrid")

    # Lifecycle & Git flags (SPEC-01)
    p_port.add_argument("--on-source", dest="on_source", choices=["keep", "archive", "delete"], default=None)
    p_port.add_argument(
        "--worktree",
        "--worktree-mode",
        dest="worktree_mode",
        choices=["auto", "in-place", "new", "new-worktree"],
        default=None,
    )
    p_port.add_argument("--worktree-dir", dest="worktree_dir", default=None)
    p_port.add_argument("--target-branch", dest="target_branch", default=None)
    p_port.add_argument("--allow-active", "--force-live", dest="allow_active", action="store_true")
    p_port.add_argument("--confirm-offline-agy-archive", dest="confirm_offline_agy_archive", action="store_true")
    p_port.add_argument("--force-inplace-with-keep", dest="force_inplace_with_keep", action="store_true")
    p_port.add_argument("--evacuate-vendor-worktree", dest="evacuate_vendor_worktree", action="store_true")
    p_port.add_argument("--shallow-dir-clone", dest="shallow_dir_clone", action="store_true")
    p_port.add_argument("--skip-env-files", dest="skip_env_files", action="store_true")
    p_port.add_argument("--no-copy-ignored-local", dest="no_copy_ignored_local", action="store_true")
    p_port.add_argument("--max-ignored-file-mb", dest="max_ignored_file_mb", type=int, default=50)
    p_port.add_argument("--auto-rollback-on-crash", dest="auto_rollback_on_crash", action="store_true")

    # Environment & Security flags (SPEC-02 / SPEC-03)
    p_port.add_argument("--no-env", dest="no_env", action="store_true")
    p_port.add_argument("--commit-env", dest="commit_env", action="store_true")
    p_port.add_argument(
        "--include-global-memory",
        dest="include_global_memory",
        nargs="?",
        const="ephemeral",
        default="off",
        choices=["off", "ephemeral", "fenced"],
    )
    p_port.add_argument("--persist-global-memory", dest="persist_global_memory", action="store_true")
    p_port.add_argument("--include-global-skills", dest="include_global_skills", action="store_true")
    p_port.add_argument("--import-user-plugins", dest="import_user_plugins", action="store_true")
    p_port.add_argument("--include-user-mcp", dest="include_user_mcp", action="store_true")
    p_port.add_argument("--persist-user-mcp", dest="persist_user_mcp", action="store_true")
    p_port.add_argument("--mcp-http-bridge", dest="mcp_http_bridge", action="store_true")
    p_port.add_argument("--trust-target", dest="trust_target", action="store_true", default=None)
    p_port.add_argument("--no-trust-target", dest="trust_target", action="store_false")
    p_port.add_argument("--enable-ported-hooks", dest="enable_ported_hooks", action="store_true", default=None)
    p_port.add_argument("--no-enable-ported-hooks", dest="enable_ported_hooks", action="store_false")
    p_port.add_argument("--force-degraded-hooks", dest="force_degraded_hooks", action="store_true")
    p_port.add_argument("--allow-dangerous-permissions", dest="allow_dangerous_permissions", action="store_true")
    p_port.add_argument("--target-model", dest="target_model", default=None)
    p_port.add_argument("--target-effort", dest="target_effort", default=None)
    p_port.add_argument("--no-redact", dest="no_redact", action="store_true")
    p_port.add_argument("--expose-archive", dest="expose_archive", action="store_true")

    # Execution flags
    p_port.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_port.add_argument("--no-launch", dest="no_launch", action="store_true")
    p_port.add_argument("--launch", dest="force_launch", action="store_true")
    p_port.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_port.add_argument("--json", dest="json_output", action="store_true")

    # 2. `list`
    p_list = subparsers.add_parser("list", help="List discoverable sessions across harnesses.")
    p_list.add_argument("--from", dest="vendor", choices=["claude", "codex", "agy", "all"], default="all")
    p_list.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_list.add_argument("--all", "--all-workspaces", dest="include_all", action="store_true")
    p_list.add_argument("--include-exec", dest="include_exec", action="store_true")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--json", dest="json_output", action="store_true")

    # 3. `inspect`
    p_insp = subparsers.add_parser("inspect", help="Inspect a session or completed port.")
    p_insp.add_argument("ref", help="<session-id> or <port-id>.")
    p_insp.add_argument("--from", dest="vendor", choices=["claude", "codex", "agy"], default=None)
    p_insp.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_insp.add_argument("--json", dest="json_output", action="store_true")

    # 4. `rollback`
    p_rb = subparsers.add_parser("rollback", help="Roll back a port and restore source/target state.")
    p_rb.add_argument("port_ref", help="<port-id> or <port-uuid>.")
    p_rb.add_argument("--force", action="store_true")
    p_rb.add_argument("--restore-snapshot", dest="restore_snapshot", action="store_true")
    p_rb.add_argument("--no-restore-source", dest="no_restore_source", action="store_true")
    p_rb.add_argument("--strict-db-restore", dest="strict_db_restore", action="store_true")
    p_rb.add_argument("--json", dest="json_output", action="store_true")

    # 5. `history`
    p_hist = subparsers.add_parser("history", help="Show audit history of ports.")
    p_hist.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_hist.add_argument("--all", "--all-workspaces", dest="include_all", action="store_true")
    p_hist.add_argument("--limit", type=int, default=25)
    p_hist.add_argument("--json", dest="json_output", action="store_true")

    # 6. `doctor`
    p_doc = subparsers.add_parser("doctor", help="Check harness CLIs, permissions, and SQLite access.")
    p_doc.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_doc.add_argument("--json", dest="json_output", action="store_true")

    return parser


def _prompt_tty(prompt_text: str) -> str:
    try:
        return input(prompt_text).strip()
    except EOFError as exc:
        raise PortSessionError(
            "ERR_USER_DECLINED",
            "Interactive wizard aborted on EOF.",
            ExitCode.PREFLIGHT_BLOCKED,
        ) from exc


def _confirm_shared_worktree_tty() -> None:
    ans = _prompt_tty(
        "\n[WARN_SHARED_WORKTREE_CONFLICT_RISK] Sharing the working tree in-place while keeping the source "
        "session risks concurrent edit conflicts. Confirm --worktree in-place? [y/N]: "
    ).lower()
    if ans not in ("y", "yes"):
        raise PortSessionError(
            "ERR_USER_DECLINED",
            "Declined shared in-place worktree confirmation.",
            ExitCode.PREFLIGHT_BLOCKED,
        )


def _run_interactive_wizard(
    orch: Orchestrator,
    opts: PortOptions,
    worktree_explicit: bool,
) -> PortOptions:
    """Execute 5-step interactive TTY wizard when --to or --session is omitted (SPEC-03 §4.3.1)."""
    cur = opts.model_copy(deep=True)

    # Step 1: Source Session picker (with `tab`/`all` workspace toggle)
    if cur.session_ref is None:
        show_all = False
        while True:
            v_filter = "all" if cur.source_vendor == "auto" else cur.source_vendor
            sessions = orch.list_sessions(v_filter, cur.cwd_realpath, include_all=show_all, include_exec=False, limit=20)
            if not sessions and not show_all:
                show_all = True
                sessions = orch.list_sessions(v_filter, cur.cwd_realpath, include_all=True, include_exec=False, limit=20)
            if not sessions:
                raise PortSessionError(
                    "ERR_SESSION_NOT_FOUND",
                    f"No sessions found in '{cur.cwd_realpath}'.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )

            scope_lbl = "all workspaces" if show_all else cur.cwd_realpath
            sys.stderr.write(f"\n[Step 1/5] Select source session ({scope_lbl}; type 'all' to toggle):\n")
            for idx, s in enumerate(sessions, start=1):
                badge = "[IDLE]" if s.liveness == "IDLE" else "[ACTIVE]"
                label = s.title or s.preview or s.session_id
                sys.stderr.write(f"  {idx}) {badge} {s.vendor}:{s.session_id[:12]} — {label[:60]}\n")
            choice = _prompt_tty("Source session [1]: ")
            if choice.lower() in ("tab", "all", "\t"):
                show_all = not show_all
                continue
            if not choice:
                chosen = sessions[0]
            elif choice.isdigit() and 1 <= int(choice) <= len(sessions):
                chosen = sessions[int(choice) - 1]
            else:
                matches = [s for s in sessions if s.session_id.startswith(choice) or s.title == choice]
                if not matches:
                    raise PortSessionError(
                        "ERR_SESSION_NOT_FOUND",
                        f"Invalid session selection '{choice}'.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                chosen = matches[0]
            cur.source_vendor = chosen.vendor
            cur.session_ref = chosen.session_id
            break

    # Step 2: Target Harness picker
    if cur.target_vendor is None:
        target_choices = [v for v in _VALID_VENDORS if v != cur.source_vendor] or list(_VALID_VENDORS)
        sys.stderr.write("\n[Step 2/5] Select target harness:\n")
        for idx, tv in enumerate(target_choices, start=1):
            sys.stderr.write(f"  {idx}) {tv}\n")
        t_ans = _prompt_tty(f"Target harness [{target_choices[0]}]: ").lower()
        if not t_ans:
            cur.target_vendor = target_choices[0]
        elif t_ans.isdigit() and 1 <= int(t_ans) <= len(target_choices):
            cur.target_vendor = target_choices[int(t_ans) - 1]
        elif t_ans in _VALID_VENDORS:
            cur.target_vendor = cast(VendorId, t_ans)
        else:
            raise PortSessionError("ERR_INVALID_ARGUMENTS", f"Invalid target harness '{t_ans}'.", ExitCode.PREFLIGHT_BLOCKED)

    # Step 3: Source Disposition picker
    if not cur.on_source_explicit:
        agy_note = " (offline agy snapshot + clean)" if cur.source_vendor == "agy" else ""
        d_ans = _prompt_tty(f"\n[Step 3/5] Source disposition — [K]eep (default) / [A]rchive{agy_note} / [D]elete: ").lower()
        disp_map: dict[str, DispositionMode] = {
            "": "keep",
            "k": "keep",
            "keep": "keep",
            "a": "archive",
            "archive": "archive",
            "d": "delete",
            "delete": "delete",
        }
        if d_ans not in disp_map:
            raise PortSessionError("ERR_INVALID_ARGUMENTS", f"Invalid disposition '{d_ans}'.", ExitCode.PREFLIGHT_BLOCKED)
        cur.on_source = disp_map[d_ans]
        cur.on_source_explicit = True
        if cur.source_vendor == "agy" and cur.on_source == "archive":
            cur.confirm_offline_agy_archive = True

    # Step 4: Worktree Mode picker
    if not worktree_explicit:
        is_ephem = inspect_git_state(cur.cwd_realpath).is_agy_ephemeral_worktree
        rec_wt: WorktreeMode = "new" if (cur.on_source == "keep" or is_ephem) else "in-place"
        w_ans = _prompt_tty(f"\n[Step 4/5] Worktree mode [new/in-place/auto] (default: {rec_wt}): ").lower()
        wt_map: dict[str, WorktreeMode] = {
            "": rec_wt,
            "new": "new",
            "new-worktree": "new",
            "in-place": "in-place",
            "auto": "auto",
        }
        if w_ans not in wt_map:
            raise PortSessionError("ERR_INVALID_ARGUMENTS", f"Invalid worktree mode '{w_ans}'.", ExitCode.PREFLIGHT_BLOCKED)
        cur.worktree_mode = wt_map[w_ans]
        if cur.worktree_mode == "in-place" and cur.on_source == "keep" and not cur.force_inplace_with_keep:
            _confirm_shared_worktree_tty()
            cur.force_inplace_with_keep = True

    # Step 5: Preflight Confirm box runs inside orch.port(cur)
    return cur


def _emit_port_json(res: PortResult) -> None:
    """Emit flattened ManifestV2 | PortResult(exclude={'manifest'}) JSON per SPEC-03 §4.3.2."""
    payload: dict[str, Any] = (
        (res.manifest.model_dump() if res.manifest is not None else {"schema_version": 2})
        | res.model_dump(exclude={"manifest"})
    )
    payload["exit_code"] = int(res.exit_code)
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def _emit_error_json(exc: PortSessionError) -> None:
    if exc.result is not None:
        _emit_port_json(exc.result)
        return
    payload: dict[str, Any] = {
        "schema_version": 2,
        "exit_code": int(exc.exit_code),
        "error_code": exc.code,
        "message": exc.message,
        "capsule_path": None,
        "archive_dir": None,
        "launch_argv": [],
    }
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint mapping all subcommands & errors onto standardized exit codes 0 | 1 | 2 | 3."""
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # M-R2-2: Safe empty-argv and bare-flag pre-dispatch to default 'port' subcommand
    if not raw_args or (raw_args[0] not in _SUBCOMMANDS and raw_args[0] not in _PASSTHROUGH_TOP_FLAGS):
        args_list = ["port", *raw_args]
    else:
        args_list = raw_args

    wants_json = "--json" in args_list
    parser = build_parser()

    try:
        ns = parser.parse_args(args_list)
        orch = Orchestrator()
        sub = ns.subcommand or "port"

        if sub == "list":
            raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
            sessions = orch.list_sessions(
                vendor=ns.vendor,
                cwd=raw_cwd,
                include_all=bool(ns.include_all),
                include_exec=bool(ns.include_exec),
                limit=int(ns.limit),
            )
            if ns.json_output:
                sys.stdout.write(json.dumps([s.model_dump() for s in sessions], indent=2) + "\n")
            else:
                for s in sessions:
                    sys.stdout.write(f"[{s.liveness}] {s.vendor}\t{s.session_id}\t{s.cwd_realpath}\t{s.title or s.preview}\n")
            return int(ExitCode.SUCCESS)

        if sub == "inspect":
            raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
            report = orch.inspect_target(ref=ns.ref, vendor=ns.vendor, cwd=raw_cwd)
            if ns.json_output:
                sys.stdout.write(json.dumps(report, indent=2) + "\n")
            elif report.get("kind") == "port":
                m_obj = report.get("manifest") or {}
                drift_obj = report.get("drift") or {}
                sys.stdout.write(
                    f"Port {report.get('port_id')} ({report.get('port_uuid')})\n"
                    f"  Direction : {m_obj.get('direction', 'unknown')} | Strategy: {m_obj.get('strategy_executed', 'unknown')}\n"
                    f"  Drift     : {len(drift_obj.get('modified_files') or [])} modified file(s), worktree_dirty={drift_obj.get('worktree_dirty')}\n"
                )
            else:
                ec = report.get("environment_counts") or {}
                liv = (report.get("liveness") or {}).get("status", "UNKNOWN")
                sys.stdout.write(
                    f"Session {report.get('vendor')}:{report.get('session_id')} [{liv}]\n"
                    f"  Workspace : {report.get('cwd_realpath')}\n"
                    f"  Turns     : {report.get('turns')} | Tasks: {report.get('tasks')}\n"
                    f"  Env Items : rules={ec.get('rules', 0)}, memories={ec.get('memories', 0)}, "
                    f"skills={ec.get('skills', 0)}, hooks={ec.get('hooks', 0)}, mcp_servers={ec.get('mcp_servers', 0)}\n"
                )
            return int(ExitCode.SUCCESS)

        if sub == "rollback":
            journal, warnings = orch.rollback(
                port_ref=ns.port_ref,
                force=bool(ns.force),
                restore_snapshot=bool(ns.restore_snapshot),
                restore_source=not bool(ns.no_restore_source),
                strict_db_restore=bool(ns.strict_db_restore),
            )
            if ns.json_output:
                rb_out = {
                    "schema_version": 2,
                    "port_id": journal.port_id,
                    "port_uuid": journal.port_uuid,
                    "lifecycle_state": journal.lifecycle_state,
                    "rolled_back": True,
                    "exit_code": int(ExitCode.SUCCESS),
                    "warnings": [w.model_dump() for w in warnings],
                }
                sys.stdout.write(json.dumps(rb_out, indent=2) + "\n")
            else:
                for w in warnings:
                    sys.stderr.write(f"[WARN:{w.code}] {w.message}\n")
                sys.stdout.write(f"Rolled back {journal.port_id} ({journal.port_uuid}).\n")
            return int(ExitCode.SUCCESS)

        if sub == "history":
            raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
            manifests = orch.history(cwd=raw_cwd, include_all=bool(ns.include_all), limit=int(ns.limit))
            if ns.json_output:
                sys.stdout.write(json.dumps([m.model_dump() for m in manifests], indent=2) + "\n")
            else:
                for m in manifests:
                    rb_lbl = "ROLLED_BACK" if m.rolled_back else "ACTIVE"
                    sys.stdout.write(f"{m.port_id}\t{m.direction}\t{m.strategy_executed}\t{rb_lbl}\t{m.created_at}\n")
            return int(ExitCode.SUCCESS)

        if sub == "doctor":
            raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
            doc = orch.doctor(cwd=raw_cwd)
            if doc.get("sandbox_blocked"):
                msg = "Host filesystem (~/.port_session or Antigravity conversations) is blocked by sandbox (EPERM); run on host."
                sys.stderr.write(f"[ERR_SANDBOX_HOST_REQUIRED] {msg}\n")
                if ns.json_output:
                    err_doc = {
                        **doc,
                        "ok": False,
                        "exit_code": int(ExitCode.PREFLIGHT_BLOCKED),
                        "error_code": "ERR_SANDBOX_HOST_REQUIRED",
                        "message": msg,
                    }
                    sys.stdout.write(json.dumps(err_doc, indent=2) + "\n")
                return int(ExitCode.PREFLIGHT_BLOCKED)
            if ns.json_output:
                sys.stdout.write(json.dumps(doc, indent=2) + "\n")
            else:
                sys.stdout.write(f"port-session doctor: {'OK' if doc['ok'] else 'WARN'} ({doc['cwd_realpath']})\n")
            return int(ExitCode.SUCCESS if doc["ok"] else ExitCode.PREFLIGHT_BLOCKED)

        # Default: `port`
        raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
        real_cwd = canonical_path(raw_cwd)
        session_ref = ns.session_opt if ns.session_opt is not None else ns.session_pos
        on_source_explicit = ns.on_source is not None
        on_source_val: DispositionMode = cast(DispositionMode, ns.on_source) if ns.on_source is not None else "keep"
        wt_explicit = ns.worktree_mode is not None
        raw_wt = ns.worktree_mode or "auto"
        wt_mode_val: WorktreeMode = "new" if raw_wt == "new-worktree" else cast(WorktreeMode, raw_wt)

        is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty() and not ns.json_output)

        opts = PortOptions(
            source_vendor=ns.source_vendor,
            target_vendor=ns.target_vendor,
            session_ref=session_ref,
            cwd_realpath=real_cwd,
            strategy=ns.strategy,
            on_source=on_source_val,
            on_source_explicit=on_source_explicit,
            worktree_mode=wt_mode_val,
            worktree_dir=ns.worktree_dir,
            target_branch=ns.target_branch,
            allow_active=bool(ns.allow_active),
            confirm_offline_agy_archive=bool(ns.confirm_offline_agy_archive),
            force_inplace_with_keep=bool(ns.force_inplace_with_keep),
            evacuate_vendor_worktree=bool(ns.evacuate_vendor_worktree),
            shallow_dir_clone=bool(ns.shallow_dir_clone),
            skip_env_files=bool(ns.skip_env_files),
            no_copy_ignored_local=bool(ns.no_copy_ignored_local),
            max_ignored_file_mb=int(ns.max_ignored_file_mb),
            auto_rollback_on_crash=bool(ns.auto_rollback_on_crash),
            no_env=bool(ns.no_env),
            commit_env=bool(ns.commit_env),
            include_global_memory=ns.include_global_memory,
            persist_global_memory=bool(ns.persist_global_memory),
            include_global_skills=bool(ns.include_global_skills),
            import_user_plugins=bool(ns.import_user_plugins),
            include_user_mcp=bool(ns.include_user_mcp),
            persist_user_mcp=bool(ns.persist_user_mcp),
            mcp_http_bridge=bool(ns.mcp_http_bridge),
            trust_target=ns.trust_target,
            enable_ported_hooks=ns.enable_ported_hooks,
            force_degraded_hooks=bool(ns.force_degraded_hooks),
            allow_dangerous_permissions=bool(ns.allow_dangerous_permissions),
            target_model=ns.target_model,
            target_effort=ns.target_effort,
            no_redact=bool(ns.no_redact),
            expose_archive=bool(ns.expose_archive),
            dry_run=bool(ns.dry_run),
            no_launch=bool(ns.no_launch),
            force_launch=bool(ns.force_launch),
            yes=bool(ns.yes),
            json_output=bool(ns.json_output),
            interactive_tty=is_tty,
        )

        if is_tty and not opts.dry_run and not opts.yes and (
            opts.target_vendor is None or opts.session_ref is None or not opts.on_source_explicit
        ):
            opts = _run_interactive_wizard(orch, opts, worktree_explicit=wt_explicit)

        if (
            is_tty
            and not opts.dry_run
            and not opts.yes
            and opts.worktree_mode == "in-place"
            and opts.on_source == "keep"
            and not opts.force_inplace_with_keep
        ):
            _confirm_shared_worktree_tty()
            opts = opts.model_copy(update={"force_inplace_with_keep": True})

        res = orch.port(opts)
        if opts.json_output:
            _emit_port_json(res)
        elif res.manifest is not None:
            sys.stdout.write(
                f"Ported {res.manifest.direction} ({res.manifest.port_id}) -> {res.manifest.target.get('target_cwd')}\n"
            )
            if opts.no_launch and res.launch_argv:
                sys.stdout.write(f"Resume command: {shlex.join(res.launch_argv)}\n")
        return int(res.exit_code)

    except SystemExit as sys_exc:
        return int(sys_exc.code) if isinstance(sys_exc.code, int) else 0
    except PortSessionError as exc:
        sys.stderr.write(f"[{exc.code}] {exc.message}\n")
        if wants_json:
            _emit_error_json(exc)
        return int(exc.exit_code)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[ERR_INTERNAL_ERROR] {exc}\n")
        if wants_json:
            sys.stdout.write(
                json.dumps(
                    {
                        "schema_version": 2,
                        "exit_code": int(ExitCode.INTERNAL_ERROR),
                        "error_code": "ERR_INTERNAL_ERROR",
                        "message": str(exc),
                        "capsule_path": None,
                        "archive_dir": None,
                        "launch_argv": [],
                    },
                    indent=2,
                )
                + "\n"
            )
        return int(ExitCode.INTERNAL_ERROR)
