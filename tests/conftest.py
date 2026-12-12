"""Hermetic test fixtures for port-session."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


@pytest.fixture(autouse=True)
def hermetic_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolate HOME, vendor config dirs, git config, and vendor CLI binaries per test."""
    home = tmp_path / "hermetic_home"
    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    claude_tmpdir = tmp_path / "claude_tmp"
    gemini_dir = home / ".gemini"
    port_home = home / ".port_session"
    mock_bin = tmp_path / "mock_bin"

    for d in (home, claude_dir, codex_dir, claude_tmpdir, gemini_dir, port_home):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    mock_bin.mkdir(parents=True, exist_ok=True)

    # Create deterministic offline CLI shims so host binaries are never invoked.
    _write_executable(
        mock_bin / "claude",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then\n'
        '  echo "2.1.7 (Claude Code)"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    _write_executable(
        mock_bin / "codex",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-V" ]; then\n'
        '  echo "codex-cli 0.174.0"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    _write_executable(
        mock_bin / "agy",
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ] || [ "$1" = "-v" ]; then\n'
        '  echo "agy 1.5.29"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "plugin" ] && [ "$2" = "validate" ]; then\n'
        '  echo \'{"valid": true, "errors": []}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )

    orig_path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin")
    monkeypatch.setenv("PATH", f"{mock_bin}{os.pathsep}{orig_path}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGENTIC_VENV_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(claude_tmpdir))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "ps")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "ps@local")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "ps")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "ps@local")
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "")

    return {
        "home": home,
        "claude_dir": claude_dir,
        "codex_dir": codex_dir,
        "claude_tmpdir": claude_tmpdir,
        "gemini_dir": gemini_dir,
        "port_home": port_home,
        "mock_bin": mock_bin,
    }


def git_run(cwd: Path | str, *args: str) -> str:
    """Run a hermetic git command for test repository setup."""
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env.setdefault("GIT_AUTHOR_NAME", "ps")
    env.setdefault("GIT_AUTHOR_EMAIL", "ps@local")
    env.setdefault("GIT_COMMITTER_NAME", "ps")
    env.setdefault("GIT_COMMITTER_EMAIL", "ps@local")
    proc = subprocess.run(
        ["git", "-c", "user.name=ps", "-c", "user.email=ps@local", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()
