"""Conda-style `activate` subshell launcher, recursion-safe vendor shims, and ephemeral `run` engine."""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Literal, cast

from agentic_venv.archive import read_avenv_archive
from agentic_venv.models import (
    AgenticVenvError,
    ExitCode,
    ScopeMode,
    VendorId,
)
from agentic_venv.onboard import import_avenv
from agentic_venv.selectors import ALL_PARTS
from agentic_venv.utils.paths import atomic_write_0600, canonical_path, ensure_dir_0700
from agentic_venv.venv_store import (
    _SAFE_VENV_NAME_RE,
    VenvStore,
    _isolated_vendor_env,
    _temp_environ,
    detect_host_globals,
)

_VALID_VENDORS: tuple[VendorId, VendorId, VendorId] = ("claude", "codex", "agy")


def _is_bare_persisted_venv_name(ref: str, envs_dir: Path) -> bool:
    """Return True when `ref` is a bare persisted venv name in `envs_dir` (not `./<name>` or `*.avenv`)."""
    return (
        not ref.endswith(".avenv")
        and bool(_SAFE_VENV_NAME_RE.match(ref))
        and (envs_dir / ref / "venv.json").is_file()
    )


def prepare_activation_shims(
    venv_dir: Path,
    vendor: VendorId,
    python_exe: str | None = None,
) -> Path:
    """Create `0700` `<venv_dir>/bin/<vendor>` and `<venv_dir>/bin/deactivate` shims."""
    if vendor not in _VALID_VENDORS:
        raise AgenticVenvError(
            "ERR_INVALID_VENDOR",
            f"Invalid vendor '{vendor}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    real_venv = Path(canonical_path(Path(venv_dir).expanduser()))
    shim_dir = ensure_dir_0700(real_venv / "bin")
    py = python_exe or sys.executable

    for other_v in _VALID_VENDORS:
        if other_v != vendor:
            stale = shim_dir / other_v
            if os.path.lexists(stale):
                stale.unlink()

    vendor_shim = shim_dir / vendor
    vendor_script = (
        "#!/bin/sh\n"
        f"exec {shlex.quote(py)} -m agentic_venv _shim-exec "
        f"{shlex.quote(str(real_venv))} {shlex.quote(vendor)} \"$@\"\n"
    )
    atomic_write_0600(vendor_shim, vendor_script)
    os.chmod(vendor_shim, 0o700)

    deactivate_shim = shim_dir / "deactivate"
    deactivate_script = (
        "#!/bin/sh\n"
        "echo \"agentic-venv: 'deactivate' must be run as a shell function inside an activated subshell (or run 'exit').\" >&2\n"
        "exit 2\n"
    )
    atomic_write_0600(deactivate_shim, deactivate_script)
    os.chmod(deactivate_shim, 0o700)

    return shim_dir


def clean_shim_from_path(raw_path: str, shim_dir: Path) -> str:
    """Strip `shim_dir` (both raw string and canonical realpath) from a `PATH` string."""
    if not raw_path:
        return ""
    raw_target = os.path.normpath(str(shim_dir))
    try:
        canon_target = canonical_path(shim_dir)
    except OSError:
        canon_target = raw_target

    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        norm_entry = os.path.normpath(entry)
        if norm_entry == raw_target or norm_entry == canon_target:
            continue
        try:
            if canonical_path(entry) == canon_target:
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


def _infer_store_for_venv(real_venv: Path, store: VenvStore | None) -> VenvStore:
    if store is not None:
        return store
    if real_venv.parent.name == "envs" and (real_venv / "venv.json").is_file():
        return VenvStore(home=real_venv.parent.parent)
    return VenvStore()


def shim_exec_vendor(
    venv_dir: Path,
    vendor: VendorId,
    user_argv: list[str],
    store: VenvStore | None = None,
    runner_fn: Callable[..., int] | None = None,
) -> int:
    """Execute real host `vendor` CLI inside `venv_dir` without recursive shim re-entry."""
    if vendor not in _VALID_VENDORS:
        raise AgenticVenvError(
            "ERR_INVALID_VENDOR",
            f"Invalid vendor '{vendor}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    real_venv = Path(canonical_path(Path(venv_dir).expanduser()))
    eff_store = _infer_store_for_venv(real_venv, store)
    shim_dir = real_venv / "bin"
    cleaned_path = clean_shim_from_path(os.environ.get("PATH", ""), shim_dir)

    real_bin = shutil.which(vendor, path=cleaned_path)
    if real_bin is None:
        raise AgenticVenvError(
            "ERR_HOST_CLI_NOT_FOUND",
            f"Host CLI '{vendor}' not found on PATH outside active venv shim.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    strict_flag = os.environ.get("AGENTIC_VENV_STRICT_ISOLATION", "").strip() == "1"
    caller_cwd = canonical_path(os.getcwd())
    with _temp_environ({"PATH": cleaned_path}):
        return eff_store.run_venv(
            real_venv,
            extra_args=list(user_argv),
            strict_isolation=strict_flag,
            runner_fn=runner_fn,
            resolved_executable=real_bin,
            env_overrides={"PATH": cleaned_path},
            cwd_override=caller_cwd,
        )


def _render_posix_activation_snippet(
    *,
    shim_dir: Path,
    venv_name: str,
    venv_dir: Path,
    include_prompt: bool,
    prompt_var: Literal["PROMPT", "PS1"] = "PS1",
    default_prompt: str = "\\$ ",
    allow_hyphen_func: bool = False,
    python_exe: str | None = None,
) -> str:
    """Render POSIX-compatible shell snippet that prepends `shim_dir` to `PATH` and defines `deactivate`."""
    q_shim = shlex.quote(str(shim_dir))
    q_name = shlex.quote(venv_name)
    q_dir = shlex.quote(str(venv_dir))
    q_prefix = shlex.quote(f"({venv_name}) ")
    q_py = shlex.quote(python_exe or sys.executable)

    lines = [
        f"_av_shim_dir={q_shim}",
        '_av_clean=":${PATH:-}:"',
        "while :; do",
        '  case "$_av_clean" in',
        '    *":${_av_shim_dir}:"*)',
        '      _av_clean="${_av_clean%%":${_av_shim_dir}:"*}:${_av_clean#*":${_av_shim_dir}:"}"',
        "      ;;",
        "    *)",
        "      break",
        "      ;;",
        "  esac",
        "done",
        '_av_clean="${_av_clean#:}"',
        '_av_clean="${_av_clean%:}"',
        'if [ -n "$_av_clean" ]; then',
        '  export PATH="${_av_shim_dir}:${_av_clean}"',
        "else",
        '  export PATH="${_av_shim_dir}"',
        "fi",
        "unset _av_shim_dir _av_clean",
        f"export AGENTIC_VENV={q_name}",
        f"export AGENTIC_VENV_DIR={q_dir}",
        "deactivate() { exit 0; }",
    ]
    if allow_hyphen_func:
        lines.extend(
            [
                "unalias agentic-venv >/dev/null 2>&1 || true",
                "agentic-venv() {",
                '  if [ "${1:-}" = "deactivate" ] && [ "$#" -eq 1 ]; then',
                "    exit 0",
                "  fi",
                '  _av_ext=""',
                '  if [ -n "${ZSH_VERSION:-}" ]; then',
                '    _av_ext="$(whence -p agentic-venv 2>/dev/null || true)"',
                '  elif [ -n "${BASH_VERSION:-}" ]; then',
                '    _av_ext="$(type -P agentic-venv 2>/dev/null || true)"',
                "  fi",
                '  if [ -n "$_av_ext" ]; then',
                "    unset _av_ext",
                '    command agentic-venv "$@"',
                "  else",
                "    unset _av_ext",
                f'    {q_py} -m agentic_venv "$@"',
                "  fi",
                "}",
            ]
        )
    if include_prompt:
        lines.extend(
            [
                f"_av_prefix={q_prefix}",
                f'case "${{{prompt_var}:-}}" in',
                '  "${_av_prefix}"*) ;;',
                f'  *) {prompt_var}="${{_av_prefix}}${{{prompt_var}:-{default_prompt}}}" ;;',
                "esac",
            ]
        )
        if prompt_var == "PS1":
            lines.append("export PS1")
        lines.append("unset _av_prefix")
    return "\n".join(lines) + "\n"


def _resolve_shell_executable(shell: str | None) -> str:
    raw = (shell or os.environ.get("SHELL") or "/bin/sh").strip() or "/bin/sh"
    if "/" in raw or os.sep in raw:
        cand = Path(raw).expanduser()
        if not cand.is_file():
            raise AgenticVenvError(
                "ERR_SHELL_NOT_FOUND",
                f"Shell executable '{raw}' does not exist.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        return str(cand)
    found = shutil.which(raw)
    if found is None:
        raise AgenticVenvError(
            "ERR_SHELL_NOT_FOUND",
            f"Shell '{raw}' not found on PATH.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    return found


def activate_venv(
    store: VenvStore,
    name: str,
    shell: str | None = None,
    command: str | None = None,
    strict_isolation: bool = False,
    no_cd: bool = False,
    allow_nested: bool = False,
) -> int:
    """Spawn an interactive Conda-style subshell bound to persisted venv `name`."""
    active_outer = os.environ.get("AGENTIC_VENV", "").strip()
    if active_outer and not allow_nested:
        raise AgenticVenvError(
            "ERR_NESTED_ACTIVATION",
            f"Already inside active virtual environment '{active_outer}'. Run 'agentic-venv deactivate' (or 'deactivate') first or pass --allow-nested.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    venv_dir, meta = store.load_venv(name)
    with _isolated_vendor_env(venv_dir):
        leaks = detect_host_globals(meta.vendor)
    meta.host_global_warnings = list(leaks)
    store._save_meta(venv_dir, meta)
    if strict_isolation and leaks:
        raise AgenticVenvError(
            "ERR_STRICT_ISOLATION_VIOLATION",
            f"Strict isolation blocked on '{meta.vendor}' due to host globals: {', '.join(leaks)}",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    shim_dir = prepare_activation_shims(venv_dir, meta.vendor)
    shell_bin = _resolve_shell_executable(shell)
    shell_kind = Path(shell_bin).name.lower()

    if no_cd or not os.path.isdir(meta.workdir_realpath):
        launch_cwd = os.getcwd()
    else:
        launch_cwd = meta.workdir_realpath

    rc_dir = Path(tempfile.mkdtemp(prefix="av-rc-"))
    os.chmod(rc_dir, 0o700)
    try:
        child_env = os.environ.copy()
        cleaned_parent_path = clean_shim_from_path(child_env.get("PATH", ""), shim_dir)
        child_env["PATH"] = f"{shim_dir}{os.pathsep}{cleaned_parent_path}" if cleaned_parent_path else str(shim_dir)
        child_env["AGENTIC_VENV"] = meta.name
        child_env["AGENTIC_VENV_DIR"] = str(venv_dir)
        if strict_isolation:
            child_env["AGENTIC_VENV_STRICT_ISOLATION"] = "1"

        if shell_kind == "zsh":
            orig_zdotdir_set = "1" if "ZDOTDIR" in child_env else "0"
            orig_zdotdir = child_env.get("ZDOTDIR", "")
            child_env["AV_RC_ZDOTDIR"] = str(rc_dir)
            child_env["AV_ORIG_ZDOTDIR_SET"] = orig_zdotdir_set
            child_env["AV_ORIG_ZDOTDIR"] = orig_zdotdir
            child_env["ZDOTDIR"] = str(rc_dir)

            zshenv_path = rc_dir / ".zshenv"
            zshrc_path = rc_dir / ".zshrc"
            zshenv_body = (
                'if [ "${AV_ORIG_ZDOTDIR_SET:-0}" = "1" ]; then\n'
                '  export ZDOTDIR="$AV_ORIG_ZDOTDIR"\n'
                "else\n"
                "  unset ZDOTDIR\n"
                "fi\n"
                "unset AV_ORIG_ZDOTDIR AV_ORIG_ZDOTDIR_SET\n"
                'if [ "${AGENTIC_VENV_NO_USER_RC:-0}" != "1" ]; then\n'
                '  _av_uzd="${ZDOTDIR:-$HOME}"\n'
                '  if [ -f "${_av_uzd}/.zshenv" ]; then\n'
                '    . "${_av_uzd}/.zshenv"\n'
                "  fi\n"
                "  unset _av_uzd\n"
                "fi\n"
                "if [[ -o interactive ]]; then\n"
                '  if [ -n "${ZDOTDIR+x}" ]; then\n'
                '    AV_POST_ZSHENV_ZDOTDIR_SET="1"\n'
                '    AV_POST_ZSHENV_ZDOTDIR="$ZDOTDIR"\n'
                "  else\n"
                '    AV_POST_ZSHENV_ZDOTDIR_SET="0"\n'
                '    AV_POST_ZSHENV_ZDOTDIR=""\n'
                "  fi\n"
                '  export ZDOTDIR="$AV_RC_ZDOTDIR"\n'
                "else\n"
                "  unset AV_RC_ZDOTDIR\n"
                "fi\n"
                + _render_posix_activation_snippet(
                    shim_dir=shim_dir,
                    venv_name=meta.name,
                    venv_dir=venv_dir,
                    include_prompt=False,
                    allow_hyphen_func=True,
                )
            )
            zshrc_body = (
                "if [[ -o interactive ]]; then\n"
                '  if [ "${AV_POST_ZSHENV_ZDOTDIR_SET:-0}" = "1" ]; then\n'
                '    export ZDOTDIR="$AV_POST_ZSHENV_ZDOTDIR"\n'
                "  else\n"
                "    unset ZDOTDIR\n"
                "  fi\n"
                "fi\n"
                "unset AV_RC_ZDOTDIR AV_ORIG_ZDOTDIR AV_ORIG_ZDOTDIR_SET AV_POST_ZSHENV_ZDOTDIR AV_POST_ZSHENV_ZDOTDIR_SET\n"
                'if [ "${AGENTIC_VENV_NO_USER_RC:-0}" != "1" ]; then\n'
                '  _av_uzd="${ZDOTDIR:-$HOME}"\n'
                '  if [ -f "${_av_uzd}/.zshrc" ]; then\n'
                '    . "${_av_uzd}/.zshrc"\n'
                "  fi\n"
                "  unset _av_uzd\n"
                "fi\n"
                + _render_posix_activation_snippet(
                    shim_dir=shim_dir,
                    venv_name=meta.name,
                    venv_dir=venv_dir,
                    include_prompt=True,
                    prompt_var="PROMPT",
                    default_prompt="%# ",
                    allow_hyphen_func=True,
                )
            )
            atomic_write_0600(zshenv_path, zshenv_body)
            atomic_write_0600(zshrc_path, zshrc_body)

            if command is not None:
                argv = [shell_bin, "-c", f". {shlex.quote(str(zshrc_path))}\n{command}"]
            else:
                argv = [shell_bin]

        elif shell_kind == "bash":
            orig_bash_env_set = "1" if "BASH_ENV" in child_env else "0"
            orig_bash_env = child_env.get("BASH_ENV", "")
            child_env["AV_ORIG_BASH_ENV_SET"] = orig_bash_env_set
            child_env["AV_ORIG_BASH_ENV"] = orig_bash_env
            bashrc_path = rc_dir / "bashrc"
            bashrc_body = (
                'if [ "${AV_ORIG_BASH_ENV_SET:-0}" = "1" ]; then\n'
                '  export BASH_ENV="$AV_ORIG_BASH_ENV"\n'
                "else\n"
                "  unset BASH_ENV\n"
                "fi\n"
                "unset AV_ORIG_BASH_ENV AV_ORIG_BASH_ENV_SET\n"
                'if [ "${AGENTIC_VENV_NO_USER_RC:-0}" != "1" ] && [ -f "$HOME/.bashrc" ]; then\n'
                '  . "$HOME/.bashrc"\n'
                "fi\n"
                + _render_posix_activation_snippet(
                    shim_dir=shim_dir,
                    venv_name=meta.name,
                    venv_dir=venv_dir,
                    include_prompt=True,
                    prompt_var="PS1",
                    default_prompt="\\$ ",
                    allow_hyphen_func=True,
                )
            )
            atomic_write_0600(bashrc_path, bashrc_body)

            if command is not None:
                child_env.pop("BASH_ENV", None)
                argv = [shell_bin, "-c", f". {shlex.quote(str(bashrc_path))}\n{command}"]
            else:
                child_env["BASH_ENV"] = str(bashrc_path)
                argv = [shell_bin, "--rcfile", str(bashrc_path)]

        else:
            orig_env_set = "1" if "ENV" in child_env else "0"
            orig_env = child_env.get("ENV", "")
            child_env["AV_ORIG_ENV_SET"] = orig_env_set
            child_env["AV_ORIG_ENV"] = orig_env
            shrc_path = rc_dir / "shrc"
            shrc_body = (
                'if [ "${AV_ORIG_ENV_SET:-0}" = "1" ]; then\n'
                '  export ENV="$AV_ORIG_ENV"\n'
                "else\n"
                "  unset ENV\n"
                "fi\n"
                'if [ "${AGENTIC_VENV_NO_USER_RC:-0}" != "1" ] && [ -n "${AV_ORIG_ENV:-}" ] && [ -f "$AV_ORIG_ENV" ]; then\n'
                '  . "$AV_ORIG_ENV"\n'
                "fi\n"
                "unset AV_ORIG_ENV AV_ORIG_ENV_SET\n"
                + _render_posix_activation_snippet(
                    shim_dir=shim_dir,
                    venv_name=meta.name,
                    venv_dir=venv_dir,
                    include_prompt=True,
                    prompt_var="PS1",
                    default_prompt="$ ",
                )
            )
            atomic_write_0600(shrc_path, shrc_body)
            cur_ps1 = child_env.get("PS1", "$ ")
            if not cur_ps1.startswith(f"({meta.name}) "):
                child_env["PS1"] = f"({meta.name}) {cur_ps1}"

            if command is not None:
                child_env.pop("ENV", None)
                argv = [shell_bin, "-c", f". {shlex.quote(str(shrc_path))}\n{command}"]
            else:
                child_env["ENV"] = str(shrc_path)
                argv = [shell_bin]

        proc = subprocess.run(argv, cwd=launch_cwd, env=child_env, check=False)
        return int(proc.returncode)
    finally:
        shutil.rmtree(rc_dir, ignore_errors=True)
        if venv_dir.is_dir() and (venv_dir / "venv.json").is_file():
            store.sync_from_live_venv(venv_dir)


def run_ephemeral(
    source: str | None = None,
    from_ref: str | None = None,
    vendor: VendorId | None = None,
    workdir: str | Path | None = None,
    scope: ScopeMode | None = None,
    include_user: set[str] | None = None,
    include_parts: set[str] | None = None,
    headless_prompt: str | None = None,
    extra_args: list[str] | None = None,
    strict_isolation: bool = False,
    on_unmapped: Literal["ask", "skip", "fail"] = "skip",
    install_missing: Literal["ask", "auto", "skip"] = "skip",
    clone_into: Path | None = None,
    store: VenvStore | None = None,
    runner_fn: Callable[..., int] | None = None,
    out_info: dict[str, Any] | None = None,
) -> int:
    """Execute a one-shot ephemeral venv in `/tmp` with zero persisted venvs and zero workdir changes."""
    if source is not None and from_ref is not None:
        raise AgenticVenvError(
            "ERR_CONFLICTING_SOURCES",
            "Pass either positional source or --from, not both.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    if vendor is not None and vendor not in _VALID_VENDORS:
        raise AgenticVenvError(
            "ERR_INVALID_VENDOR",
            f"Invalid vendor '{vendor}'.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    if source is not None and not source.strip():
        raise AgenticVenvError(
            "ERR_SOURCE_NOT_FOUND",
            "Run source must not be empty.",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    if from_ref is not None and not from_ref.strip():
        raise AgenticVenvError(
            "ERR_SOURCE_NOT_FOUND",
            "--from source must not be empty.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    real_store = store if store is not None else VenvStore()

    # Fail closed if bare persisted venv name or venv directory is passed positionally (`agentic-venv run <venv>`)
    if source is not None:
        src_trimmed = source.strip()
        src_path = Path(src_trimmed).expanduser()
        is_positional_venv = _is_bare_persisted_venv_name(src_trimmed, real_store.envs_dir) or (
            src_path.is_dir() and (src_path / "venv.json").is_file()
        )
        if is_positional_venv:
            raise AgenticVenvError(
                "ERR_PERSISTED_VENV_IN_RUN",
                f"'{src_trimmed}' is a persisted venv. Run 'agentic-venv activate {src_trimmed}' to enter it, "
                f"'agentic-venv run --from {src_trimmed}' to run an ephemeral throwaway copy, "
                f"or './{src_trimmed}' if you meant the local directory.",
                ExitCode.PREFLIGHT_BLOCKED,
            )
        if not src_path.exists():
            raise AgenticVenvError(
                "ERR_SOURCE_NOT_FOUND",
                f"Source '{src_trimmed}' does not exist.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

    eff_wd_str = str(Path(workdir).expanduser()) if workdir is not None else None
    clone_str = str(Path(clone_into).expanduser()) if clone_into is not None else None

    temp_root = Path(tempfile.mkdtemp(prefix="av-ephemeral-"))
    os.chmod(temp_root, 0o700)
    try:
        temp_store = VenvStore(home=temp_root / "home")
        eff_ref = from_ref.strip() if from_ref is not None else (source.strip() if source is not None else None)

        # Case 1: `--from <persisted_venv>` (or `-p` venv directory containing `venv.json`)
        is_persisted_venv_ref = False
        if from_ref is not None and eff_ref:
            ref_p = Path(eff_ref).expanduser()
            if _is_bare_persisted_venv_name(eff_ref, real_store.envs_dir) or (
                ref_p.is_dir() and (ref_p / "venv.json").is_file()
            ):
                is_persisted_venv_ref = True

        if is_persisted_venv_ref and eff_ref is not None:
            src_venv_dir, src_meta = real_store.load_venv(eff_ref)
            target_vendor: VendorId = vendor if vendor is not None else src_meta.vendor
            seed_avenv = temp_root / "seed.avenv"
            exp_parts: set[str] | None = (
                set(ALL_PARTS - {"worktree"}) if (clone_into is None and include_parts is None) else include_parts
            )
            real_store.export_venv(
                src_venv_dir,
                seed_avenv,
                mode="both",
                include_parts=exp_parts,
                redact=False,
            )
            import_avenv(
                store=temp_store,
                avenv_path=seed_avenv,
                name="ephemeral",
                to_vendor=target_vendor,
                workdir=eff_wd_str or src_meta.workdir_realpath,
                clone_into=clone_str,
                include_parts=include_parts,
                on_unmapped=on_unmapped,
                install_missing=install_missing,
                skip_git_unpack=(clone_into is None),
            )
        elif eff_ref is not None and Path(eff_ref).expanduser().is_file():
            # Case 2: `.avenv` archive file (positional or `--from`)
            avenv_path = Path(eff_ref).expanduser()
            if vendor is not None:
                target_vendor = vendor
            else:
                peek_loaded = read_avenv_archive(avenv_path, ensure_dir_0700(temp_root / "peek"))
                target_vendor = peek_loaded.manifest.source_vendor
            import_avenv(
                store=temp_store,
                avenv_path=avenv_path,
                name="ephemeral",
                to_vendor=target_vendor,
                workdir=eff_wd_str,
                clone_into=clone_str,
                include_parts=include_parts,
                on_unmapped=on_unmapped,
                install_missing=install_missing,
                skip_git_unpack=(clone_into is None),
            )
        else:
            # Case 3: directory path or clean-room `None`
            dir_src: str | None = None
            if eff_ref is not None:
                ref_path = Path(eff_ref).expanduser()
                if not ref_path.exists():
                    raise AgenticVenvError(
                        "ERR_SOURCE_NOT_FOUND",
                        f"Source '{eff_ref}' not found.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                dir_src = str(ref_path)

            if vendor is None:
                raise AgenticVenvError(
                    "ERR_MISSING_VENDOR",
                    "Ephemeral 'run' without a .avenv or venv source requires --vendor (claude, codex, or agy).",
                    ExitCode.PREFLIGHT_BLOCKED,
                )
            target_vendor = vendor

            if scope is not None:
                scope_eff: ScopeMode = scope
            elif dir_src is not None:
                scope_eff = "both" if include_user else "project"
            else:
                scope_eff = "user" if include_user else "empty"

            temp_store.create_venv(
                name="ephemeral",
                vendor=target_vendor,
                workdir=eff_wd_str or clone_str,
                from_dir=dir_src,
                scope=scope_eff,
                include_user_parts=include_user,
                parts=include_parts,
            )

        if out_info is not None:
            out_info["vendor"] = target_vendor

        return temp_store.run_venv(
            "ephemeral",
            headless_prompt=headless_prompt,
            extra_args=extra_args,
            strict_isolation=strict_isolation,
            runner_fn=runner_fn,
        )
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def shim_cli_entry(argv: list[str] | None = None) -> int:
    """CLI entrypoint shared by `python -m agentic_venv.shell_activate` and `agentic-venv _shim-exec`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "_shim-exec":
        args = args[1:]
    if len(args) < 2:
        sys.stderr.write("[ERR_INVALID_ARGUMENTS] Usage: _shim-exec <venv_dir> <vendor> [args...]\n")
        return int(ExitCode.PREFLIGHT_BLOCKED)

    venv_dir = Path(args[0])
    vendor = cast(VendorId, args[1])
    user_argv = args[2:]
    try:
        return shim_exec_vendor(venv_dir, vendor, user_argv)
    except AgenticVenvError as exc:
        sys.stderr.write(f"[{exc.code}] {exc.message}\n")
        return int(exc.exit_code)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[ERR_INTERNAL_ERROR] {exc}\n")
        return int(ExitCode.INTERNAL_ERROR)


if __name__ == "__main__":
    raise SystemExit(shim_cli_entry())
