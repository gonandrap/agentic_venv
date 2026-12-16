"""Unified `agentic-venv` CLI, direct repo/user export, onboarding, promotion, and legacy port bridge."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
from typing import Any, Literal, NoReturn, cast

from agentic_venv import __version__, updater
from agentic_venv.adapters.claude import _parse_hooks_from_doc, _parse_mcp_servers_from_doc
from agentic_venv.archive import collect_embedded_files, read_avenv_archive, write_avenv_archive
from agentic_venv.diff import diff_snapshots, format_diff_report
from agentic_venv.git_ops import inspect_git_state, pack_git_content
from agentic_venv.models import (
    AgenticVenvError,
    AvenvManifest,
    DispositionMode,
    EnvironmentBundle,
    ExitCode,
    PermissionProfile,
    PortOptions,
    PortResult,
    PortSessionError,
    ScopeMode,
    SessionIR,
    SnapshotMode,
    VendorId,
    WorktreeMode,
)
from agentic_venv.onboard import (
    apply_avenv_into_venv,
    import_avenv,
    rollback_venv_apply,
    switch_venv,
)
from agentic_venv.orchestrator import Orchestrator
from agentic_venv.promote import promote_source, unpromote
from agentic_venv.selectors import (
    HARNESS_PARTS,
    filter_environment_bundle,
    parse_part_tokens,
)
from agentic_venv.shell_activate import (
    _is_bare_persisted_venv_name,
    activate_venv,
    run_ephemeral,
    shim_cli_entry,
)
from agentic_venv.utils.paths import canonical_path, ensure_dir_0700, resolve_git_roots
from agentic_venv.venv_store import (
    _SAFE_VENV_NAME_RE,
    VenvStore,
    _get_adapter,
    _isolated_vendor_env,
    _temp_environ,
    detect_host_globals,
)

_SUBCOMMANDS = frozenset(
    {
        "create",
        "activate",
        "deactivate",
        "run",
        "_shim-exec",
        "list",
        "inspect",
        "destroy",
        "doctor",
        "export",
        "import",
        "apply",
        "switch",
        "diff",
        "promote",
        "unpromote",
        "rollback",
        "adopt",
        "update",
        "port",
        "history",
    }
)
_PASSTHROUGH_TOP_FLAGS = frozenset({"-h", "--help", "--version"})
_VALID_VENDORS: tuple[VendorId, VendorId, VendorId] = ("claude", "codex", "agy")
_EXPORT_POS_MODES: dict[str, SnapshotMode] = {
    "session": "both",
    "both": "both",
    "harness": "harness",
    "content": "content",
}


class _PortArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass converting parse errors into Exit 2 `ERR_INVALID_ARGUMENTS`."""

    def error(self, message: str) -> NoReturn:
        raise PortSessionError("ERR_INVALID_ARGUMENTS", message, ExitCode.PREFLIGHT_BLOCKED)


def build_parser() -> argparse.ArgumentParser:
    """Build unified `agentic-venv` CLI parser (§5.2) with backward-compatible `port` & `history`."""
    parser = _PortArgumentParser(
        prog="agentic-venv",
        description="Conda-style isolated agentic virtual environments and lossless cross-vendor snapshots.",
    )
    parser.add_argument("--version", action="version", version=f"agentic-venv {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand", parser_class=_PortArgumentParser)

    # 1. `create`
    p_create = subparsers.add_parser("create", help="Create a persisted isolated vendor-bound virtual environment.")
    p_create.add_argument("name", help="Virtual environment name.")
    p_create.add_argument("--vendor", "--to", dest="vendor", choices=["claude", "codex", "agy"], default=None)
    p_create.add_argument("--from", dest="from_source", default=None, help="Seed from .avenv archive, existing venv, or directory.")
    p_create.add_argument("--workdir", "--cwd", dest="workdir", default=None)
    p_create.add_argument("--clone-into", dest="clone_into", default=None)
    p_create.add_argument("--new-worktree", dest="new_worktree", nargs="?", const=True, default=False)
    p_create.add_argument("--from-vendor", dest="from_vendor", choices=["claude", "codex", "agy"], default=None)
    p_create.add_argument("--from-dir", dest="from_dir", default=None)
    p_create.add_argument("--scope", choices=["empty", "project", "user", "both"], default=None)
    p_create.add_argument("--include-user", dest="include_user", default=None)
    p_create.add_argument("--parts", "--include", dest="parts", default=None)
    p_create.add_argument("--from-file", dest="from_file", default=None)
    p_create.add_argument("--on-unmapped", dest="on_unmapped", choices=["ask", "skip", "fail"], default=None)
    p_create.add_argument("--install-missing", dest="install_missing", choices=["ask", "auto", "skip"], default=None)
    p_create.add_argument("-p", "--prefix", dest="prefix", default=None)
    p_create.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_create.add_argument("--json", dest="json_output", action="store_true")

    # 2. `activate`
    p_act = subparsers.add_parser("activate", help="Enter a Conda-style isolated subshell bound to a persisted venv.")
    p_act.add_argument("name", help="Persisted virtual environment name (or path).")
    p_act.add_argument("--shell", default=None, help="Shell executable to spawn (defaults to $SHELL or /bin/sh).")
    p_act.add_argument("-c", "--command", dest="command", default=None, help="Execute command inside activated subshell and exit.")
    p_act.add_argument("--strict-isolation", dest="strict_isolation", action="store_true")
    p_act.add_argument("--no-cd", dest="no_cd", action="store_true")
    p_act.add_argument("--allow-nested", dest="allow_nested", action="store_true")
    p_act.add_argument("--json", dest="json_output", action="store_true")

    # 2b. `deactivate`
    p_deact = subparsers.add_parser("deactivate", help="Exit the currently active Conda-style agentic-venv subshell.")
    p_deact.add_argument("--json", dest="json_output", action="store_true")

    # 3. `run` (uvx-style ephemeral execution)
    p_run = subparsers.add_parser("run", help="Run a one-shot ephemeral virtual environment in /tmp (zero persistence, zero disk change).")
    p_run.add_argument("source", nargs="?", default=None, help="Optional .avenv archive or directory path.")
    p_run.add_argument("--from", dest="from_source", default=None, help="Seed ephemeral run from .avenv, persisted venv, or directory.")
    p_run.add_argument("--from-dir", dest="from_dir", default=None, help="Seed ephemeral run from project directory.")
    p_run.add_argument("--vendor", "--to", dest="vendor", choices=["claude", "codex", "agy"], default=None)
    p_run.add_argument("-p", "--workdir", "--cwd", dest="workdir", default=None)
    p_run.add_argument("--scope", choices=["empty", "project", "user", "both"], default=None)
    p_run.add_argument("--include-user", dest="include_user", default=None)
    p_run.add_argument("--parts", "--include", dest="parts", default=None)
    p_run.add_argument("--headless", default=None, help="Execute single headless prompt inside the ephemeral venv.")
    p_run.add_argument("--strict-isolation", dest="strict_isolation", action="store_true")
    p_run.add_argument("--on-unmapped", dest="on_unmapped", choices=["ask", "skip", "fail"], default=None)
    p_run.add_argument("--install-missing", dest="install_missing", choices=["ask", "auto", "skip"], default=None)
    p_run.add_argument("--clone-into", dest="clone_into", default=None)
    p_run.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_run.add_argument("--json", dest="json_output", action="store_true")

    # 3. `list`
    p_list = subparsers.add_parser("list", help="List managed virtual environments (or native sessions with --from/--all).")
    p_list.add_argument("--from", dest="vendor", choices=["claude", "codex", "agy", "all"], default=None)
    p_list.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_list.add_argument("--all", "--all-workspaces", dest="include_all", action="store_true")
    p_list.add_argument("--include-exec", dest="include_exec", action="store_true")
    p_list.add_argument("--limit", type=int, default=None)
    p_list.add_argument("--json", dest="json_output", action="store_true")

    # 4. `inspect`
    p_insp = subparsers.add_parser("inspect", help="Inspect a managed venv, `.avenv` archive, session, or port.")
    p_insp.add_argument("ref", nargs="?", default=None, help="<venv-name>, <file.avenv>, <session-id>, or <port-id>.")
    p_insp.add_argument("-p", "--prefix", dest="prefix", default=None)
    p_insp.add_argument("--from", dest="vendor", choices=["claude", "codex", "agy"], default=None)
    p_insp.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_insp.add_argument("--json", dest="json_output", action="store_true")

    # 5. `destroy`
    p_dest = subparsers.add_parser("destroy", help="Destroy a managed virtual environment and clean overlays.")
    p_dest.add_argument("name", nargs="?", default=None)
    p_dest.add_argument("-p", "--prefix", dest="prefix", default=None)
    p_dest.add_argument("--keep-worktree", dest="keep_worktree", action="store_true")
    p_dest.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_dest.add_argument("--json", dest="json_output", action="store_true")

    # 6. `doctor`
    p_doc = subparsers.add_parser("doctor", help="Check vendor CLIs, SQLite access, permissions, and host globals.")
    p_doc.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_doc.add_argument("--strict-isolation", dest="strict_isolation", action="store_true")
    p_doc.add_argument("--json", dest="json_output", action="store_true")

    # 7. `export`
    p_exp = subparsers.add_parser("export", help="Export a venv or repo/user config into a deterministic `.avenv` archive.")
    p_exp.add_argument("pos1", nargs="?", default=None, help="Optional mode (`session|harness|content`) or `<venv|dir>`.")
    p_exp.add_argument("pos2", nargs="?", default=None, help="Optional `<venv|dir>` when positional mode is given.")
    p_exp.add_argument("-p", "--prefix", dest="prefix", default=None)
    p_exp.add_argument("-o", "--output", dest="out_path", required=True, help="Output `.avenv` path.")
    p_exp.add_argument("--mode", choices=["both", "harness", "content"], default=None)
    p_exp.add_argument("--from-dir", dest="from_dir", default=None)
    p_exp.add_argument("--from-vendor", dest="from_vendor", choices=["claude", "codex", "agy"], default=None)
    p_exp.add_argument("--session", default=None)
    p_exp.add_argument("--scope", choices=["project", "user", "both"], default=None)
    p_exp.add_argument("--include-user", dest="include_user", default=None)
    p_exp.add_argument("--include", default=None)
    p_exp.add_argument("--no-redact", dest="no_redact", action="store_true")
    p_exp.add_argument("--json", dest="json_output", action="store_true")

    # 8. `import`
    p_imp = subparsers.add_parser("import", help="Import a `.avenv` snapshot into a new isolated venv.")
    p_imp.add_argument("avenv_path", help="Path to `.avenv` file.")
    p_imp.add_argument("--name", required=True, help="New virtual environment name.")
    p_imp.add_argument("--to", "--vendor", dest="to_vendor", choices=["claude", "codex", "agy"], required=True)
    p_imp.add_argument("--workdir", "--cwd", dest="workdir", default=None)
    p_imp.add_argument("--clone-into", dest="clone_into", default=None)
    p_imp.add_argument("--new-worktree", dest="new_worktree", nargs="?", const=True, default=False)
    p_imp.add_argument("--mode", choices=["auto", "both", "harness", "content"], default="auto")
    p_imp.add_argument("--include", default=None)
    p_imp.add_argument("--on-unmapped", dest="on_unmapped", choices=["ask", "skip", "fail"], default=None)
    p_imp.add_argument("--install-missing", dest="install_missing", choices=["ask", "auto", "skip"], default=None)
    p_imp.add_argument("-p", "--prefix", dest="prefix", default=None)
    p_imp.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_imp.add_argument("--json", dest="json_output", action="store_true")

    # 9. `apply`
    p_app = subparsers.add_parser("apply", help="Layer a `.avenv` delta into an existing venv with rollback journal.")
    p_app.add_argument("avenv_path", help="Path to `.avenv` delta snapshot.")
    p_app.add_argument("--into", dest="into_venv", required=True, help="Existing target venv name or path.")
    p_app.add_argument("--include", default=None)
    p_app.add_argument("--force", action="store_true")
    p_app.add_argument("--json", dest="json_output", action="store_true")

    # 10. `switch`
    p_sw = subparsers.add_parser("switch", help="Sync and switch an active venv to another vendor.")
    p_sw.add_argument("source_venv", help="Source venv name or path.")
    p_sw.add_argument("--to", "--vendor", dest="to_vendor", choices=["claude", "codex", "agy"], required=True)
    p_sw.add_argument("--name", required=True, help="Target venv name.")
    p_sw.add_argument("--new-worktree", dest="new_worktree", nargs="?", const=True, default=None)
    p_sw.add_argument("--in-place", dest="in_place", action="store_true")
    p_sw.add_argument("--no-copy-env-secrets", dest="no_copy_env_secrets", action="store_true")
    p_sw.add_argument("--on-unmapped", dest="on_unmapped", choices=["ask", "skip", "fail"], default=None)
    p_sw.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_sw.add_argument("--json", dest="json_output", action="store_true")

    # 11. `diff`
    p_diff = subparsers.add_parser("diff", help="Compute semantic diff between two `.avenv` snapshots or venvs.")
    p_diff.add_argument("ref_a", help="First `.avenv` file or venv name.")
    p_diff.add_argument("ref_b", help="Second `.avenv` file or venv name.")
    p_diff.add_argument("--json", dest="json_output", action="store_true")

    # 12. `promote` & `unpromote`
    p_pro = subparsers.add_parser("promote", help="Graduate venv or `.avenv` customizations into repo or user config.")
    p_pro.add_argument("source_ref", help="Source venv name or `.avenv` file.")
    p_pro.add_argument("--to", dest="to_vendor", choices=["claude", "codex", "agy"], default=None)
    p_pro.add_argument("--scope", choices=["user", "project"], default=None)
    p_pro.add_argument("--target-dir", dest="target_dir", default=None)
    p_pro.add_argument("--parts", default=None)
    p_pro.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_pro.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_pro.add_argument("--json", dest="json_output", action="store_true")

    p_unpro = subparsers.add_parser("unpromote", help="Revert a prior promotion via its undo journal.")
    p_unpro.add_argument("promotion_id", help="Promotion ID (e.g. `av-4f2a`).")
    p_unpro.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_unpro.add_argument("--json", dest="json_output", action="store_true")

    # 13. `rollback`
    p_rb = subparsers.add_parser("rollback", help="Roll back a venv `apply` snapshot or legacy port.")
    p_rb.add_argument("port_ref", help="<venv-name>, <port-id>, or <port-uuid>.")
    p_rb.add_argument("--force", action="store_true")
    p_rb.add_argument("--restore-snapshot", dest="restore_snapshot", action="store_true")
    p_rb.add_argument("--no-restore-source", dest="no_restore_source", action="store_true")
    p_rb.add_argument("--strict-db-restore", dest="strict_db_restore", action="store_true")
    p_rb.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_rb.add_argument("--json", dest="json_output", action="store_true")

    # 14. `adopt`
    p_adopt = subparsers.add_parser("adopt", help="Best-effort adoption of an unwrapped native session into a venv.")
    p_adopt.add_argument("session_ref", help="<session-id> or `latest`.")
    p_adopt.add_argument("--from", dest="source_vendor", choices=["claude", "codex", "agy"], required=True)
    p_adopt.add_argument("--name", required=True, help="Target venv name.")
    p_adopt.add_argument("--to", dest="target_vendor", choices=["claude", "codex", "agy"], default=None)
    p_adopt.add_argument("--workdir", "--cwd", dest="workdir", default=None)
    p_adopt.add_argument("--new-worktree", dest="new_worktree", nargs="?", const=True, default=False)
    p_adopt.add_argument("-p", "--prefix", dest="prefix", default=None)
    p_adopt.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_adopt.add_argument("--json", dest="json_output", action="store_true")

    # 15. Backward-compatible `port` & `history`
    p_port = subparsers.add_parser("port", help="Port an existing native session across harnesses.")
    p_port.add_argument("session_pos", nargs="?", default=None, help="Optional <session-id> to port.")
    p_port.add_argument("--from", dest="source_vendor", choices=["claude", "codex", "agy", "auto"], default="auto")
    p_port.add_argument("--to", dest="target_vendor", choices=["claude", "codex", "agy"], default=None)
    p_port.add_argument("--session", dest="session_opt", default=None)
    p_port.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_port.add_argument("--strategy", choices=["hybrid", "capsule"], default="hybrid")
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
    p_port.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_port.add_argument("--no-launch", dest="no_launch", action="store_true")
    p_port.add_argument("--launch", dest="force_launch", action="store_true")
    p_port.add_argument("-y", "--yes", dest="yes", action="store_true")
    p_port.add_argument("--json", dest="json_output", action="store_true")

    p_hist = subparsers.add_parser("history", help="Show audit history of legacy ports.")
    p_hist.add_argument("--cwd", "--workdir", dest="cwd", default=None)
    p_hist.add_argument("--all", "--all-workspaces", dest="include_all", action="store_true")
    p_hist.add_argument("--limit", type=int, default=25)
    p_hist.add_argument("--json", dest="json_output", action="store_true")

    # 16. `update`
    p_update = subparsers.add_parser("update", help="Check for newer agentic-venv releases or upgrade in place.")
    p_update.add_argument("--check", action="store_true", help="Check whether a newer release is available without installing.")
    p_update.add_argument("--tag", dest="tag", default=None, help="Install a specific release version or tag (e.g. 0.3.0 or agentic-venv-0.3.0).")
    p_update.add_argument("--bin-dir", dest="bin_dir", default=None, help="Target executable directory for install.sh.")
    p_update.add_argument("-y", "--yes", dest="yes", action="store_true", help="Skip interactive confirmation prompt.")
    p_update.add_argument("--force", action="store_true", help="Force update even on editable installs or when already on target version.")
    p_update.add_argument("--json", dest="json_output", action="store_true")

    return parser


def _prompt_tty(prompt_text: str) -> str:
    try:
        return input(prompt_text).strip()
    except EOFError as exc:
        raise PortSessionError("ERR_USER_DECLINED", "Interactive wizard aborted on EOF.", ExitCode.PREFLIGHT_BLOCKED) from exc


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


def _run_interactive_wizard(orch: Orchestrator, opts: PortOptions, worktree_explicit: bool) -> PortOptions:
    """Execute 5-step interactive TTY wizard when --to or --session is omitted on `port`."""
    cur = opts.model_copy(deep=True)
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
                    "ERR_SESSION_NOT_FOUND", f"No sessions found in '{cur.cwd_realpath}'.", ExitCode.PREFLIGHT_BLOCKED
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
                    raise PortSessionError("ERR_SESSION_NOT_FOUND", f"Invalid session selection '{choice}'.", ExitCode.PREFLIGHT_BLOCKED)
                chosen = matches[0]
            cur.source_vendor = chosen.vendor
            cur.session_ref = chosen.session_id
            break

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

    if not worktree_explicit:
        is_ephem = inspect_git_state(cur.cwd_realpath).is_agy_ephemeral_worktree
        rec_wt: WorktreeMode = "new" if (cur.on_source == "keep" or is_ephem) else "in-place"
        w_ans = _prompt_tty(f"\n[Step 4/5] Worktree mode [new/in-place/auto] (default: {rec_wt}): ").lower()
        wt_map: dict[str, WorktreeMode] = {"": rec_wt, "new": "new", "new-worktree": "new", "in-place": "in-place", "auto": "auto"}
        if w_ans not in wt_map:
            raise PortSessionError("ERR_INVALID_ARGUMENTS", f"Invalid worktree mode '{w_ans}'.", ExitCode.PREFLIGHT_BLOCKED)
        cur.worktree_mode = wt_map[w_ans]
        if cur.worktree_mode == "in-place" and cur.on_source == "keep" and not cur.force_inplace_with_keep:
            _confirm_shared_worktree_tty()
            cur.force_inplace_with_keep = True

    return cur


def _emit_port_json(res: PortResult) -> None:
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


def _infer_direct_vendor(ext_dir: str, explicit_vendor: str | None) -> VendorId:
    if explicit_vendor in ("claude", "codex", "agy"):
        return cast(VendorId, explicit_vendor)
    p = Path(ext_dir)
    if (p / ".claude").exists() or (p / "CLAUDE.md").is_file() or (p / ".mcp.json").is_file():
        return "claude"
    if (p / ".codex").exists() or (p / "AGENTS.md").is_file():
        return "codex"
    if (p / ".agents").exists() or (p / "GEMINI.md").is_file():
        return "agy"
    raise AgenticVenvError(
        "ERR_INVALID_ARGUMENTS",
        "Unable to infer vendor for direct export; pass --from-vendor <claude|codex|agy>.",
        ExitCode.PREFLIGHT_BLOCKED,
    )


def _export_direct(
    orch: Orchestrator,
    out_path: Path,
    mode: SnapshotMode,
    from_dir: str | None,
    from_vendor: str | None,
    session_ref: str | None,
    scope: str | None,
    include_user: str | None,
    include_raw: str | None,
    redact: bool,
) -> AvenvManifest:
    ext_dir = canonical_path(from_dir) if from_dir else canonical_path(os.getcwd())
    eff_parts = parse_part_tokens(include_raw, default_mode=mode)
    eff_scope: ScopeMode = (
        cast(ScopeMode, scope)
        if scope is not None
        else ("both" if include_user is not None else "project")
    )
    usr_parts = (
        parse_part_tokens(include_user, default_mode="harness")
        if include_user is not None
        else (set(eff_parts) if eff_scope in ("user", "both") else set())
    )
    want_user = eff_scope in ("user", "both")

    src_v: VendorId
    if from_vendor in ("claude", "codex", "agy"):
        src_v = cast(VendorId, from_vendor)
    elif mode in ("both", "content"):
        cand_sess = orch.list_sessions("all", ext_dir, include_all=False, include_exec=True, limit=5)
        src_v = cand_sess[0].vendor if cand_sess else _infer_direct_vendor(ext_dir, None)
    else:
        src_v = _infer_direct_vendor(ext_dir, None)

    adapter = _get_adapter(src_v)
    content_ir: SessionIR | None = None
    if mode in ("both", "content"):
        resolved_sid: str | None = None
        if session_ref and session_ref != "latest":
            resolved_sid = session_ref
        else:
            found_s = adapter.discover_sessions(ext_dir, include_all=False, include_exec=True)
            if found_s:
                resolved_sid = found_s[0].session_id
        if resolved_sid is not None:
            content_ir, _ = adapter.read_session(resolved_sid, allow_active=True)
        elif "transcript" in eff_parts:
            raise AgenticVenvError(
                "ERR_SESSION_NOT_FOUND",
                f"No '{src_v}' session found in '{ext_dir}'; use `export harness` for sessionless repos.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        else:
            content_ir = SessionIR(
                source_vendor=src_v,
                source_cli_version=adapter.detect_cli_version() or "0.0.0",
                session_id="00000000-0000-4000-8000-000000000000",
                source_cwd_realpath=ext_dir,
            )

    base_ir = content_ir or SessionIR(
        source_vendor=src_v,
        source_cli_version=adapter.detect_cli_version() or "0.0.0",
        session_id="00000000-0000-4000-8000-000000000000",
        source_cwd_realpath=ext_dir,
    )
    ext_roots = resolve_git_roots(ext_dir)
    read_opts = PortOptions(
        cwd_realpath=ext_dir,
        include_global_memory="ephemeral" if want_user else "off",
        include_global_skills=want_user,
        import_user_plugins=want_user,
        include_user_mcp=want_user,
    )

    if src_v == "codex" and not want_user:
        with tempfile.TemporaryDirectory(prefix="avenv-exp-cx-") as empty_cx:
            with _temp_environ({"CODEX_HOME": empty_cx}):
                raw_bundle, _ = adapter.read_environment(base_ir, ext_roots, read_opts)
    else:
        raw_bundle, _ = adapter.read_environment(base_ir, ext_roots, read_opts)
        if not want_user:
            if src_v == "agy":
                raw_bundle.permissions = PermissionProfile()
            elif src_v == "claude":
                ws_s1 = Path(ext_roots.worktree_root) / ".claude" / "settings.json"
                ws_s2 = Path(ext_roots.worktree_root) / ".claude" / "settings.local.json"
                if not ws_s1.is_file() and not ws_s2.is_file():
                    raw_bundle.permissions = PermissionProfile()

    if src_v == "claude" and want_user and "mcp" in usr_parts:
        cl_cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or (Path.home() / ".claude"))
        alt_cl_json = cl_cfg / ".claude.json"
        if alt_cl_json.is_file() and canonical_path(alt_cl_json) != canonical_path(Path.home() / ".claude.json"):
            try:
                adoc = json.loads(alt_cl_json.read_text(encoding="utf-8"))
                if isinstance(adoc, dict):
                    known_m = {m.name for m in raw_bundle.mcp_servers}
                    for extra_m in _parse_mcp_servers_from_doc(adoc.get("mcpServers"), "global_user"):
                        if extra_m.name not in known_m:
                            raw_bundle.mcp_servers.append(extra_m)
                            known_m.add(extra_m.name)
            except (OSError, json.JSONDecodeError):
                pass

    harness_ir = filter_environment_bundle(raw_bundle, eff_parts, scope=eff_scope, user_parts=usr_parts)

    if src_v == "claude" and want_user and "hooks" in usr_parts:
        cl_cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or (Path.home() / ".claude"))
        g_set = cl_cfg / "settings.json"
        if g_set.is_file():
            try:
                gs_doc = json.loads(g_set.read_text(encoding="utf-8"))
                if isinstance(gs_doc, dict):
                    seen_h = {h.sha256 for h in harness_ir.hooks}
                    for gh in _parse_hooks_from_doc(gs_doc.get("hooks")):
                        if gh.sha256 not in seen_h:
                            harness_ir.hooks.append(gh)
                            seen_h.add(gh.sha256)
            except (OSError, json.JSONDecodeError):
                pass

    embedded_map = collect_embedded_files(harness_ir)
    with tempfile.TemporaryDirectory(prefix="avenv-exp-git-") as tmp_g_s:
        git_pack_dir: Path | None = None
        if mode in ("content", "both") and "worktree" in eff_parts and ext_roots.is_git:
            git_pack_dir = Path(tmp_g_s) / "git"
            pack_git_content(ext_dir, git_pack_dir, redact_secrets=redact)

        return write_avenv_archive(
            out_path=out_path,
            mode=mode,
            parts=eff_parts,
            source_vendor=src_v,
            harness_ir=harness_ir if (mode in ("harness", "both") or "session_memory" in eff_parts) else None,
            embedded_files=embedded_map,
            content_ir=content_ir if mode in ("content", "both") else None,
            git_pack_dir=git_pack_dir,
            redact=redact,
        )


def _resolve_diff_side(store: VenvStore, ref: str, stack: ExitStack) -> Path:
    cand = Path(ref).expanduser()
    if cand.is_file():
        return cand
    try:
        venv_dir, _ = store.load_venv(ref)
    except AgenticVenvError:
        return cand
    tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="avenv-diff-venv-")))
    out_p = tmp_dir / "side.avenv"
    store.export_venv(venv_dir, out_p, mode="both", redact=True)
    return out_p


def _raw_av_home() -> Path:
    env_h = os.environ.get("AGENTIC_VENV_HOME", "").strip()
    return Path(env_h).expanduser() if env_h else (Path.home() / ".agentic-venv")


def _has_managed_venv(ref: str | Path) -> bool:
    cand = Path(ref).expanduser()
    if (cand / "venv.json").is_file():
        return True
    if isinstance(ref, str) and ref.strip() and "/" not in ref and os.sep not in ref:
        return (_raw_av_home() / "envs" / ref.strip() / "venv.json").is_file()
    return False


def _handle_inspect(ns: argparse.Namespace, orch: Orchestrator) -> int:
    target_ref = ns.prefix if ns.prefix is not None else ns.ref
    if not target_ref:
        raise AgenticVenvError("ERR_INVALID_ARGUMENTS", "Provide <name|file.avenv|session-id|port-id>.", ExitCode.PREFLIGHT_BLOCKED)

    if ns.vendor is None:
        cand_file = Path(target_ref).expanduser()
        if cand_file.is_file():
            with tempfile.TemporaryDirectory(prefix="avenv-insp-") as tmp_s:
                loaded = read_avenv_archive(cand_file, Path(tmp_s) / "ext")
                report_f = {
                    "kind": "avenv",
                    "path": canonical_path(cand_file),
                    "manifest": loaded.manifest.model_dump(),
                    "has_harness": loaded.harness_ir is not None,
                    "has_content": loaded.content_ir is not None,
                    "has_git": loaded.git_meta is not None,
                    "git": loaded.git_meta.model_dump() if loaded.git_meta is not None else None,
                }
            if ns.json_output:
                sys.stdout.write(json.dumps(report_f, indent=2) + "\n")
            else:
                m = loaded.manifest
                sys.stdout.write(
                    f"Archive {cand_file} (mode={m.mode}, source={m.source_vendor}, sha256={m.bundle_sha256[:12]})\n"
                    f"  Counts: {m.counts}\n"
                )
            return int(ExitCode.SUCCESS)

        venv_dir: Path | None = None
        meta = None
        if _has_managed_venv(target_ref):
            venv_dir, meta = VenvStore().load_venv(target_ref)

        if venv_dir is not None and meta is not None:
            h_ir = EnvironmentBundle.model_validate_json((venv_dir / "ir" / "harness_ir.json").read_text(encoding="utf-8"))
            c_ir = SessionIR.model_validate_json((venv_dir / "ir" / "content_ir.json").read_text(encoding="utf-8"))
            with _isolated_vendor_env(venv_dir):
                live_globals = detect_host_globals(meta.vendor)
            report_v = {
                "kind": "venv",
                "venv_dir": str(venv_dir),
                **meta.model_dump(),
                "host_globals": live_globals,
                "counts": {
                    "rules": len(h_ir.rules),
                    "skills": len(h_ir.skills),
                    "agents": len(h_ir.subagents),
                    "plugins": len(h_ir.plugins),
                    "hooks": len(h_ir.hooks),
                    "mcp_servers": len(h_ir.mcp_servers),
                    "memories": len(h_ir.memories),
                    "turns": len(c_ir.turns),
                    "tasks": len(c_ir.tasks),
                },
            }
            if ns.json_output:
                sys.stdout.write(json.dumps(report_v, indent=2) + "\n")
            else:
                sys.stdout.write(
                    f"Venv {meta.name} ({meta.vendor}) -> {meta.workdir_realpath}\n"
                    f"  Turns: {meta.synced_turn_count} | Session: {meta.pinned_session_id or '-'}\n"
                    f"  Counts: {report_v['counts']}\n"
                )
            return int(ExitCode.SUCCESS)

    raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
    report = orch.inspect_target(ref=str(target_ref), vendor=ns.vendor, cwd=raw_cwd)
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


def _handle_doctor(ns: argparse.Namespace, orch: Orchestrator) -> int:
    raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
    doc = orch.doctor(cwd=raw_cwd)
    av_home_raw = _raw_av_home()
    av_mode = 0o700
    av_home_str = str(av_home_raw)
    av_exists = av_home_raw.exists()
    if av_exists:
        try:
            ensure_dir_0700(av_home_raw)
            av_mode = stat.S_IMODE(av_home_raw.stat().st_mode)
            av_home_str = canonical_path(av_home_raw)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES) or isinstance(exc, PermissionError):
                doc["sandbox_blocked"] = True
                av_mode = 0
            else:
                raise

    host_globals = {
        "claude": detect_host_globals("claude"),
        "codex": detect_host_globals("codex"),
        "agy": detect_host_globals("agy"),
    }
    doc["agentic_venv_home"] = {
        "path": av_home_str,
        "exists": av_exists,
        "mode": oct(av_mode),
        "mode_0700": av_mode == 0o700,
    }
    doc["host_globals"] = host_globals

    if doc.get("sandbox_blocked"):
        msg = "Host filesystem (~/.port_session, ~/.agentic-venv, or Antigravity conversations) is blocked by sandbox (EPERM); run on host."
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

    leaks = [p for paths in host_globals.values() for p in paths]
    if ns.strict_isolation and leaks:
        raise AgenticVenvError(
            "ERR_STRICT_ISOLATION_VIOLATION",
            f"Unmasked host-global items detected: {', '.join(leaks)}",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    doc["ok"] = bool(doc["ok"] and av_mode == 0o700)
    if ns.json_output:
        sys.stdout.write(json.dumps(doc, indent=2) + "\n")
    else:
        sys.stdout.write(f"agentic-venv doctor: {'OK' if doc['ok'] else 'WARN'} ({doc['cwd_realpath']})\n")
        if leaks:
            sys.stdout.write(f"  Host globals visible: {len(leaks)} item(s)\n")
    return int(ExitCode.SUCCESS if doc["ok"] else ExitCode.PREFLIGHT_BLOCKED)


def _handle_adopt(ns: argparse.Namespace, store: VenvStore) -> int:
    sys.stderr.write(
        "[WARN_UNWRAPPED_NATIVE_ADOPT] Adopting a pre-existing unwrapped native session is best-effort "
        "and may degrade vendor-specific state compared to Turn-0 agentic-venv environments.\n"
    )
    src_v: VendorId = ns.source_vendor
    to_v: VendorId = ns.target_vendor or src_v
    raw_wd = ns.workdir if ns.workdir is not None else os.getcwd()
    real_wd = canonical_path(raw_wd)
    adapter = _get_adapter(src_v)

    if ns.session_ref == "latest":
        found = adapter.discover_sessions(real_wd, include_all=False, include_exec=True)
        if not found:
            found = adapter.discover_sessions(real_wd, include_all=True, include_exec=True)
        if not found:
            raise AgenticVenvError("ERR_SESSION_NOT_FOUND", f"No '{src_v}' session found in '{real_wd}'.", ExitCode.PREFLIGHT_BLOCKED)
        sid = found[0].session_id
    else:
        sid = ns.session_ref

    session_ir, _ = adapter.read_session(sid, allow_active=True)
    eff_wd = canonical_path(ns.workdir) if ns.workdir is not None else (session_ir.source_cwd_realpath or real_wd)
    src_roots = resolve_git_roots(eff_wd)
    bundle, _ = adapter.read_environment(session_ir, src_roots, PortOptions(cwd_realpath=eff_wd))
    embedded = collect_embedded_files(bundle)

    venv_dir, meta = store.create_venv(
        name=ns.name,
        vendor=to_v,
        workdir=eff_wd,
        prefix=Path(ns.prefix) if ns.prefix else None,
        new_worktree=ns.new_worktree,
        seed_harness=bundle,
        seed_embedded_files=embedded,
        seed_content=session_ir,
    )
    if ns.json_output:
        payload = {
            "exit_code": int(ExitCode.SUCCESS),
            "warning_code": "WARN_UNWRAPPED_NATIVE_ADOPT",
            "adopted_session_id": session_ir.session_id,
            "venv_dir": str(venv_dir),
            **meta.model_dump(),
        }
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(f"Adopted {src_v}:{session_ir.session_id} -> venv '{meta.name}' ({meta.vendor}).\n")
    return int(ExitCode.SUCCESS)


def _handle_update(ns: argparse.Namespace) -> int:
    cur_sv = updater.parse_semver(__version__)
    if ns.check:
        if ns.tag is not None:
            raise AgenticVenvError(
                "ERR_INVALID_ARGUMENTS",
                "Cannot combine --check with --tag.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        raw_latest = updater.fetch_latest_remote_version(timeout_sec=5.0)
        latest_sv = updater.parse_semver(raw_latest) if raw_latest is not None else None
        if latest_sv is None:
            raise AgenticVenvError(
                "ERR_UPDATE_CHECK_FAILED",
                "Could not determine latest agentic-venv release version from remote.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        latest_ver = f"{latest_sv[0]}.{latest_sv[1]}.{latest_sv[2]}"
        updater.record_checked_version(latest_ver)
        update_available = cur_sv is not None and latest_sv > cur_sv
        if ns.json_output:
            sys.stdout.write(
                json.dumps(
                    {
                        "current_version": __version__,
                        "latest_version": latest_ver,
                        "update_available": update_available,
                    },
                    indent=2,
                )
                + "\n"
            )
        elif update_available:
            sys.stdout.write(
                f"Update available: {__version__} -> {latest_ver} (run 'agentic-venv update' to install).\n"
            )
        else:
            sys.stdout.write(f"agentic-venv {__version__} is up to date (latest: {latest_ver}).\n")
        return int(ExitCode.SUCCESS)

    if ns.tag is not None:
        tag_sv = updater.parse_semver(ns.tag)
        if tag_sv is None:
            raise AgenticVenvError(
                "ERR_INVALID_ARGUMENTS",
                f"Invalid --tag '{ns.tag}' (expected X.Y.Z or agentic-venv-X.Y.Z).",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        target_ver = f"{tag_sv[0]}.{tag_sv[1]}.{tag_sv[2]}"
        already_current = cur_sv == tag_sv
    else:
        raw_latest = updater.fetch_latest_remote_version(timeout_sec=5.0)
        latest_sv = updater.parse_semver(raw_latest) if raw_latest is not None else None
        if latest_sv is None:
            raise AgenticVenvError(
                "ERR_UPDATE_CHECK_FAILED",
                "Could not determine latest agentic-venv release version from remote.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        target_ver = f"{latest_sv[0]}.{latest_sv[1]}.{latest_sv[2]}"
        updater.record_checked_version(target_ver)
        already_current = cur_sv is not None and latest_sv <= cur_sv

    if already_current and not ns.force:
        if ns.json_output:
            sys.stdout.write(
                json.dumps(
                    {
                        "exit_code": 0,
                        "updated": False,
                        "current_version": __version__,
                        "latest_version": target_ver,
                        "target_version": target_ver,
                    },
                    indent=2,
                )
                + "\n"
            )
        else:
            sys.stdout.write(f"agentic-venv {__version__} is already up to date (latest: {target_ver}).\n")
        return int(ExitCode.SUCCESS)

    if updater.is_editable_install() and not ns.force and os.environ.get("AGENTIC_VENV_FORCE_SELF_UPDATE") != "1":
        raise AgenticVenvError(
            "ERR_EDITABLE_INSTALL",
            "Current agentic-venv is an editable development checkout; pull git changes directly or pass --force.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    if not ns.yes and not ns.json_output and sys.stdin.isatty() and sys.stderr.isatty():
        sys.stderr.write(f"Update agentic-venv {__version__} -> {target_ver}? [Y/n]: ")
        sys.stderr.flush()
        ans = sys.stdin.readline()
        if ans == "" or ans.strip().lower() not in ("", "y", "yes"):
            if ans != "":
                updater.record_declined_update(target_ver)
            raise AgenticVenvError("ERR_USER_DECLINED", "Update declined by user.", ExitCode.PREFLIGHT_BLOCKED)

    rc = updater.perform_self_update(
        target_version=target_ver,
        bin_dir=Path(ns.bin_dir).expanduser() if ns.bin_dir else None,
        force_editable=bool(ns.force),
    )
    if rc != 0:
        raise AgenticVenvError(
            "ERR_UPDATE_FAILED",
            f"Self-update installer exited with status {rc} while installing {target_ver}.",
            ExitCode.INTERNAL_ERROR,
        )

    if ns.json_output:
        sys.stdout.write(
            json.dumps(
                {
                    "exit_code": 0,
                    "updated": True,
                    "current_version": __version__,
                    "target_version": target_ver,
                },
                indent=2,
            )
            + "\n"
        )
    else:
        sys.stdout.write(f"Updated agentic-venv {__version__} -> {target_ver}.\n")
    return int(ExitCode.SUCCESS)


_RUN_VALUE_FLAGS = frozenset(
    {
        "--from",
        "--from-dir",
        "--vendor",
        "--to",
        "-p",
        "--workdir",
        "--cwd",
        "--scope",
        "--include-user",
        "--parts",
        "--include",
        "--headless",
        "--on-unmapped",
        "--install-missing",
        "--clone-into",
    }
)


def _split_argv_at_double_dash(args_list: list[str]) -> tuple[list[str], list[str]]:
    """Split `run` args only on a standalone `--` delimiter, skipping option-value pairs."""
    kept: list[str] = [args_list[0]]
    idx = 1
    while idx < len(args_list):
        tok = args_list[idx]
        if tok == "--":
            return kept, args_list[idx + 1 :]
        if tok in _RUN_VALUE_FLAGS and idx + 1 < len(args_list):
            val = args_list[idx + 1]
            if val == "--":
                # Rewrite `--flag --` as `--flag=--` so stdlib argparse does not strip `--` as end-of-options
                kept.append(f"{tok}=--")
            else:
                kept.extend([tok, val])
            idx += 2
        else:
            kept.append(tok)
            idx += 1
    return kept, []


_split_run_passthrough = _split_argv_at_double_dash


def _peek_avenv_source_vendor(avenv_path: Path) -> VendorId:
    with tempfile.TemporaryDirectory(prefix="avenv-peek-") as tmp_s:
        loaded = read_avenv_archive(avenv_path.expanduser(), ensure_dir_0700(Path(tmp_s) / "ext"))
        return loaded.manifest.source_vendor


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint mapping all subcommands & errors onto standardized exit codes 0 | 1 | 2 | 3."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    wants_json = False

    try:
        if raw_args and raw_args[0] == "_shim-exec":
            return shim_cli_entry(raw_args)

        updater.maybe_prompt_auto_update(raw_args)

        if not raw_args or (raw_args[0] not in _SUBCOMMANDS and raw_args[0] not in _PASSTHROUGH_TOP_FLAGS):
            args_list = ["port", *raw_args]
        else:
            args_list = raw_args

        extra_vendor_args: list[str] = []
        if args_list and args_list[0] == "run":
            args_list, extra_vendor_args = _split_argv_at_double_dash(args_list)

        wants_json = "--json" in args_list
        parser = build_parser()

        ns = parser.parse_args(args_list)
        sub = ns.subcommand or "port"

        if sub == "create":
            if ns.from_source is not None and (ns.from_file is not None or ns.from_dir is not None):
                raise AgenticVenvError(
                    "ERR_CONFLICTING_SOURCE",
                    "Cannot combine --from with --from-file or --from-dir.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if ns.from_file is not None and ns.from_dir is not None:
                raise AgenticVenvError(
                    "ERR_CONFLICTING_SOURCE",
                    "Cannot combine --from-file and --from-dir.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if ns.from_source is not None and not ns.from_source.strip():
                raise AgenticVenvError(
                    "ERR_INVALID_ARGUMENTS",
                    "--from source must not be empty.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if ns.from_file is not None and not ns.from_file.strip():
                raise AgenticVenvError(
                    "ERR_INVALID_ARGUMENTS",
                    "--from-file path must not be empty.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )

            store = VenvStore()
            is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty() and not ns.json_output)
            eff_unmapped: Literal["ask", "skip", "fail"] = (
                ns.on_unmapped if ns.on_unmapped is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            )
            eff_install: Literal["ask", "auto", "skip"] = (
                ns.install_missing if ns.install_missing is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            )
            inc_user = parse_part_tokens(ns.include_user, default_mode="harness") if ns.include_user else None
            parts_set = parse_part_tokens(ns.parts, default_mode="both") if ns.parts else None
            prefix_path = Path(ns.prefix) if ns.prefix else None

            if ns.from_file is not None:
                avenv_p = Path(ns.from_file).expanduser()
                eff_vendor: VendorId = (
                    cast(VendorId, ns.vendor) if ns.vendor is not None else _peek_avenv_source_vendor(avenv_p)
                )
                venv_dir, meta = import_avenv(
                    store=store,
                    avenv_path=avenv_p,
                    name=ns.name,
                    to_vendor=eff_vendor,
                    workdir=ns.workdir,
                    clone_into=ns.clone_into,
                    new_worktree=ns.new_worktree,
                    prefix=prefix_path,
                    include_parts=parts_set,
                    on_unmapped=eff_unmapped,
                    install_missing=eff_install,
                )
            elif ns.from_source is not None:
                src = ns.from_source.strip()
                src_path = Path(src).expanduser()
                is_venv_source = _is_bare_persisted_venv_name(src, store.envs_dir) or (
                    src_path.is_dir() and (src_path / "venv.json").is_file()
                )

                if is_venv_source:
                    src_venv_dir, src_meta = store.load_venv(src)
                    eff_vendor = cast(VendorId, ns.vendor) if ns.vendor is not None else src_meta.vendor
                    if ns.workdir is None and ns.clone_into is None and prefix_path is None and parts_set is None:
                        venv_dir, meta = switch_venv(
                            store=store,
                            source_ref=src,
                            to_vendor=eff_vendor,
                            target_name=ns.name,
                            new_worktree=ns.new_worktree,
                            on_unmapped=eff_unmapped,
                        )
                    else:
                        eff_wd_sw = ns.workdir or src_meta.workdir_realpath
                        same_inplace_wd = (
                            not bool(ns.new_worktree)
                            and ns.clone_into is None
                            and Path(eff_wd_sw).expanduser().exists()
                            and canonical_path(eff_wd_sw) == src_meta.workdir_realpath
                        )
                        with tempfile.TemporaryDirectory(prefix="avenv-create-sw-") as tmp_sw:
                            tmp_av = ensure_dir_0700(Path(tmp_sw)) / "switch.avenv"
                            store.export_venv(src_venv_dir, tmp_av, mode="both", redact=True)
                            venv_dir, meta = import_avenv(
                                store=store,
                                avenv_path=tmp_av,
                                name=ns.name,
                                to_vendor=eff_vendor,
                                workdir=eff_wd_sw,
                                clone_into=ns.clone_into,
                                new_worktree=ns.new_worktree,
                                prefix=prefix_path,
                                include_parts=parts_set,
                                on_unmapped=eff_unmapped,
                                install_missing=eff_install,
                                skip_git_unpack=same_inplace_wd,
                            )
                elif src_path.is_file():
                    eff_vendor = (
                        cast(VendorId, ns.vendor) if ns.vendor is not None else _peek_avenv_source_vendor(src_path)
                    )
                    venv_dir, meta = import_avenv(
                        store=store,
                        avenv_path=src_path,
                        name=ns.name,
                        to_vendor=eff_vendor,
                        workdir=ns.workdir,
                        clone_into=ns.clone_into,
                        new_worktree=ns.new_worktree,
                        prefix=prefix_path,
                        include_parts=parts_set,
                        on_unmapped=eff_unmapped,
                        install_missing=eff_install,
                    )
                elif src_path.is_dir():
                    if ns.vendor is None:
                        raise AgenticVenvError(
                            "ERR_MISSING_VENDOR",
                            "Creating a virtual environment from a directory requires --vendor (claude, codex, or agy).",
                            ExitCode.PREFLIGHT_BLOCKED,
                        )
                    eff_scope: ScopeMode = (
                        cast(ScopeMode, ns.scope) if ns.scope is not None else ("both" if inc_user else "project")
                    )
                    venv_dir, meta = store.create_venv(
                        name=ns.name,
                        vendor=cast(VendorId, ns.vendor),
                        workdir=ns.workdir,
                        prefix=prefix_path,
                        new_worktree=ns.new_worktree,
                        scope=eff_scope,
                        from_vendor=ns.from_vendor,
                        from_dir=str(src_path),
                        include_user_parts=inc_user,
                        parts=parts_set,
                    )
                else:
                    raise AgenticVenvError(
                        "ERR_SOURCE_NOT_FOUND",
                        f"Source '{src}' not found (expected a persisted venv name, .avenv archive, or directory).",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
            else:
                if ns.vendor is None:
                    raise AgenticVenvError(
                        "ERR_MISSING_VENDOR",
                        "Creating a virtual environment requires --vendor (claude, codex, or agy).",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                eff_scope_c: ScopeMode | None = (
                    cast(ScopeMode, ns.scope)
                    if ns.scope is not None
                    else (("both" if ns.from_dir else "user") if inc_user else None)
                )
                venv_dir, meta = store.create_venv(
                    name=ns.name,
                    vendor=cast(VendorId, ns.vendor),
                    workdir=ns.workdir,
                    prefix=prefix_path,
                    new_worktree=ns.new_worktree,
                    scope=eff_scope_c,
                    from_vendor=ns.from_vendor,
                    from_dir=ns.from_dir,
                    include_user_parts=inc_user,
                    parts=parts_set,
                )

            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, "venv_dir": str(venv_dir), **meta.model_dump()}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Created agentic-venv '{meta.name}' ({meta.vendor}) at {venv_dir} -> {meta.workdir_realpath}\n")
            return int(ExitCode.SUCCESS)

        if sub == "activate":
            return activate_venv(
                store=VenvStore(),
                name=ns.name,
                shell=ns.shell,
                command=ns.command,
                strict_isolation=bool(ns.strict_isolation),
                no_cd=bool(ns.no_cd),
                allow_nested=bool(ns.allow_nested),
            )

        if sub == "deactivate":
            active_venv = os.environ.get("AGENTIC_VENV", "").strip()
            if not active_venv:
                raise AgenticVenvError(
                    "ERR_NO_ACTIVE_VENV",
                    "No active agentic-venv environment. Activate one first with 'agentic-venv activate <name>'.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            raise AgenticVenvError(
                "ERR_DEACTIVATE_SUBSHELL",
                f"Cannot exit parent shell '{active_venv}' from a child process. "
                "Run 'deactivate' (or 'exit') in this shell; newly activated zsh/bash shells support 'agentic-venv deactivate' directly.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        if sub == "run":
            provided_sources = [x for x in (ns.source, ns.from_source, ns.from_dir) if x is not None]
            if len(provided_sources) > 1:
                raise AgenticVenvError(
                    "ERR_CONFLICTING_SOURCE",
                    "Pass at most one of positional [source], --from, or --from-dir.",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            if ns.from_dir is not None:
                fd_trimmed = ns.from_dir.strip()
                if not fd_trimmed:
                    raise AgenticVenvError("ERR_SOURCE_NOT_FOUND", "--from-dir must not be empty.", ExitCode.PREFLIGHT_BLOCKED)
                if not Path(fd_trimmed).expanduser().is_dir():
                    raise AgenticVenvError(
                        "ERR_SOURCE_NOT_FOUND",
                        f"Directory '{fd_trimmed}' does not exist.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
            eff_from_ref = (
                ns.from_source
                if ns.from_source is not None
                else (canonical_path(ns.from_dir.strip()) if ns.from_dir is not None else None)
            )
            is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty() and not ns.json_output)
            eff_unmapped_r: Literal["ask", "skip", "fail"] = (
                ns.on_unmapped if ns.on_unmapped is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            )
            eff_install_r: Literal["ask", "auto", "skip"] = (
                ns.install_missing if ns.install_missing is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            )
            inc_user_r = parse_part_tokens(ns.include_user, default_mode="harness") if ns.include_user else None
            parts_set_r = parse_part_tokens(ns.parts, default_mode="both") if ns.parts else None
            run_info: dict[str, Any] = {}
            rc = run_ephemeral(
                source=ns.source,
                from_ref=eff_from_ref,
                vendor=cast(VendorId | None, ns.vendor),
                workdir=ns.workdir,
                scope=cast(ScopeMode | None, ns.scope),
                include_user=inc_user_r,
                include_parts=parts_set_r,
                headless_prompt=ns.headless,
                extra_args=extra_vendor_args,
                strict_isolation=bool(ns.strict_isolation),
                on_unmapped=eff_unmapped_r,
                install_missing=eff_install_r,
                clone_into=Path(ns.clone_into) if ns.clone_into else None,
                store=VenvStore(),
                out_info=run_info,
            )
            if ns.json_output:
                resolved_v = run_info.get("vendor", ns.vendor)
                sys.stdout.write(json.dumps({"exit_code": rc, "ephemeral": True, "vendor": resolved_v}, indent=2) + "\n")
            return rc

        if sub == "list":
            if ns.vendor is not None or ns.include_all or ns.include_exec or ns.cwd is not None or ns.limit is not None:
                orch = Orchestrator()
                raw_cwd = ns.cwd if ns.cwd is not None else os.getcwd()
                sessions = orch.list_sessions(
                    vendor=ns.vendor or "all",
                    cwd=raw_cwd,
                    include_all=bool(ns.include_all),
                    include_exec=bool(ns.include_exec),
                    limit=int(ns.limit if ns.limit is not None else 20),
                )
                if ns.json_output:
                    sys.stdout.write(json.dumps([s.model_dump() for s in sessions], indent=2) + "\n")
                else:
                    for s in sessions:
                        sys.stdout.write(f"[{s.liveness}] {s.vendor}\t{s.session_id}\t{s.cwd_realpath}\t{s.title or s.preview}\n")
                return int(ExitCode.SUCCESS)

            venvs = VenvStore().list_venvs() if (_raw_av_home() / "envs").is_dir() else []
            if ns.json_output:
                sys.stdout.write(json.dumps([v.model_dump() for v in venvs], indent=2) + "\n")
            elif not venvs:
                sys.stdout.write("No virtual environments found.\n")
            else:
                for v in venvs:
                    sys.stdout.write(f"{v.name}\t{v.vendor}\tturns={v.synced_turn_count}\t{v.workdir_realpath}\n")
            return int(ExitCode.SUCCESS)

        if sub == "inspect":
            return _handle_inspect(ns, Orchestrator())

        if sub == "destroy":
            store = VenvStore()
            ref = Path(ns.prefix) if ns.prefix else ns.name
            if not ref:
                raise AgenticVenvError("ERR_INVALID_ARGUMENTS", "Provide <name> or -p/--prefix <dir>.", ExitCode.PREFLIGHT_BLOCKED)
            venv_dir, meta = store.load_venv(ref)
            store.destroy_venv(venv_dir, keep_worktree=bool(ns.keep_worktree))
            if ns.json_output:
                sys.stdout.write(
                    json.dumps(
                        {"exit_code": 0, "destroyed": meta.name, "venv_dir": str(venv_dir), "kept_worktree": bool(ns.keep_worktree)},
                        indent=2,
                    )
                    + "\n"
                )
            else:
                sys.stdout.write(f"Destroyed agentic-venv '{meta.name}' ({venv_dir}).\n")
            return int(ExitCode.SUCCESS)

        if sub == "doctor":
            return _handle_doctor(ns, Orchestrator())

        if sub == "export":
            store = VenvStore()
            orch = Orchestrator()
            pos_mode = _EXPORT_POS_MODES.get(ns.pos1) if ns.pos1 else None
            if pos_mode is not None:
                if ns.mode is not None and ns.mode != pos_mode:
                    raise AgenticVenvError("ERR_INVALID_ARGUMENTS", "Conflicting positional mode and --mode.", ExitCode.PREFLIGHT_BLOCKED)
                eff_mode: SnapshotMode = pos_mode
                target_arg = ns.pos2
            else:
                if ns.pos2 is not None:
                    raise AgenticVenvError("ERR_INVALID_ARGUMENTS", f"Unknown export mode '{ns.pos1}'.", ExitCode.PREFLIGHT_BLOCKED)
                eff_mode = cast(SnapshotMode, ns.mode) if ns.mode is not None else "both"
                target_arg = ns.pos1

            out_path = Path(ns.out_path).expanduser()
            redact = not bool(ns.no_redact)
            venv_ref = Path(ns.prefix) if ns.prefix else target_arg

            managed_venv_dir: Path | None = None
            if venv_ref is not None and ns.from_dir is None and ns.from_vendor is None and ns.scope is None and ns.include_user is None:
                try:
                    managed_venv_dir, _ = store.load_venv(venv_ref)
                except AgenticVenvError:
                    if not Path(str(venv_ref)).expanduser().is_dir():
                        raise

            if managed_venv_dir is not None:
                inc_parts = parse_part_tokens(ns.include, default_mode=eff_mode) if ns.include else None
                manifest = store.export_venv(managed_venv_dir, out_path, mode=eff_mode, include_parts=inc_parts, redact=redact)
            else:
                eff_from_dir = ns.from_dir or (str(target_arg) if target_arg is not None else None)
                manifest = _export_direct(
                    orch=orch,
                    out_path=out_path,
                    mode=eff_mode,
                    from_dir=eff_from_dir,
                    from_vendor=ns.from_vendor,
                    session_ref=ns.session,
                    scope=ns.scope,
                    include_user=ns.include_user,
                    include_raw=ns.include,
                    redact=redact,
                )

            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, "path": str(out_path), **manifest.model_dump()}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Exported {manifest.mode} snapshot -> {out_path} (sha256={manifest.bundle_sha256[:12]})\n")
            return int(ExitCode.SUCCESS)

        if sub == "import":
            store = VenvStore()
            is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty() and not ns.json_output)
            eff_unmapped: Literal["ask", "skip", "fail"] = (
                ns.on_unmapped if ns.on_unmapped is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            )
            eff_install: Literal["ask", "auto", "skip"] = (
                ns.install_missing if ns.install_missing is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            )
            def_m: SnapshotMode = "both" if ns.mode in (None, "auto") else cast(SnapshotMode, ns.mode)
            inc_parts = parse_part_tokens(ns.include, default_mode=def_m) if ns.include else None
            venv_dir, meta = import_avenv(
                store=store,
                avenv_path=Path(ns.avenv_path),
                name=ns.name,
                to_vendor=ns.to_vendor,
                workdir=ns.workdir,
                clone_into=ns.clone_into,
                new_worktree=ns.new_worktree,
                prefix=Path(ns.prefix) if ns.prefix else None,
                mode=ns.mode or "auto",
                include_parts=inc_parts,
                on_unmapped=eff_unmapped,
                install_missing=eff_install,
            )
            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, "venv_dir": str(venv_dir), **meta.model_dump()}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Imported '{ns.avenv_path}' -> venv '{meta.name}' ({meta.vendor}) at {meta.workdir_realpath}\n")
            return int(ExitCode.SUCCESS)

        if sub == "apply":
            store = VenvStore()
            inc_parts = parse_part_tokens(ns.include, default_mode="content") if ns.include else None
            meta = apply_avenv_into_venv(
                store=store,
                avenv_path=Path(ns.avenv_path),
                target_ref=ns.into_venv,
                include_parts=inc_parts,
                force=bool(ns.force),
            )
            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, **meta.model_dump()}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Applied '{ns.avenv_path}' into venv '{meta.name}' (turns={meta.synced_turn_count}).\n")
            return int(ExitCode.SUCCESS)

        if sub == "switch":
            store = VenvStore()
            is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty() and not ns.json_output)
            eff_wt: str | bool = False if ns.in_place else (ns.new_worktree if ns.new_worktree is not None else True)
            eff_unmapped = ns.on_unmapped if ns.on_unmapped is not None else ("ask" if (is_tty and not ns.yes) else "skip")
            venv_dir, meta = switch_venv(
                store=store,
                source_ref=ns.source_venv,
                to_vendor=ns.to_vendor,
                target_name=ns.name,
                new_worktree=eff_wt,
                copy_env_secrets=not bool(ns.no_copy_env_secrets),
                on_unmapped=eff_unmapped,
            )
            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, "venv_dir": str(venv_dir), **meta.model_dump()}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Switched '{ns.source_venv}' -> '{meta.name}' ({meta.vendor}) at {meta.workdir_realpath}\n")
            return int(ExitCode.SUCCESS)

        if sub == "diff":
            store = VenvStore()
            with ExitStack() as stack:
                path_a = _resolve_diff_side(store, ns.ref_a, stack)
                path_b = _resolve_diff_side(store, ns.ref_b, stack)
                report = diff_snapshots(path_a, path_b)
            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, **report}, indent=2) + "\n")
            else:
                sys.stdout.write(format_diff_report(report) + "\n")
            return int(ExitCode.SUCCESS)

        if sub == "promote":
            store = VenvStore()
            eff_p_scope: Literal["user", "project"] = (
                cast(Literal["user", "project"], ns.scope)
                if ns.scope is not None
                else ("project" if ns.target_dir is not None else "user")
            )
            p_parts = parse_part_tokens(ns.parts, default_mode="harness") if ns.parts else None
            p_journal = promote_source(
                store=store,
                source_ref=ns.source_ref,
                to_vendor=ns.to_vendor,
                scope=eff_p_scope,
                target_dir=ns.target_dir,
                parts=p_parts,
                dry_run=bool(ns.dry_run),
            )
            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, "dry_run": bool(ns.dry_run), **p_journal.model_dump()}, indent=2) + "\n")
            else:
                lbl = "Dry-run promotion" if ns.dry_run else "Promoted"
                sys.stdout.write(f"{lbl} ({p_journal.promotion_id}) -> {p_journal.target_root}\n")
            return int(ExitCode.SUCCESS)

        if sub == "unpromote":
            unpromote(VenvStore(), ns.promotion_id)
            if ns.json_output:
                sys.stdout.write(json.dumps({"exit_code": 0, "unpromoted": ns.promotion_id, "rolled_back": True}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Unpromoted {ns.promotion_id}.\n")
            return int(ExitCode.SUCCESS)

        if sub == "rollback":
            if _has_managed_venv(ns.port_ref):
                meta = rollback_venv_apply(VenvStore(), ns.port_ref)
                if ns.json_output:
                    sys.stdout.write(json.dumps({"exit_code": 0, "rolled_back": True, "kind": "venv", **meta.model_dump()}, indent=2) + "\n")
                else:
                    sys.stdout.write(f"Rolled back apply snapshot on venv '{meta.name}'.\n")
                return int(ExitCode.SUCCESS)

            orch = Orchestrator()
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

        if sub == "adopt":
            return _handle_adopt(ns, VenvStore())

        if sub == "update":
            return _handle_update(ns)

        orch = Orchestrator()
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

        # Default / backward-compatible `port`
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
            sys.stdout.write(f"Ported {res.manifest.direction} ({res.manifest.port_id}) -> {res.manifest.target.get('target_cwd')}\n")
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
