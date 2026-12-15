"""Hermetic TDD tests for Task 3: CLI Auto-Updater & `update` Subcommand."""

from __future__ import annotations

import importlib.metadata
import inspect
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
from pathlib import Path
from typing import Any

import pytest

from agentic_venv import __version__, cli, updater
from agentic_venv.models import AgenticVenvError, ExitCode
from conftest import git_run

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "install.sh"


class _FakeTTYIn(io.StringIO):
    def __init__(self, text: str, *, tty: bool = True) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _FakeTTYErr(io.StringIO):
    def __init__(self, *, tty: bool = True) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _make_tagged_bare_repo(
    tmp_path: Path,
    tags: tuple[str, ...] = ("agentic-venv-0.2.9", "agentic-venv-0.2.10", "v9.9.9", "agentic-venv-0.3.0-rc1"),
) -> Path:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    origin.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    git_run(origin, "init", "--bare")
    git_run(work, "init")
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    git_run(work, "add", "README.md")
    git_run(work, "commit", "-m", "initial")
    git_run(work, "remote", "add", "origin", str(origin))
    for tag in tags:
        git_run(work, "tag", "-a", tag, "-m", f"tag {tag}")
    git_run(work, "push", "--tags", "origin", "HEAD:refs/heads/main")
    return origin


def test_parse_semver_valid_and_invalid() -> None:
    assert updater.parse_semver("0.2.10") == (0, 2, 10)
    assert updater.parse_semver("0.2.9") == (0, 2, 9)
    assert updater.parse_semver("0.2.10") > updater.parse_semver("0.2.9")  # type: ignore[operator]
    assert updater.parse_semver("agentic-venv-1.0.0") == (1, 0, 0)
    assert updater.parse_semver("refs/tags/agentic-venv-2.14.3") == (2, 14, 3)

    for bad in (
        "",
        "v0.2.10",
        "agentic-venv-v0.2.10",
        "refs/tags/v0.2.10",
        "0.3.0-rc1",
        "agentic-venv-0.3.0-beta.1",
        "1.2",
        "1.2.3.4",
        "abc",
        "٠.٢.٠",
    ):
        assert updater.parse_semver(bad) is None, f"Expected None for {bad!r}"


def test_is_editable_install_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    # Current test .venv is installed via `-e`
    assert updater.is_editable_install() is True

    class _WheelDist:
        def read_text(self, filename: str) -> str | None:
            if filename == "direct_url.json":
                return json.dumps({"url": "file:///tmp/agentic_venv-0.2.0-py3-none-any.whl", "archive_info": {}})
            return None

    monkeypatch.setattr(importlib.metadata.Distribution, "from_name", lambda _name: _WheelDist())
    assert updater.is_editable_install() is False

    class _NoDirectUrlDist:
        def read_text(self, _filename: str) -> str | None:
            return None

    monkeypatch.setattr(importlib.metadata.Distribution, "from_name", lambda _name: _NoDirectUrlDist())
    assert updater.is_editable_install() is False

    def _raise_missing(_name: str) -> Any:
        raise importlib.metadata.PackageNotFoundError(_name)

    monkeypatch.setattr(importlib.metadata.Distribution, "from_name", _raise_missing)
    assert updater.is_editable_install() is False


def test_fetch_latest_remote_version_api_primary_and_git_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_json = tmp_path / "latest.json"
    api_json.write_text(
        json.dumps({"tag_name": "agentic-venv-0.4.2", "draft": False, "prerelease": False}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTIC_VENV_RELEASE_API_URL", api_json.resolve().as_uri())
    monkeypatch.setenv("AGENTIC_VENV_REPO", str(tmp_path / "does-not-exist.git"))
    assert updater.fetch_latest_remote_version(timeout_sec=1.0) == "0.4.2"

    # Fallback to git ls-remote when API fails (404 / missing file) or has non-matching tag
    origin = _make_tagged_bare_repo(tmp_path)
    monkeypatch.setenv("AGENTIC_VENV_RELEASE_API_URL", (tmp_path / "missing-404.json").resolve().as_uri())
    monkeypatch.setenv("AGENTIC_VENV_REPO", str(origin))
    assert updater.fetch_latest_remote_version(timeout_sec=1.5) == "0.2.10"

    # Invalid tag in API JSON also falls back to git ls-remote
    api_json.write_text(json.dumps({"tag_name": "v9.9.9"}), encoding="utf-8")
    monkeypatch.setenv("AGENTIC_VENV_RELEASE_API_URL", api_json.resolve().as_uri())
    assert updater.fetch_latest_remote_version(timeout_sec=1.5) == "0.2.10"

    # Both unreachable -> swallows all errors and returns None
    monkeypatch.setenv("AGENTIC_VENV_RELEASE_API_URL", (tmp_path / "missing-404.json").resolve().as_uri())
    monkeypatch.setenv("AGENTIC_VENV_REPO", str(tmp_path / "missing-repo.git"))
    assert updater.fetch_latest_remote_version(timeout_sec=0.5) is None

    # Monotonic deadline budget: when API exhausts timeout_sec, git ls-remote is skipped (no +1.5s blowup)
    clock = [100.0]

    def _fake_monotonic() -> float:
        return clock[0]

    def _slow_urlopen(*_a: Any, **_kw: Any) -> Any:
        clock[0] += 1.5
        raise TimeoutError("timed out")

    git_called = False

    def _unexpected_git_run(*_a: Any, **_kw: Any) -> Any:
        nonlocal git_called
        git_called = True
        raise AssertionError("git ls-remote should have been skipped after deadline expired")

    monkeypatch.setattr(updater.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(updater.urllib.request, "urlopen", _slow_urlopen)
    monkeypatch.setattr(updater.subprocess, "run", _unexpected_git_run)
    assert updater.fetch_latest_remote_version(timeout_sec=1.5) is None
    assert git_called is False


def test_check_for_update_ttl_cache_and_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    av_home = tmp_path / "av_home"
    monkeypatch.setenv("AGENTIC_VENV_HOME", str(av_home))
    cache_file = av_home / "cache" / "update_check.json"

    # Cold failure must NOT write a broken cache file
    monkeypatch.setattr(updater, "fetch_latest_remote_version", lambda timeout_sec=1.5: None)
    assert updater.check_for_update(current_version="0.2.0") is None
    assert not cache_file.exists()

    calls = 0

    def _fake_fetch(timeout_sec: float = 1.5) -> str | None:
        nonlocal calls
        calls += 1
        return "0.3.0"

    monkeypatch.setattr(updater, "fetch_latest_remote_version", _fake_fetch)
    assert updater.check_for_update(current_version="0.2.0") == "0.3.0"
    assert calls == 1
    assert cache_file.is_file()
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(cache_file.parent.stat().st_mode) == 0o700

    # Within 1h TTL: uses cache without hitting network
    assert updater.check_for_update(current_version="0.2.0") == "0.3.0"
    assert calls == 1

    # Already on 0.3.0 or newer -> None
    assert updater.check_for_update(current_version="0.3.0") is None
    assert updater.check_for_update(current_version="0.4.0") is None
    assert calls == 1

    # force_network=True bypasses fresh TTL cache
    assert updater.check_for_update(current_version="0.2.0", force_network=True) == "0.3.0"
    assert calls == 2

    # Expired TTL cache (>3600s) triggers fresh network lookup
    doc = json.loads(cache_file.read_text(encoding="utf-8"))
    doc["checked_at"] = doc["checked_at"] - (updater.CHECK_TTL_SECONDS + 10)
    cache_file.write_text(json.dumps(doc), encoding="utf-8")
    assert updater.check_for_update(current_version="0.2.0") == "0.3.0"
    assert calls == 3


def test_check_for_update_decline_snooze_24h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    av_home = tmp_path / "av_home"
    monkeypatch.setenv("AGENTIC_VENV_HOME", str(av_home))
    cache_file = av_home / "cache" / "update_check.json"

    remote_ver = "0.3.0"
    monkeypatch.setattr(updater, "fetch_latest_remote_version", lambda timeout_sec=1.5: remote_ver)

    assert updater.check_for_update(current_version="0.2.0") == "0.3.0"
    updater.record_declined_update("0.3.0")
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600

    # Snoozed for 24h for 0.3.0
    assert updater.check_for_update(current_version="0.2.0") is None
    # Even if network refreshes cache, declined_version/declined_at are preserved!
    assert updater.check_for_update(current_version="0.2.0", force_network=True) is None
    # Explicit check with respect_snooze=False still surfaces 0.3.0
    assert updater.check_for_update(current_version="0.2.0", respect_snooze=False) == "0.3.0"

    # Newer release 0.3.1 is NOT suppressed by 0.3.0 snooze
    remote_ver = "0.3.1"
    assert updater.check_for_update(current_version="0.2.0", force_network=True) == "0.3.1"

    # Expiring the 24h snooze re-enables prompt for 0.3.0
    remote_ver = "0.3.0"
    doc = json.loads(cache_file.read_text(encoding="utf-8"))
    doc["declined_at"] = doc["declined_at"] - (updater.DECLINE_SNOOZE_SECONDS + 5)
    cache_file.write_text(json.dumps(doc), encoding="utf-8")
    assert updater.check_for_update(current_version="0.2.0", force_network=True) == "0.3.0"


def test_perform_self_update_editable_guard_symlink_bin_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sig = inspect.signature(updater.perform_self_update)
    assert sig.parameters["target_version"].default is inspect.Parameter.empty

    monkeypatch.setattr(updater, "is_editable_install", lambda: True)
    monkeypatch.delenv("AGENTIC_VENV_FORCE_SELF_UPDATE", raising=False)

    with pytest.raises(AgenticVenvError) as exc_info:
        updater.perform_self_update(target_version="0.3.0", force_editable=False)
    assert exc_info.value.code == "ERR_EDITABLE_INSTALL"
    assert exc_info.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # Non-editable install with symlinked argv[0] preserves symlink parent directory (--bin-dir)
    monkeypatch.setattr(updater, "is_editable_install", lambda: False)
    monkeypatch.delenv("AGENTIC_VENV_BIN_DIR", raising=False)
    monkeypatch.setenv("AGENTIC_VENV_INSTALL_SCRIPT_URL", INSTALL_SCRIPT.resolve().as_uri())

    real_prefix_venv = tmp_path / "share" / "agentic-venv" / "venv"
    real_prefix_bin = real_prefix_venv / "bin"
    real_prefix_bin.mkdir(parents=True)
    real_exe = real_prefix_bin / "agentic-venv"
    real_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real_exe.chmod(0o755)
    monkeypatch.setattr("sys.prefix", str(real_prefix_venv))

    user_bin = tmp_path / "local_bin"
    user_bin.mkdir(parents=True)
    symlink_exe = user_bin / "agentic-venv"
    symlink_exe.symlink_to(real_exe)
    monkeypatch.setattr("sys.argv", [str(symlink_exe), "update"])

    seen_script_path: Path | None = None
    seen_cmd: list[str] = []
    seen_env: dict[str, str] = {}

    def _runner(cmd: list[str], env: dict[str, str]) -> int:
        nonlocal seen_script_path, seen_cmd, seen_env
        seen_cmd = list(cmd)
        seen_env = dict(env)
        seen_script_path = Path(cmd[1])
        assert seen_script_path.is_file()
        assert stat.S_IMODE(seen_script_path.stat().st_mode) == 0o700
        assert stat.S_IMODE(seen_script_path.parent.stat().st_mode) == 0o700
        assert seen_script_path.parent.name.startswith("av-self-update-")
        return 0

    rc = updater.perform_self_update(target_version="agentic-venv-0.3.0", runner_fn=_runner)
    assert isinstance(rc, int) and not isinstance(rc, bool)
    assert rc == 0
    assert seen_cmd[:4] == ["bash", str(seen_script_path), "--tag", "agentic-venv-0.3.0"]
    assert "--bin-dir" in seen_cmd
    assert seen_cmd[seen_cmd.index("--bin-dir") + 1] == str(user_bin)
    assert seen_env.get("AGENTIC_VENV_NO_UPDATE_CHECK") == "1"
    assert seen_script_path is not None
    assert not seen_script_path.exists()
    assert not seen_script_path.parent.exists()

    # Direct invocation from Path(sys.prefix) / "bin" must NOT pass --bin-dir (prevents ln -sf self-symlink ELOOP)
    monkeypatch.setattr("sys.argv", [str(real_exe), "update"])
    seen_cmd = []
    rc_direct = updater.perform_self_update(target_version="0.3.0", runner_fn=_runner)
    assert rc_direct == 0
    assert "--bin-dir" not in seen_cmd
    assert seen_cmd[2:4] == ["--tag", "agentic-venv-0.3.0"]

    # Temp script is also cleaned up unconditionally when runner raises
    leaked_dir: Path | None = None

    def _boom_runner(cmd: list[str], _env: dict[str, str]) -> int:
        nonlocal leaked_dir
        leaked_dir = Path(cmd[1]).parent
        raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        updater.perform_self_update(target_version="0.3.0", bin_dir=user_bin, runner_fn=_boom_runner)
    assert leaked_dir is not None and not leaked_dir.exists()


def test_maybe_prompt_auto_update_skip_conditions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check_calls = 0

    def _unexpected_check(*_a: Any, **_kw: Any) -> str | None:
        nonlocal check_calls
        check_calls += 1
        return "9.9.9"

    monkeypatch.setattr(updater, "check_for_update", _unexpected_check)
    monkeypatch.setattr(updater, "is_editable_install", lambda: False)
    monkeypatch.setenv("AGENTIC_VENV_FORCE_UPDATE_CHECK", "1")

    # 1. Excluded subcommands & flags
    for skipped_args in (
        ["_shim-exec", "/tmp/venv", "claude"],
        ["update"],
        ["update", "--check"],
        ["list", "--json"],
        ["doctor", "--json"],
        ["-h"],
        ["--help"],
        ["--version"],
    ):
        assert (
            updater.maybe_prompt_auto_update(
                skipped_args,
                stdin=_FakeTTYIn("y\n", tty=True),
                stderr=_FakeTTYErr(tty=True),
                current_version="0.2.0",
            )
            is False
        )
    assert check_calls == 0

    # 2. Non-TTY stdin or stderr
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=False),
            stderr=_FakeTTYErr(tty=True),
            current_version="0.2.0",
        )
        is False
    )
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=True),
            stderr=_FakeTTYErr(tty=False),
            current_version="0.2.0",
        )
        is False
    )
    assert check_calls == 0

    # 3. AGENTIC_VENV_NO_UPDATE_CHECK truthy
    for val in ("1", "true", "TRUE", "yes"):
        monkeypatch.setenv("AGENTIC_VENV_NO_UPDATE_CHECK", val)
        assert (
            updater.maybe_prompt_auto_update(
                ["list"],
                stdin=_FakeTTYIn("y\n", tty=True),
                stderr=_FakeTTYErr(tty=True),
                current_version="0.2.0",
            )
            is False
        )
    monkeypatch.delenv("AGENTIC_VENV_NO_UPDATE_CHECK", raising=False)
    assert check_calls == 0

    # 4. PYTEST_CURRENT_TEST without AGENTIC_VENV_FORCE_UPDATE_CHECK
    monkeypatch.delenv("AGENTIC_VENV_FORCE_UPDATE_CHECK", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_something.py::test_x")
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=True),
            stderr=_FakeTTYErr(tty=True),
            current_version="0.2.0",
        )
        is False
    )
    assert check_calls == 0

    # 5. Editable install without AGENTIC_VENV_FORCE_UPDATE_CHECK
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(updater, "is_editable_install", lambda: True)
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=True),
            stderr=_FakeTTYErr(tty=True),
            current_version="0.2.0",
        )
        is False
    )
    assert check_calls == 0

    # 6. Unreachable endpoints produce zero crash and zero stdout/stderr
    monkeypatch.setenv("AGENTIC_VENV_FORCE_UPDATE_CHECK", "1")
    monkeypatch.setattr(updater, "check_for_update", lambda **_kw: None)
    err = _FakeTTYErr(tty=True)
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=True),
            stderr=err,
            current_version="0.2.0",
        )
        is False
    )
    assert err.getvalue() == ""
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_maybe_prompt_auto_update_interactive_accept_decline_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    av_home = tmp_path / "av_home"
    monkeypatch.setenv("AGENTIC_VENV_HOME", str(av_home))
    monkeypatch.setenv("AGENTIC_VENV_FORCE_UPDATE_CHECK", "1")
    monkeypatch.delenv("AGENTIC_VENV_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(updater, "fetch_latest_remote_version", lambda timeout_sec=1.5: "0.3.0")
    monkeypatch.setenv("AGENTIC_VENV_INSTALL_SCRIPT_URL", INSTALL_SCRIPT.resolve().as_uri())

    ran_tags: list[str] = []

    def _ok_runner(cmd: list[str], _env: dict[str, str]) -> int:
        ran_tags.append(cmd[cmd.index("--tag") + 1])
        return 0

    # 1. Accept with "y\n" -> prompts on stderr only, triggers perform_self_update
    err_y = _FakeTTYErr(tty=True)
    updated = updater.maybe_prompt_auto_update(
        ["list"],
        stdin=_FakeTTYIn("y\n", tty=True),
        stderr=err_y,
        current_version="0.2.0",
        runner_fn=_ok_runner,
    )
    assert updated is True
    assert ran_tags == ["agentic-venv-0.3.0"]
    assert "A new version of agentic-venv is available: 0.2.0 -> 0.3.0. Update now? [Y/n]: " in err_y.getvalue()
    assert capsys.readouterr().out == ""

    # 2. Decline with "n\n" -> records 24h snooze, does not invoke runner, subsequent call skips prompt
    err_n = _FakeTTYErr(tty=True)
    declined = updater.maybe_prompt_auto_update(
        ["list"],
        stdin=_FakeTTYIn("n\n", tty=True),
        stderr=err_n,
        current_version="0.2.0",
        runner_fn=_ok_runner,
    )
    assert declined is False
    assert len(ran_tags) == 1
    assert "Update now? [Y/n]: " in err_n.getvalue()

    # Next interactive command is snoozed!
    err_snoozed = _FakeTTYErr(tty=True)
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=True),
            stderr=err_snoozed,
            current_version="0.2.0",
            runner_fn=_ok_runner,
        )
        is False
    )
    assert err_snoozed.getvalue() == ""

    # 3. EOF ("") -> returns False without updating or snoozing
    monkeypatch.setattr(updater, "check_for_update", lambda **_kw: "0.4.0")
    err_eof = _FakeTTYErr(tty=True)
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("", tty=True),
            stderr=err_eof,
            current_version="0.2.0",
            runner_fn=_ok_runner,
        )
        is False
    )
    assert len(ran_tags) == 1

    # 4. Graceful error handling if perform_self_update fails -> warns on stderr, returns False, stdout stays empty
    monkeypatch.setenv("AGENTIC_VENV_INSTALL_SCRIPT_URL", (tmp_path / "missing-install.sh").resolve().as_uri())
    err_fail = _FakeTTYErr(tty=True)
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("\n", tty=True),
            stderr=err_fail,
            current_version="0.2.0",
        )
        is False
    )
    assert capsys.readouterr().out == ""

    # 5. force_editable reflects force_check (False when AGENTIC_VENV_FORCE_UPDATE_CHECK != "1")
    monkeypatch.delenv("AGENTIC_VENV_FORCE_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(updater, "is_editable_install", lambda: False)
    seen_force_editable: list[bool] = []

    def _spy_self_update(
        target_version: str,
        bin_dir: Path | None = None,
        force_editable: bool = False,
        runner_fn: Any = None,
    ) -> int:
        seen_force_editable.append(force_editable)
        return 0

    monkeypatch.setattr(updater, "perform_self_update", _spy_self_update)
    assert (
        updater.maybe_prompt_auto_update(
            ["list"],
            stdin=_FakeTTYIn("y\n", tty=True),
            stderr=_FakeTTYErr(tty=True),
            current_version="0.2.0",
        )
        is True
    )
    assert seen_force_editable == [False]


def test_cli_update_check_fails_closed_when_remote_unreachable_despite_fresh_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    av_home = tmp_path / "av_home"
    cache_dir = av_home / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "update_check.json"
    cache_file.write_text(
        json.dumps({"checked_at": time.time(), "latest_version": "0.3.0"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENTIC_VENV_HOME", str(av_home))
    monkeypatch.setattr(cli, "__version__", "0.2.0")
    monkeypatch.setattr(updater, "fetch_latest_remote_version", lambda timeout_sec=1.5: None)

    # `update --check` must fail closed with ERR_UPDATE_CHECK_FAILED instead of reading stale cache
    rc_check = cli.main(["update", "--check"])
    captured = capsys.readouterr()
    assert rc_check == int(ExitCode.PREFLIGHT_BLOCKED)
    assert "ERR_UPDATE_CHECK_FAILED" in captured.err
    assert "up to date" not in captured.out.lower()

    # `update --check --json` also emits structured ERR_UPDATE_CHECK_FAILED
    rc_json = cli.main(["update", "--check", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == int(ExitCode.PREFLIGHT_BLOCKED)
    err_doc = json.loads(captured_json.out)
    assert err_doc["error_code"] == "ERR_UPDATE_CHECK_FAILED"
    assert err_doc["exit_code"] == int(ExitCode.PREFLIGHT_BLOCKED)

    # `update --yes` also fails closed with ERR_UPDATE_CHECK_FAILED
    rc_upd = cli.main(["update", "--yes"])
    captured_upd = capsys.readouterr()
    assert rc_upd == int(ExitCode.PREFLIGHT_BLOCKED)
    assert "ERR_UPDATE_CHECK_FAILED" in captured_upd.err
    assert "up to date" not in captured_upd.out.lower()


def test_cli_update_check_and_self_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    av_home = tmp_path / "av_home"
    monkeypatch.setenv("AGENTIC_VENV_HOME", str(av_home))

    api_json = tmp_path / "latest.json"
    api_json.write_text(json.dumps({"tag_name": "agentic-venv-9.9.9"}), encoding="utf-8")
    monkeypatch.setenv("AGENTIC_VENV_RELEASE_API_URL", api_json.resolve().as_uri())

    # 1. `agentic-venv update --check --json` when update is available
    rc = cli.main(["update", "--check", "--json"])
    assert rc == 0
    out_doc = json.loads(capsys.readouterr().out)
    assert out_doc["current_version"] == __version__
    assert out_doc["latest_version"] == "9.9.9"
    assert out_doc["update_available"] is True

    # 2. `agentic-venv update --check --json` when already on latest
    api_json.write_text(json.dumps({"tag_name": f"agentic-venv-{__version__}"}), encoding="utf-8")
    rc = cli.main(["update", "--check", "--json"])
    assert rc == 0
    out_same = json.loads(capsys.readouterr().out)
    assert out_same["current_version"] == __version__
    assert out_same["latest_version"] == __version__
    assert out_same["update_available"] is False

    # 3. `agentic-venv update --yes` when already up to date exits 0
    rc = cli.main(["update", "--yes"])
    assert rc == 0
    assert "up to date" in capsys.readouterr().out.lower()

    # 4. `agentic-venv update --yes` on editable install when newer release exists -> Exit 2 ERR_EDITABLE_INSTALL
    api_json.write_text(json.dumps({"tag_name": "agentic-venv-9.9.9"}), encoding="utf-8")
    monkeypatch.setattr(updater, "is_editable_install", lambda: True)
    rc = cli.main(["update", "--yes"])
    assert rc == int(ExitCode.PREFLIGHT_BLOCKED)
    assert "ERR_EDITABLE_INSTALL" in capsys.readouterr().err

    # 5. `agentic-venv update --yes --json` on non-editable install runs tag-pinned installer script cleanly
    fake_installer = tmp_path / "fake_install.sh"
    marker_file = tmp_path / "installed_args.txt"
    fake_installer.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s\\n" "$@" > "{marker_file}"\n'
        'printf "installer progress line\\n"\n',
        encoding="utf-8",
    )
    fake_installer.chmod(0o755)

    monkeypatch.setattr(updater, "is_editable_install", lambda: False)
    monkeypatch.setenv("AGENTIC_VENV_INSTALL_SCRIPT_URL", fake_installer.resolve().as_uri())
    target_bin = tmp_path / "bin_out"
    rc = cli.main(["update", "--yes", "--bin-dir", str(target_bin), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    upd_json = json.loads(captured.out)
    assert upd_json["exit_code"] == 0
    assert upd_json["updated"] is True
    assert upd_json["target_version"] == "9.9.9"
    recorded_args = marker_file.read_text(encoding="utf-8").splitlines()
    assert "--tag" in recorded_args
    assert recorded_args[recorded_args.index("--tag") + 1] == "agentic-venv-9.9.9"
    assert "--bin-dir" in recorded_args
    assert recorded_args[recorded_args.index("--bin-dir") + 1] == str(target_bin)

    # 6. Interactive `agentic-venv update` (without --yes) prompts on stderr and records snooze on decline
    monkeypatch.setattr("sys.stdin", _FakeTTYIn("n\n", tty=True))
    err_tty = _FakeTTYErr(tty=True)
    monkeypatch.setattr("sys.stderr", err_tty)
    rc = cli.main(["update"])
    assert rc == int(ExitCode.PREFLIGHT_BLOCKED)
    assert f"Update agentic-venv {__version__} -> 9.9.9? [Y/n]: " in err_tty.getvalue()
    cache_doc = json.loads((av_home / "cache" / "update_check.json").read_text(encoding="utf-8"))
    assert cache_doc["declined_version"] == "9.9.9"


def test_cli_update_end_to_end_with_real_install_sh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """End-to-end offline self-update invoking the real `install.sh` into an isolated venv."""
    from test_install_script import _create_tagged_origin_from_real_source, _preseed_offline_venv

    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.3.0",))
    prefix_dir = tmp_path / "share" / "agentic-venv"
    bin_dir = tmp_path / "local_bin"
    _preseed_offline_venv(prefix_dir)

    monkeypatch.setenv("AGENTIC_VENV_HOME", str(tmp_path / "av_home"))
    monkeypatch.setenv("AGENTIC_VENV_REPO", str(origin))
    monkeypatch.delenv("AGENTIC_VENV_RELEASE_API_URL", raising=False)
    monkeypatch.setenv("AGENTIC_VENV_INSTALL_SCRIPT_URL", INSTALL_SCRIPT.resolve().as_uri())
    monkeypatch.setenv("AGENTIC_VENV_PREFIX", str(prefix_dir))
    monkeypatch.setenv("AGENTIC_VENV_INSTALL_METHOD", "venv")
    monkeypatch.setenv("AGENTIC_VENV_PYTHON", sys.executable)
    monkeypatch.setenv("AGENTIC_VENV_PIP_ARGS", "--no-build-isolation --no-deps --no-index")
    monkeypatch.setattr(updater, "is_editable_install", lambda: False)

    rc = cli.main(["update", "--yes", "--bin-dir", str(bin_dir), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    out_doc = json.loads(captured.out)
    assert out_doc["updated"] is True
    assert out_doc["target_version"] == "0.3.0"

    installed_bin = bin_dir / "agentic-venv"
    assert installed_bin.is_symlink() or installed_bin.is_file()
    ver_proc = subprocess.run(
        [str(installed_bin), "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "agentic-venv 0.3.0" in ver_proc.stdout

