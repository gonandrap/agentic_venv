"""TDD test suite for Task 2: Conda-style `activate` subshell, recursion-safe shims, & ephemeral `run`."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import typing
from pathlib import Path
from typing import Any

import pytest

from conftest import git_run
from agentic_venv.cli import main
from agentic_venv.models import (
    AgenticVenvError,
    EnvironmentBundle,
    ExitCode,
    GitRoots,
    IRAssistantStep,
    IRTurn,
    RuleItem,
    SessionIR,
)
from agentic_venv.selectors import ALL_PARTS
from agentic_venv.shell_activate import (
    activate_venv,
    clean_shim_from_path,
    prepare_activation_shims,
    run_ephemeral,
    shim_exec_vendor,
)
from agentic_venv.utils.paths import canonical_path, encode_claude_project_slug
from agentic_venv.venv_store import VenvStore


def _tree_digest(root: Path) -> dict[str, str]:
    """Snapshot relative path -> sha256 across a directory tree to prove zero mutations."""
    if not os.path.lexists(root):
        return {}
    if root.is_file() or os.path.islink(root):
        raw = os.readlink(root).encode("utf-8") if os.path.islink(root) else root.read_bytes()
        return {".": hashlib.sha256(raw).hexdigest()}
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


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_run(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8")
    git_run(repo_dir, "add", ".")
    git_run(repo_dir, "commit", "-m", "initial commit")
    return Path(canonical_path(repo_dir))


def _make_roots(path: Path, is_git: bool = True) -> GitRoots:
    real = canonical_path(path)
    return GitRoots(
        is_git=is_git,
        git_dir=f"{real}/.git" if is_git else None,
        common_dir=f"{real}/.git" if is_git else None,
        worktree_root=real,
        main_checkout_root=real,
        common_repo_id_path=real,
        case_kind="standard_or_linked" if is_git else "non_git",
    )


def _list_ephemeral_temp_dirs() -> set[Path]:
    tmp_base = Path(tempfile.gettempdir())
    return {p for p in tmp_base.glob("av-ephemeral-*")}


def test_public_type_hints_resolve() -> None:
    for fn in (
        prepare_activation_shims,
        clean_shim_from_path,
        shim_exec_vendor,
        activate_venv,
        run_ephemeral,
    ):
        assert "return" in typing.get_type_hints(fn)


def test_activate_zsh_and_bash_subshell_prompt_env_and_deactivate(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del hermetic_env
    repo = _init_git_repo(tmp_path / "subshell_repo")
    other_cwd = tmp_path / "caller_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    store = VenvStore(home=tmp_path / "av_store")
    venv_dir, _ = store.create_venv("my-claude", vendor="claude", workdir=str(repo))
    pre_repo_digest = _tree_digest(repo)

    for sh_name in ("zsh", "bash", "/bin/sh"):
        if shutil.which(sh_name) is None and not Path(sh_name).is_file():
            continue
        out_file = tmp_path / f"probe_{Path(sh_name).name}.txt"
        prompt_expr = "$PROMPT" if Path(sh_name).name == "zsh" else "$PS1"
        cmd = (
            f'printf "%s\\n%s\\n%s\\n%s\\n%s\\n" '
            f'"$AGENTIC_VENV" "$AGENTIC_VENV_DIR" "$(command -v claude)" "$(pwd)" "{prompt_expr}" '
            f'> "{out_file}"; '
            f"deactivate; exit 99"
        )
        rc = activate_venv(store, "my-claude", shell=sh_name, command=cmd)
        assert rc == 0, f"Expected exit 0 from deactivate in {sh_name}, got {rc}"

        lines = out_file.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "my-claude"
        assert canonical_path(lines[1]) == canonical_path(venv_dir)
        assert canonical_path(lines[2]) == canonical_path(venv_dir / "bin" / "claude")
        assert canonical_path(lines[3]) == canonical_path(repo)
        assert lines[4].startswith("(my-claude) ")

    # Verify no_cd=True preserves caller's current directory
    nocd_out = tmp_path / "nocd_pwd.txt"
    rc_nocd = activate_venv(
        store,
        "my-claude",
        shell="zsh",
        command=f'pwd > "{nocd_out}" && deactivate',
        no_cd=True,
    )
    assert rc_nocd == 0
    assert canonical_path(nocd_out.read_text(encoding="utf-8").strip()) == canonical_path(other_cwd)

    # Verify command=None interactive/piped subshell execution for both zsh and bash
    for sh_name in ("zsh", "bash"):
        if shutil.which(sh_name) is None:
            continue
        pipe_out = tmp_path / f"piped_{sh_name}.txt"
        helper_py = (
            "import sys; from pathlib import Path; "
            "from agentic_venv.venv_store import VenvStore; "
            "from agentic_venv.shell_activate import activate_venv; "
            f"store = VenvStore(home=Path({str(tmp_path / 'av_store')!r})); "
            f"sys.exit(activate_venv(store, 'my-claude', shell={sh_name!r}, command=None))"
        )
        piped_proc = subprocess.run(
            [sys.executable, "-c", helper_py],
            input=f'printf "%s|%s\\n" "$AGENTIC_VENV" "$(command -v claude)" > "{pipe_out}"\ndeactivate\nexit 77\n',
            text=True,
            capture_output=True,
            check=False,
        )
        assert piped_proc.returncode == 0
        p_val, p_bin = pipe_out.read_text(encoding="utf-8").strip().split("|", 1)
        assert p_val == "my-claude"
        assert canonical_path(p_bin) == canonical_path(venv_dir / "bin" / "claude")

    # Verify invoking <venv_dir>/bin/deactivate directly as external process fails closed with Exit 2
    ext_deact = subprocess.run(
        [str(venv_dir / "bin" / "deactivate")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ext_deact.returncode == int(ExitCode.PREFLIGHT_BLOCKED)
    assert "deactivate" in ext_deact.stderr

    # Zero mutations to repo
    assert _tree_digest(repo) == pre_repo_digest


def test_activate_survives_user_rc_overwriting_path(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = hermetic_env["home"]
    monkeypatch.delenv("AGENTIC_VENV_NO_USER_RC", raising=False)
    monkeypatch.delenv("ZDOTDIR", raising=False)

    # User startup files aggressively overwrite PATH, wiping out any pre-rc PATH prepends!
    (home / ".zshenv").write_text(
        'export USER_ZSHENV_RAN=1\nexport PATH="/usr/sbin:/sbin"\n',
        encoding="utf-8",
    )
    (home / ".zshrc").write_text(
        'export USER_ZSHRC_RAN=1\nexport PATH="/usr/bin:/bin"\nPROMPT="custom%% "\n',
        encoding="utf-8",
    )
    (home / ".bashrc").write_text(
        'export USER_BASHRC_RAN=1\nexport PATH="/usr/bin:/bin"\nPS1="custom\\$ "\n',
        encoding="utf-8",
    )

    repo = _init_git_repo(tmp_path / "rc_repo")
    store = VenvStore(home=tmp_path / "rc_store")
    venv_dir, _ = store.create_venv("rc-codex", vendor="codex", workdir=str(repo))

    pre_rc_dirs = set(Path(tempfile.gettempdir()).glob("av-rc-*"))

    # 1. zsh: both .zshenv and .zshrc run AND <venv_dir>/bin/codex still wins `command -v codex` & `which codex`!
    zsh_out = tmp_path / "zsh_rc_probe.txt"
    rc_zsh = activate_venv(
        store,
        "rc-codex",
        shell="zsh",
        command=(
            f'printf "%s\\n%s\\n%s\\n%s\\n%s\\n" '
            f'"${{USER_ZSHENV_RAN:-0}}" "${{USER_ZSHRC_RAN:-0}}" "$(which codex)" "${{ZDOTDIR:-UNSET}}" "$PROMPT" '
            f'> "{zsh_out}" && deactivate'
        ),
    )
    assert rc_zsh == 0
    z_lines = zsh_out.read_text(encoding="utf-8").splitlines()
    assert z_lines[0] == "1"
    assert z_lines[1] == "1"
    assert canonical_path(z_lines[2]) == canonical_path(venv_dir / "bin" / "codex")
    assert z_lines[3] == "UNSET"
    assert z_lines[4] == "(rc-codex) custom%% "

    # 2. bash: .bashrc runs AND <venv_dir>/bin/codex still wins `which codex`!
    bash_out = tmp_path / "bash_rc_probe.txt"
    rc_bash = activate_venv(
        store,
        "rc-codex",
        shell="bash",
        command=(
            f'printf "%s\\n%s\\n%s\\n" '
            f'"${{USER_BASHRC_RAN:-0}}" "$(which codex)" "$PS1" '
            f'> "{bash_out}" && deactivate'
        ),
    )
    assert rc_bash == 0
    b_lines = bash_out.read_text(encoding="utf-8").splitlines()
    assert b_lines[0] == "1"
    assert canonical_path(b_lines[1]) == canonical_path(venv_dir / "bin" / "codex")
    assert b_lines[2].startswith("(rc-codex) ")

    # 3. AGENTIC_VENV_NO_USER_RC=1 skips user rc files while keeping shim active
    monkeypatch.setenv("AGENTIC_VENV_NO_USER_RC", "1")
    norc_out = tmp_path / "norc_probe.txt"
    assert (
        activate_venv(
            store,
            "rc-codex",
            shell="zsh",
            command=f'printf "%s\\n%s\\n" "${{USER_ZSHRC_RAN:-0}}" "$(which codex)" > "{norc_out}"',
        )
        == 0
    )
    nr_lines = norc_out.read_text(encoding="utf-8").splitlines()
    assert nr_lines[0] == "0"
    assert canonical_path(nr_lines[1]) == canonical_path(venv_dir / "bin" / "codex")

    # Temporary av-rc-* directories are cleaned up
    post_rc_dirs = set(Path(tempfile.gettempdir()).glob("av-rc-*"))
    assert post_rc_dirs - pre_rc_dirs == set()


def test_activate_preserves_preset_zdotdir_xdg_zshenv_and_bash_env(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = hermetic_env["home"]
    monkeypatch.delenv("AGENTIC_VENV_NO_USER_RC", raising=False)

    repo = _init_git_repo(tmp_path / "xdg_repo")
    store = VenvStore(home=tmp_path / "xdg_store")
    venv_dir, _ = store.create_venv("xdg-codex", vendor="codex", workdir=str(repo))

    # 1. Pre-set ZDOTDIR in `-c` (`command`) mode: sources $ZDOTDIR/.zshenv + $ZDOTDIR/.zshrc and keeps $ZDOTDIR!
    custom_zdot = tmp_path / "custom_zdot"
    custom_zdot.mkdir(parents=True)
    (custom_zdot / ".zshenv").write_text('export CUSTOM_ZSHENV_RAN=1\nexport PATH="/usr/sbin:/sbin"\n', encoding="utf-8")
    (custom_zdot / ".zshrc").write_text('export CUSTOM_ZSHRC_RAN=1\nexport PATH="/usr/bin:/bin"\n', encoding="utf-8")
    monkeypatch.setenv("ZDOTDIR", str(custom_zdot))

    zdot_out = tmp_path / "preset_zdot_out.txt"
    rc_zdot = activate_venv(
        store,
        "xdg-codex",
        shell="zsh",
        command=(
            f'printf "%s\\n%s\\n%s\\n%s\\n%s\\n" '
            f'"${{ZDOTDIR:-UNSET}}" "${{CUSTOM_ZSHENV_RAN:-0}}" "${{CUSTOM_ZSHRC_RAN:-0}}" '
            f'"$(which codex)" "${{AV_ORIG_ZDOTDIR:-CLEAN}}${{AV_RC_ZDOTDIR:-}}" '
            f'> "{zdot_out}" && deactivate'
        ),
    )
    assert rc_zdot == 0
    zd_lines = zdot_out.read_text(encoding="utf-8").splitlines()
    assert canonical_path(zd_lines[0]) == canonical_path(custom_zdot)
    assert zd_lines[1] == "1"
    assert zd_lines[2] == "1"
    assert canonical_path(zd_lines[3]) == canonical_path(venv_dir / "bin" / "codex")
    assert zd_lines[4] == "CLEAN"

    # 2. XDG `.zshenv` exporting ZDOTDIR="$HOME/.config/zsh" (both `-c` mode and interactive `zsh -i`)
    monkeypatch.delenv("ZDOTDIR", raising=False)
    xdg_zsh = home / ".config" / "zsh"
    xdg_zsh.mkdir(parents=True)
    (home / ".zshenv").write_text(f'export ZDOTDIR="{xdg_zsh}"\n', encoding="utf-8")
    (xdg_zsh / ".zshrc").write_text('export XDG_ZSHRC_RAN=1\nexport PATH="/usr/bin:/bin"\n', encoding="utf-8")

    xdg_out = tmp_path / "xdg_c_out.txt"
    rc_xdg = activate_venv(
        store,
        "xdg-codex",
        shell="zsh",
        command=(
            f'printf "%s\\n%s\\n%s\\n" '
            f'"${{ZDOTDIR:-UNSET}}" "${{XDG_ZSHRC_RAN:-0}}" "$(which codex)" '
            f'> "{xdg_out}" && deactivate'
        ),
    )
    assert rc_xdg == 0
    xdg_lines = xdg_out.read_text(encoding="utf-8").splitlines()
    assert canonical_path(xdg_lines[0]) == canonical_path(xdg_zsh)
    assert xdg_lines[1] == "1"
    assert canonical_path(xdg_lines[2]) == canonical_path(venv_dir / "bin" / "codex")

    # Also verify interactive `zsh -i` with XDG `.zshenv` (detached session + `-s` so zsh reads piped stdin, not /dev/tty)
    xdg_int_out = tmp_path / "xdg_interactive_out.txt"
    helper_zsh_i = (
        "import shutil, subprocess, sys; from pathlib import Path; "
        "from agentic_venv.venv_store import VenvStore; "
        "from agentic_venv.shell_activate import activate_venv; "
        "orig_run = subprocess.run; "
        "subprocess.run = lambda argv, **kw: orig_run([argv[0], '-i', '-s', '+Z', *argv[1:]], **kw); "
        f"store = VenvStore(home=Path({str(tmp_path / 'xdg_store')!r})); "
        "sys.exit(activate_venv(store, 'xdg-codex', shell='zsh', command=None))"
    )
    int_proc = subprocess.run(
        [sys.executable, "-c", helper_zsh_i],
        input=(
            f'printf "%s\\n%s\\n%s\\n" "${{ZDOTDIR:-UNSET}}" "${{XDG_ZSHRC_RAN:-0}}" "$(which codex)" '
            f'> "{xdg_int_out}"\ndeactivate\nexit 88\n'
        ),
        text=True,
        capture_output=True,
        start_new_session=True,
        check=False,
    )
    assert int_proc.returncode == 0
    xi_lines = xdg_int_out.read_text(encoding="utf-8").splitlines()
    assert canonical_path(xi_lines[0]) == canonical_path(xdg_zsh)
    assert xi_lines[1] == "1"
    assert canonical_path(xi_lines[2]) == canonical_path(venv_dir / "bin" / "codex")

    # 3. Pre-set BASH_ENV in `-c` (`command`) mode: NOT auto-sourced pre-rc, AND restored inside command!
    bash_env_cnt = tmp_path / "bash_env_autosourced.txt"
    caller_bash_env = tmp_path / "caller_bashenv.sh"
    caller_bash_env.write_text(f'echo ran >> "{bash_env_cnt}"\nexport PATH="/sbin"\n', encoding="utf-8")
    (home / ".bashrc").write_text('export HOME_BASHRC_RAN=1\nexport PATH="/usr/bin:/bin"\n', encoding="utf-8")
    monkeypatch.setenv("BASH_ENV", str(caller_bash_env))

    benv_out = tmp_path / "preset_bashenv_out.txt"
    rc_benv = activate_venv(
        store,
        "xdg-codex",
        shell="bash",
        command=(
            f'printf "%s\\n%s\\n%s\\n%s\\n" '
            f'"${{BASH_ENV:-UNSET}}" "${{HOME_BASHRC_RAN:-0}}" "$(which codex)" '
            f'"${{AV_ORIG_BASH_ENV:-CLEAN}}${{AV_ORIG_BASH_ENV_SET:-}}" '
            f'> "{benv_out}" && deactivate'
        ),
    )
    assert rc_benv == 0
    assert not bash_env_cnt.exists(), "Caller BASH_ENV should not be auto-sourced pre-rc in -c mode"
    be_lines = benv_out.read_text(encoding="utf-8").splitlines()
    assert canonical_path(be_lines[0]) == canonical_path(caller_bash_env)
    assert be_lines[1] == "1"
    assert canonical_path(be_lines[2]) == canonical_path(venv_dir / "bin" / "codex")
    assert be_lines[3] == "CLEAN"


def test_shim_exec_prevents_infinite_recursion_and_syncs_turns(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_bin = hermetic_env["mock_bin"]
    claude_dir = hermetic_env["claude_dir"]
    (claude_dir / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"tok"}}', encoding="utf-8")

    repo = _init_git_repo(tmp_path / "shim_repo")
    store = VenvStore(home=tmp_path / "shim_store")
    venv_dir, _ = store.create_venv("live-cl", vendor="claude", workdir=str(repo))
    pre_repo_digest = _tree_digest(repo)

    # Unit-check clean_shim_from_path with both symlink/raw and canonical representations
    shim_dir = prepare_activation_shims(venv_dir, "claude")
    symlink_alias = tmp_path / "shim_link"
    os.symlink(shim_dir, symlink_alias)
    dirty_path = os.pathsep.join([str(symlink_alias), str(shim_dir), str(mock_bin), "/usr/bin"])
    cleaned = clean_shim_from_path(dirty_path, shim_dir)
    assert cleaned.split(os.pathsep) == [str(mock_bin), "/usr/bin"]

    # Replace mock_bin/claude with a Python fake host CLI that records invocations and writes a live Claude turn
    count_file = tmp_path / "claude_invocations.txt"
    seen_env_file = tmp_path / "claude_seen_env.json"
    slug = encode_claude_project_slug(canonical_path(repo))

    fake_claude_py = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"cnt_p = pathlib.Path({str(count_file)!r})\n"
        "n = int(cnt_p.read_text()) + 1 if cnt_p.exists() else 1\n"
        "cnt_p.write_text(str(n))\n"
        'if "--version" in sys.argv or "-v" in sys.argv:\n'
        '    print("2.1.346 (Claude Code)")\n'
        "    sys.exit(0)\n"
        "if n > 3:\n"
        '    sys.stderr.write("INFINITE RECURSION DETECTED\\n")\n'
        "    sys.exit(99)\n"
        f"pathlib.Path({str(seen_env_file)!r}).write_text(json.dumps({{'PATH': os.environ.get('PATH', ''), 'CLAUDE_CONFIG_DIR': os.environ.get('CLAUDE_CONFIG_DIR', ''), 'argv': sys.argv}}))\n"
        "sid = None\n"
        'for flag in ("--session-id", "--resume"):\n'
        "    if flag in sys.argv:\n"
        "        sid = sys.argv[sys.argv.index(flag) + 1]\n"
        "        break\n"
        "prompt_txt = 'default prompt'\n"
        "if '-p' in sys.argv:\n"
        "    prompt_txt = sys.argv[sys.argv.index('-p') + 1]\n"
        "cfg = pathlib.Path(os.environ['CLAUDE_CONFIG_DIR'])\n"
        f"proj = cfg / 'projects' / {slug!r}\n"
        "proj.mkdir(parents=True, exist_ok=True)\n"
        "ledger = proj / f'{sid}.jsonl'\n"
        "u_uid = '11111111-2222-4333-8444-555555555555'\n"
        "a_uid = '66666666-7777-4888-9999-aaaaaaaaaaaa'\n"
        "recs = [\n"
        "    {'parentUuid': None, 'isSidechain': False, 'userType': 'external', 'cwd': os.getcwd(), 'sessionId': sid, 'version': '2.1.346', 'type': 'user', 'message': {'role': 'user', 'content': prompt_txt}, 'uuid': u_uid, 'timestamp': '2026-12-13T12:00:00Z'},\n"
        "    {'parentUuid': u_uid, 'isSidechain': False, 'userType': 'external', 'cwd': os.getcwd(), 'sessionId': sid, 'version': '2.1.346', 'type': 'assistant', 'message': {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': 'claude-sonnet-4-6', 'content': [{'type': 'text', 'text': 'Subshell reply ok'}], 'stop_reason': 'end_turn'}, 'uuid': a_uid, 'timestamp': '2026-12-13T12:00:02Z'},\n"
        "]\n"
        "with ledger.open('a', encoding='utf-8') as fh:\n"
        "    for r in recs:\n"
        "        fh.write(json.dumps(r) + '\\n')\n"
        "sys.exit(0)\n"
    )
    fake_cl_path = mock_bin / "claude"
    fake_cl_path.write_text(fake_claude_py, encoding="utf-8")
    fake_cl_path.chmod(stat.S_IRWXU)

    # Put shim_dir AT THE FRONT of parent PATH too, then run `claude -p "hello subshell"` inside activate_venv!
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    rc = activate_venv(
        store,
        "live-cl",
        shell="zsh",
        command='claude -p "hello subshell" && deactivate',
    )
    assert rc == 0
    assert count_file.read_text(encoding="utf-8") == "1"

    seen = json.loads(seen_env_file.read_text(encoding="utf-8"))
    assert canonical_path(seen["CLAUDE_CONFIG_DIR"]) == canonical_path(venv_dir / "vendor_home" / "claude")
    assert all(
        canonical_path(p) != canonical_path(shim_dir)
        for p in seen["PATH"].split(os.pathsep)
        if p and os.path.exists(p)
    )

    _, updated_meta = store.load_venv("live-cl")
    assert updated_meta.synced_turn_count == 1
    c_ir = SessionIR.model_validate_json((venv_dir / "ir" / "content_ir.json").read_text(encoding="utf-8"))
    assert [t.user_text for t in c_ir.turns] == ["hello subshell"]
    assert _tree_digest(repo) == pre_repo_digest

    # Missing host binary -> ExitCode.PREFLIGHT_BLOCKED (2) both programmatically and via CLI shim
    fake_cl_path.unlink()
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    with pytest.raises(AgenticVenvError) as exc_info:
        shim_exec_vendor(venv_dir, "claude", ["-p", "hi"], store=store)
    assert exc_info.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert "claude" in exc_info.value.message

    rc_missing = activate_venv(store, "live-cl", shell="sh", command='claude -p "hi"')
    assert rc_missing == int(ExitCode.PREFLIGHT_BLOCKED)


def test_activate_blocks_nested_activation_by_default(
    hermetic_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del hermetic_env
    repo = _init_git_repo(tmp_path / "nested_repo")
    store = VenvStore(home=tmp_path / "nested_store")
    store.create_venv("inner-env", vendor="codex", workdir=str(repo))

    # Missing venv fails closed with ExitCode.PREFLIGHT_BLOCKED (2)
    with pytest.raises(AgenticVenvError) as missing_exc:
        activate_venv(store, "does-not-exist", shell="sh", command="true")
    assert missing_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # Nested activation blocked by default when AGENTIC_VENV is already set
    monkeypatch.setenv("AGENTIC_VENV", "outer-env")
    with pytest.raises(AgenticVenvError) as nested_exc:
        activate_venv(store, "inner-env", shell="sh", command="true")
    assert nested_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert "outer-env" in nested_exc.value.message

    # Allowed when allow_nested=True
    rc = activate_venv(
        store,
        "inner-env",
        shell="sh",
        command='test "$AGENTIC_VENV" = "inner-env"',
        allow_nested=True,
    )
    assert rc == 0


def test_run_ephemeral_from_avenv_and_dir_leaves_zero_list_and_zero_workdir_changes(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    # 1. Build a dirty source repo + persisted venv in an auxiliary builder store to export a rich `.avenv`
    dirty_src_repo = _init_git_repo(tmp_path / "dirty_src_repo")
    (dirty_src_repo / "README.md").write_text("# DIRTY MODIFIED README\n", encoding="utf-8")
    (dirty_src_repo / "untracked_secret_note.txt").write_text("dirty untracked file\n", encoding="utf-8")

    builder_store = VenvStore(home=tmp_path / "builder_store")
    seed_h = EnvironmentBundle(
        source_vendor="claude",
        source_session_id="00000000-0000-4000-8000-000000000011",
        src_roots=_make_roots(dirty_src_repo),
        rules=[
            RuleItem(
                logical_name="ephemeral-rule.md",
                source_abs_path=str(dirty_src_repo / ".claude" / "rules" / "ephemeral-rule.md"),
                body_markdown="Always uphold zero disk mutations in ephemeral mode.",
                sha256="a" * 64,
                trigger="always_on",
                source_scope="modular",
            )
        ],
    )
    seed_c = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.346",
        session_id="00000000-0000-4000-8000-000000000011",
        source_cwd_realpath=str(dirty_src_repo),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-13T10:00:00Z",
                user_kind="human",
                user_text="Seeded snapshot question",
                steps=[IRAssistantStep(text="Seeded snapshot answer")],
            )
        ],
    )
    builder_store.create_venv(
        "seed-src",
        vendor="claude",
        workdir=str(dirty_src_repo),
        seed_harness=seed_h,
        seed_content=seed_c,
    )
    avenv_file = tmp_path / "rich_dirty.avenv"
    builder_store.export_venv("seed-src", avenv_file, mode="both", redact=False)

    # 2. Prepare a pristine target repo and an empty user VenvStore
    clean_repo = _init_git_repo(tmp_path / "clean_target_repo")
    clean_pre_digest = _tree_digest(clean_repo)
    user_store = VenvStore(home=tmp_path / "user_store")
    pre_ephemeral_dirs = _list_ephemeral_temp_dirs()

    seen_avenv_run: dict[str, Any] = {}

    def _codex_ephemeral_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        cx_home = Path(env["CODEX_HOME"])
        seen_avenv_run["argv"] = list(argv)
        seen_avenv_run["cwd"] = cwd
        seen_avenv_run["codex_home"] = str(cx_home)
        seen_avenv_run["agents_md"] = (cx_home / "AGENTS.md").read_text(encoding="utf-8")
        seen_avenv_run["rollouts"] = list((cx_home / "sessions").rglob("*.jsonl"))
        # Assert 0% disk change in clean_repo DURING execution too!
        assert _tree_digest(clean_repo) == clean_pre_digest
        return 0

    rc1 = run_ephemeral(
        source=str(avenv_file),
        vendor="codex",
        workdir=clean_repo,
        headless_prompt="continue task",
        store=user_store,
        runner_fn=_codex_ephemeral_runner,
    )
    assert rc1 == 0
    assert "Always uphold zero disk mutations in ephemeral mode." in seen_avenv_run["agents_md"]
    assert len(seen_avenv_run["rollouts"]) == 1
    assert canonical_path(seen_avenv_run["cwd"]) == canonical_path(clean_repo)
    assert user_store.list_venvs() == []
    assert _tree_digest(clean_repo) == clean_pre_digest
    assert not (clean_repo / "untracked_secret_note.txt").exists()
    assert not Path(seen_avenv_run["codex_home"]).exists()
    assert _list_ephemeral_temp_dirs() - pre_ephemeral_dirs == set()

    # 3. Verify --clone-into unpacks git state ONLY into the new clone directory while still leaving list_venvs() == []
    clone_dst = tmp_path / "explicit_clone"
    rc_clone = run_ephemeral(
        source=str(avenv_file),
         clone_into=clone_dst,
        store=user_store,
        runner_fn=lambda argv, cwd, env: 0,
    )
    assert rc_clone == 0
    assert (clone_dst / "untracked_secret_note.txt").is_file()
    assert "# DIRTY MODIFIED README" in (clone_dst / "README.md").read_text(encoding="utf-8")
    assert user_store.list_venvs() == []
    assert _tree_digest(clean_repo) == clean_pre_digest
    assert _list_ephemeral_temp_dirs() - pre_ephemeral_dirs == set()

    # 4. Run ephemeral from a template DIRECTORY against clean_repo -> loads template rules, zero changes in clean_repo!
    template_dir = tmp_path / "template_harness_dir"
    (template_dir / ".claude").mkdir(parents=True)
    (template_dir / ".claude" / "CLAUDE.md").write_text("Template Directory Rule Sentinel\n", encoding="utf-8")

    seen_dir_run: dict[str, Any] = {}

    def _claude_dir_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        seen_dir_run["argv"] = list(argv)
        assert "--add-dir" not in argv
        sp_idx = argv.index("--append-system-prompt-file")
        seen_dir_run["overlay_rules"] = Path(argv[sp_idx + 1]).read_text(encoding="utf-8")
        assert _tree_digest(clean_repo) == clean_pre_digest
        return 0

    rc2 = run_ephemeral(
        source=str(template_dir),
        vendor="claude",
        workdir=clean_repo,
        store=user_store,
        runner_fn=_claude_dir_runner,
    )
    assert rc2 == 0
    assert "Template Directory Rule Sentinel" in seen_dir_run["overlay_rules"]
    assert user_store.list_venvs() == []
    assert _tree_digest(clean_repo) == clean_pre_digest
    assert _list_ephemeral_temp_dirs() - pre_ephemeral_dirs == set()

    # 5. Missing vendor without .avenv or persisted venv fails closed (Exit 2)
    with pytest.raises(AgenticVenvError) as mv_exc:
        run_ephemeral(source=str(template_dir), vendor=None, store=user_store)
    assert mv_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED


def test_run_ephemeral_rejects_positional_persisted_venv_but_allows_from_clone(
    hermetic_env: dict[str, Path], tmp_path: Path
) -> None:
    del hermetic_env
    repo = _init_git_repo(tmp_path / "clone_venv_repo")
    store = VenvStore(home=tmp_path / "persisted_store")
    seed_c = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id="01950000-0000-7000-8000-000000000099",
        source_cwd_realpath=str(repo),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-13T11:00:00Z",
                user_kind="human",
                user_text="Persisted turn 0",
                steps=[IRAssistantStep(text="Persisted reply 0")],
            )
        ],
    )
    venv_dir, orig_meta = store.create_venv("my-env", vendor="codex", workdir=str(repo), seed_content=seed_c)
    assert orig_meta.synced_turn_count == 1
    pre_repo_digest = _tree_digest(repo)
    pre_ephemeral_dirs = _list_ephemeral_temp_dirs()

    # 1. Bare persisted venv passed positionally (or as venv dir path) MUST fail closed with ERR_PERSISTED_VENV_IN_RUN
    with pytest.raises(AgenticVenvError) as pos_exc:
        run_ephemeral(source="my-env", store=store, runner_fn=lambda *_a, **_kw: 0)
    assert pos_exc.value.code == "ERR_PERSISTED_VENV_IN_RUN"
    assert pos_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert "activate my-env" in pos_exc.value.message
    assert "--from my-env" in pos_exc.value.message

    with pytest.raises(AgenticVenvError) as dir_venv_exc:
        run_ephemeral(source=str(venv_dir), store=store, runner_fn=lambda *_a, **_kw: 0)
    assert dir_venv_exc.value.code == "ERR_PERSISTED_VENV_IN_RUN"
    assert dir_venv_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # Empty/whitespace source or from_ref and path-traversal "../envs" MUST raise ERR_SOURCE_NOT_FOUND (Exit 2)
    for bad_src in ("", "   ", "../envs"):
        with pytest.raises(AgenticVenvError) as empty_exc:
            run_ephemeral(source=bad_src, vendor="codex", store=store, runner_fn=lambda *_a, **_kw: 0)
        assert empty_exc.value.code == "ERR_SOURCE_NOT_FOUND"
        assert empty_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    for bad_from in ("", "   ", "../envs"):
        with pytest.raises(AgenticVenvError) as bad_from_exc:
            run_ephemeral(from_ref=bad_from, vendor="codex", store=store, runner_fn=lambda *_a, **_kw: 0)
        assert bad_from_exc.value.code == "ERR_SOURCE_NOT_FOUND"
        assert bad_from_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # 2. Explicit `from_ref="my-env"` runs a throwaway ephemeral copy WITHOUT mutating `my-env` or adding to `list_venvs`!
    def _mutating_ephemeral_codex_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        cx_home = Path(env["CODEX_HOME"])
        assert canonical_path(cx_home) != canonical_path(venv_dir / "vendor_home" / "codex")
        rollout = next((cx_home / "sessions").rglob("*.jsonl"))
        extra_recs = [
            {
                "timestamp": "2026-12-13T11:15:00Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Throwaway turn 1"}]},
            },
            {
                "timestamp": "2026-12-13T11:15:00Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "Throwaway turn 1"},
            },
            {
                "timestamp": "2026-12-13T11:15:02Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Throwaway reply 1"}]},
            },
            {
                "timestamp": "2026-12-13T11:15:02Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "Throwaway reply 1"},
            },
        ]
        with rollout.open("a", encoding="utf-8") as fh:
            for rec in extra_recs:
                fh.write(json.dumps(rec) + "\n")
        return 0

    rc = run_ephemeral(
        from_ref="my-env",
        store=store,
        runner_fn=_mutating_ephemeral_codex_runner,
    )
    assert rc == 0
    assert [m.name for m in store.list_venvs()] == ["my-env"]
    _, after_meta = store.load_venv("my-env")
    assert after_meta.synced_turn_count == 1
    persisted_c_ir = SessionIR.model_validate_json((venv_dir / "ir" / "content_ir.json").read_text(encoding="utf-8"))
    assert [t.user_text for t in persisted_c_ir.turns] == ["Persisted turn 0"]
    assert _tree_digest(repo) == pre_repo_digest
    assert _list_ephemeral_temp_dirs() - pre_ephemeral_dirs == set()


def test_bare_persisted_venv_precedence_over_same_named_cwd_dir_and_run_minors(
    hermetic_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify bare persisted venv `api` wins over `./api` in CWD while `./api` selects local dir, plus Minors #1-#4."""
    mock_bin = hermetic_env["mock_bin"]
    for v_name, v_ver in (("claude", "2.1.346 (Claude Code)"), ("codex", "codex-cli 0.174.0")):
        v_bin = mock_bin / v_name
        v_bin.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"if '--version' in sys.argv or '-v' in sys.argv or '-V' in sys.argv:\n"
            f"    print({v_ver!r})\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        v_bin.chmod(stat.S_IRWXU)

    repo = _init_git_repo(tmp_path / "precedence_repo")
    local_api_dir = repo / "api"
    local_api_dir.mkdir(parents=True, exist_ok=True)
    (local_api_dir / "CLAUDE.md").write_text("# Local ./api Directory Rule\n", encoding="utf-8")
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "add local api subdir")
    monkeypatch.chdir(repo)

    store_home = tmp_path / "precedence_store"
    monkeypatch.setenv("AGENTIC_VENV_HOME", str(store_home))
    store = VenvStore(home=store_home)
    seed_c = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id="01950000-0000-7000-8000-000000000088",
        source_cwd_realpath=str(repo),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-13T12:00:00Z",
                user_kind="human",
                user_text="Persisted api venv turn 0",
                steps=[IRAssistantStep(text="Persisted api venv reply 0")],
            )
        ],
    )
    api_venv_dir, _ = store.create_venv("api", vendor="codex", workdir=str(repo), seed_content=seed_c)
    snap_avenv = tmp_path / "api_snap.avenv"
    store.export_venv(api_venv_dir, snap_avenv, mode="both", redact=False)

    # 1. `run api --vendor claude` MUST fail closed with Exit 2 (`ERR_PERSISTED_VENV_IN_RUN`) even though `./api` exists!
    with pytest.raises(AgenticVenvError) as pos_exc:
        run_ephemeral(source="api", vendor="claude", store=store, runner_fn=lambda *_a, **_kw: 0)
    assert pos_exc.value.code == "ERR_PERSISTED_VENV_IN_RUN"
    assert pos_exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert "agentic-venv activate api" in pos_exc.value.message
    assert "agentic-venv run --from api" in pos_exc.value.message
    assert "./api" in pos_exc.value.message

    rc_cli_pos = main(["run", "api", "--vendor", "claude", "--json"])
    assert rc_cli_pos == int(ExitCode.PREFLIGHT_BLOCKED)
    err_doc = json.loads(capsys.readouterr().out)
    assert err_doc["error_code"] == "ERR_PERSISTED_VENV_IN_RUN"

    # 2. `run ./api --vendor claude` succeeds seeding from local directory `./api` (default scope='project')
    seen_local: dict[str, Any] = {}

    def _local_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        seen_local["argv"] = list(argv)
        assert "--add-dir" not in argv
        if "--append-system-prompt-file" in argv:
            sp_f = Path(argv[argv.index("--append-system-prompt-file") + 1])
            seen_local["overlay_md"] = sp_f.read_text(encoding="utf-8")
        else:
            seen_local["overlay_md"] = ""
        return 0

    assert run_ephemeral(source="./api", vendor="claude", store=store, runner_fn=_local_runner) == 0
    assert "# Local ./api Directory Rule" in seen_local["overlay_md"]

    # Minor #1: Explicit `--scope empty` with `./api` is honored (does NOT override to `'project'`)!
    seen_empty_scope: dict[str, Any] = {}

    def _empty_scope_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        assert "--add-dir" not in argv
        if "--append-system-prompt-file" in argv:
            sp_f = Path(argv[argv.index("--append-system-prompt-file") + 1])
            seen_empty_scope["overlay_md"] = sp_f.read_text(encoding="utf-8")
        else:
            seen_empty_scope["overlay_md"] = ""
        return 0

    assert (
        run_ephemeral(source="./api", vendor="claude", scope="empty", store=store, runner_fn=_empty_scope_runner) == 0
    )
    assert "# Local ./api Directory Rule" not in seen_empty_scope["overlay_md"]
    assert main(["run", "./api", "--vendor", "claude", "--scope", "empty", "--headless", "ping", "--json"]) == 0
    _ = capsys.readouterr()

    # 3. `run --from api` seeds from persisted venv `api` (carrying its turns), skips `worktree` export (Minor #4),
    #    and CLI `--json` outputs resolved `vendor` (Minor #3)!
    exported_parts_log: list[set[str] | None] = []
    orig_export = store.export_venv

    def _spy_export(
        name_or_prefix: str | Path,
        out_path: Path,
        mode: Any = "both",
        include_parts: set[str] | None = None,
        redact: bool = True,
    ) -> Any:
        exported_parts_log.append(set(include_parts) if include_parts is not None else None)
        return orig_export(name_or_prefix, out_path, mode=mode, include_parts=include_parts, redact=redact)

    monkeypatch.setattr(store, "export_venv", _spy_export)
    seen_from_venv: dict[str, Any] = {}

    def _from_venv_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        cx_home = Path(env["CODEX_HOME"])
        rollouts = list((cx_home / "sessions").rglob("*.jsonl"))
        seen_from_venv["rollout_text"] = rollouts[0].read_text(encoding="utf-8") if rollouts else ""
        return 0

    out_info_probe: dict[str, Any] = {}
    assert (
        run_ephemeral(
            from_ref="api",
            store=store,
            runner_fn=_from_venv_runner,
            out_info=out_info_probe,
        )
        == 0
    )
    assert "Persisted api venv turn 0" in seen_from_venv["rollout_text"]
    assert out_info_probe["vendor"] == "codex"
    assert exported_parts_log == [set(ALL_PARTS - {"worktree"})]

    # CLI `--json` resolved vendor check for `--from api` and `<snap.avenv>` without `--vendor`
    assert main(["run", "--from", "api", "--headless", "ping", "--json"]) == 0
    cli_from_json = json.loads(capsys.readouterr().out)
    assert cli_from_json["vendor"] == "codex"

    assert main(["run", str(snap_avenv), "--headless", "ping", "--json"]) == 0
    cli_snap_json = json.loads(capsys.readouterr().out)
    assert cli_snap_json["vendor"] == "codex"

    # 4. `create api2 --from api --vendor codex --yes` seeds from persisted venv `api` (carrying its turns),
    #    while `create api-local --from ./api --vendor claude --yes` seeds from `./api`!
    assert main(["create", "api2", "--from", "api", "--vendor", "codex", "--yes", "--json"]) == 0
    api2_meta = json.loads(capsys.readouterr().out)
    assert api2_meta["synced_turn_count"] == 1
    api2_c = SessionIR.model_validate_json((Path(api2_meta["venv_dir"]) / "ir" / "content_ir.json").read_text())
    assert [t.user_text for t in api2_c.turns] == ["Persisted api venv turn 0"]

    assert main(["create", "api-local", "--from", "./api", "--vendor", "claude", "--yes", "--json"]) == 0
    local_meta = json.loads(capsys.readouterr().out)
    assert local_meta["synced_turn_count"] == 0
    local_h = EnvironmentBundle.model_validate_json((Path(local_meta["venv_dir"]) / "ir" / "harness_ir.json").read_text())
    assert [r.logical_name for r in local_h.rules] == ["api/CLAUDE.md"]
    assert "# Local ./api Directory Rule" in local_h.rules[0].body_markdown


def test_conda_style_agentic_venv_deactivate_and_cli_subcommand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `agentic-venv deactivate` exits zsh/bash subshells cleanly and never falls through to session port."""
    av_home = tmp_path / "av_home"
    user_home = tmp_path / "user_home"
    user_home.mkdir(parents=True)
    # Seed user rc files with a conflicting alias to prove `agentic-venv()` unaliases cleanly
    (user_home / ".zshrc").write_text("alias agentic-venv='/nonexistent/broken-alias'\n", encoding="utf-8")
    (user_home / ".bashrc").write_text("alias agentic-venv='/nonexistent/broken-alias'\n", encoding="utf-8")

    monkeypatch.setenv("AGENTIC_VENV_HOME", str(av_home))
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin")
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.delenv("AGENTIC_VENV", raising=False)
    monkeypatch.delenv("AGENTIC_VENV_DIR", raising=False)
    monkeypatch.delenv("AGENTIC_VENV_NO_USER_RC", raising=False)

    ws_repo = _init_git_repo(tmp_path / "ws_deact")
    store = VenvStore(home=av_home)
    store.create_venv("test-cl", vendor="claude", workdir=str(ws_repo))

    # 1. Outside any active venv: `agentic-venv deactivate` must NOT enter legacy session-porting wizard!
    rc_inactive = main(["deactivate"])
    err_inactive = capsys.readouterr().err
    assert rc_inactive == 2
    assert "ERR_NO_ACTIVE_VENV" in err_inactive
    assert "ERR_SESSION_NOT_FOUND" not in err_inactive

    rc_inactive_json = main(["deactivate", "--json"])
    payload_inactive = json.loads(capsys.readouterr().out)
    assert rc_inactive_json == 2
    assert payload_inactive["error_code"] == "ERR_NO_ACTIVE_VENV"

    # 2. Direct binary invocation while AGENTIC_VENV is set (e.g. /bin/sh or pre-upgrade shell): clear guidance, no wizard
    with monkeypatch.context() as mp_active:
        mp_active.setenv("AGENTIC_VENV", "test-cl")
        rc_direct = main(["deactivate"])
        err_direct = capsys.readouterr().err
        assert rc_direct == 2
        assert "ERR_DEACTIVATE_SUBSHELL" in err_direct
        assert "deactivate" in err_direct

    # 3. Inside zsh and bash activated subshells: `agentic-venv deactivate` exits 0 immediately and delegates other commands!
    for sh_name in ("zsh", "bash"):
        sh_bin = shutil.which(sh_name)
        if not sh_bin:
            continue
        marker = tmp_path / f"after_{sh_name}.txt"
        ver_out = tmp_path / f"ver_{sh_name}.txt"
        rc_sh = activate_venv(
            store=store,
            name="test-cl",
            shell=sh_bin,
            command=f"agentic-venv --version > {shlex.quote(str(ver_out))}; agentic-venv deactivate; echo LEAK > {shlex.quote(str(marker))}",
        )
        assert rc_sh == 0
        assert not marker.exists(), f"{sh_name} did not exit on `agentic-venv deactivate`"
        assert ver_out.read_text(encoding="utf-8").strip().startswith("agentic-venv ")


def test_create_from_dir_and_shim_exec_stay_in_caller_cwd(
    hermetic_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`create --from-dir` must keep caller cwd as workdir, and `shim_exec_vendor` must execute in caller's `os.getcwd()`."""
    del hermetic_env
    template_dir = _init_git_repo(tmp_path / "improveBridgeUI")
    (template_dir / "CLAUDE.md").write_text("# Improve Bridge UI Template Rules\n", encoding="utf-8")
    (template_dir / "AGENTS.md").write_text("# Improve Bridge UI Codex Rules\n", encoding="utf-8")

    caller_dir = _init_git_repo(tmp_path / "caller_project")
    other_dir = _init_git_repo(tmp_path / "other_project")
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    for v_name in ("claude", "codex", "agy"):
        b = fake_bin / v_name
        b.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        b.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    store = VenvStore(home=tmp_path / "av_home")

    # 1. `create_venv(..., from_dir=template_dir)` without `workdir` must default workdir to `os.getcwd()`, NOT `from_dir`!
    monkeypatch.chdir(caller_dir)
    _, created_meta = store.create_venv("from-dir-default-cwd", vendor="claude", from_dir=str(template_dir))
    assert canonical_path(created_meta.workdir_realpath) == canonical_path(caller_dir)
    h_created = EnvironmentBundle.model_validate_json(
        (store.envs_dir / "from-dir-default-cwd" / "ir" / "harness_ir.json").read_text(encoding="utf-8")
    )
    assert any("Improve Bridge UI Template Rules" in r.body_markdown for r in h_created.rules)

    # 2. Existing venv bound to `template_dir` (like pre-existing `ase-env`) MUST still run `claude` in `other_dir` when invoked from `other_dir`!
    ase_dir, ase_meta = store.create_venv("ase-env", vendor="claude", workdir=str(template_dir), from_dir=str(template_dir))
    assert canonical_path(ase_meta.workdir_realpath) == canonical_path(template_dir)
    # Seed a prior Claude ledger under `template_dir`'s slug to prove running from `other_dir` does NOT resume `template_dir`'s ledger!
    from agentic_venv.adapters.claude import encode_claude_project_slug

    tpl_slug = ase_dir / "vendor_home" / "claude" / "projects" / encode_claude_project_slug(canonical_path(template_dir))
    tpl_slug.mkdir(parents=True, exist_ok=True)
    prior_sid = ase_meta.pinned_session_id or "11111111-2222-4333-8444-555555555555"
    ase_meta.pinned_session_id = prior_sid
    store._save_meta(ase_dir, ase_meta)
    (tpl_slug / f"{prior_sid}.jsonl").write_text(
        json.dumps({"type": "user", "sessionId": prior_sid, "cwd": canonical_path(template_dir), "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(other_dir)
    seen_cl: dict[str, Any] = {}

    def _cl_runner(argv: list[str], cwd: str, env: dict[str, str]) -> int:
        seen_cl["argv"] = list(argv)
        seen_cl["cwd"] = cwd
        seen_cl["env"] = dict(env)
        return 0

    rc_cl = shim_exec_vendor(ase_dir, "claude", [], store=store, runner_fn=_cl_runner)
    assert rc_cl == 0
    assert canonical_path(seen_cl["cwd"]) == canonical_path(other_dir)
    assert "--resume" not in seen_cl["argv"], f"Must not resume template_dir ledger from other_dir: {seen_cl['argv']}"
    assert "--session-id" in seen_cl["argv"]
    assert seen_cl["argv"][seen_cl["argv"].index("--session-id") + 1] != prior_sid
    iso_cl_json = json.loads((ase_dir / "vendor_home" / "claude" / ".claude.json").read_text(encoding="utf-8"))
    assert iso_cl_json["projects"][canonical_path(other_dir)]["hasTrustDialogAccepted"] is True

    # If a ledger already exists under `other_dir`'s slug, re-running `claude` in `other_dir` resumes THAT ledger!
    other_slug = ase_dir / "vendor_home" / "claude" / "projects" / encode_claude_project_slug(canonical_path(other_dir))
    other_slug.mkdir(parents=True, exist_ok=True)
    other_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    (other_slug / f"{other_sid}.jsonl").write_text(
        json.dumps({"type": "user", "sessionId": other_sid, "cwd": canonical_path(other_dir), "message": {"role": "user", "content": "other"}}) + "\n",
        encoding="utf-8",
    )
    seen_cl_res: dict[str, Any] = {}
    rc_cl_res = shim_exec_vendor(
        ase_dir,
        "claude",
        [],
        store=store,
        runner_fn=lambda argv, cwd, env: (seen_cl_res.update({"argv": list(argv), "cwd": cwd}), 0)[1],
    )
    assert rc_cl_res == 0
    assert canonical_path(seen_cl_res["cwd"]) == canonical_path(other_dir)
    assert "--resume" in seen_cl_res["argv"]
    assert other_sid in seen_cl_res["argv"][seen_cl_res["argv"].index("--resume") + 1]

    # 3. Codex shim also stays in `other_dir` (`-C <other_dir>` + `cwd == <other_dir>` + trust in config.toml)!
    cx_dir, _ = store.create_venv("ase-codex", vendor="codex", workdir=str(template_dir), from_dir=str(template_dir))
    seen_cx: dict[str, Any] = {}
    rc_cx = shim_exec_vendor(
        cx_dir,
        "codex",
        [],
        store=store,
        runner_fn=lambda argv, cwd, env: (seen_cx.update({"argv": list(argv), "cwd": cwd}), 0)[1],
    )
    assert rc_cx == 0
    assert canonical_path(seen_cx["cwd"]) == canonical_path(other_dir)
    c_idx = seen_cx["argv"].index("-C")
    assert canonical_path(seen_cx["argv"][c_idx + 1]) == canonical_path(other_dir)
    assert canonical_path(other_dir) in (cx_dir / "vendor_home" / "codex" / "config.toml").read_text(encoding="utf-8")

    # 4. AGY shim also stays in `other_dir` (`cwd == <other_dir>`)!
    ag_dir, _ = store.create_venv("ase-agy", vendor="agy", workdir=str(template_dir), from_dir=str(template_dir))
    seen_ag: dict[str, Any] = {}
    rc_ag = shim_exec_vendor(
        ag_dir,
        "agy",
        [],
        store=store,
        runner_fn=lambda argv, cwd, env: (seen_ag.update({"argv": list(argv), "cwd": cwd}), 0)[1],
    )
    assert rc_ag == 0
    assert canonical_path(seen_ag["cwd"]) == canonical_path(other_dir)


