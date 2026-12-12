#!/usr/bin/env python3
"""Codex CLI PreToolUse(Bash) guard for ~/contribution personal identity rules.

Active ONLY when cwd is inside $CODEX_HARNESS_ISOLATED_ROOT (default: ~/contribution).
Blocks:
- --no-verify
- git commit ... -n (or combined short flags containing n, e.g. -an)
- core.hooksPath overrides
- direct /opt/homebrew/bin/gh or /opt/homebrew/Cellar/gh invocations
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

CONTRIB_ROOT = os.path.realpath(
    os.environ.get("CODEX_HARNESS_ISOLATED_ROOT", str(Path.home() / "contribution"))
)

DIRECT_GH_RE = re.compile(r"/opt/homebrew/(?:bin/gh|Cellar/gh)(?:\b|/)")
HOOKS_PATH_RE = re.compile(r"core\.hookspath", re.IGNORECASE)
NO_VERIFY_RE = re.compile(r"(?:^|[\s;|&()])--no-verify(?=$|[\s;|&()=])")


def _in_contribution(cwd: str) -> bool:
    if not cwd:
        return False
    try:
        real = os.path.realpath(cwd)
    except OSError:
        real = os.path.abspath(cwd)
    return real == CONTRIB_ROOT or real.startswith(CONTRIB_ROOT + os.sep)


def _extract_command(tool_input) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        for key in ("command", "cmd", "script"):
            val = tool_input.get(key)
            if isinstance(val, str):
                return val
    return ""


def _split_shell_segments(command: str) -> list[list[str]]:
    """Split shell command into rough token segments on control operators."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";|&")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = command.split()

    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in {";", "&&", "||", "|", "&"}:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _has_no_verify_flag(command: str) -> bool:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";|&")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return bool(NO_VERIFY_RE.search(command))

    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in {"-m", "-F", "-t", "--message", "--file", "--author", "--date", "--template"}:
            skip_next = True
            continue
        if tok == "--no-verify":
            return True
    return False


def _has_git_commit_short_n(command: str) -> bool:
    for seg in _split_shell_segments(command):
        git_idx = None
        for i, tok in enumerate(seg):
            if os.path.basename(tok) == "git":
                git_idx = i
                break
        if git_idx is None:
            continue

        commit_idx = None
        i = git_idx + 1
        while i < len(seg):
            t = seg[i]
            if t in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}:
                i += 2
                continue
            if t.startswith("-"):
                i += 1
                continue
            if t == "commit":
                commit_idx = i
            break

        if commit_idx is None:
            continue

        i = commit_idx + 1
        while i < len(seg):
            t = seg[i]
            if t == "--":
                break
            if t in {
                "-m",
                "-F",
                "-c",
                "-C",
                "-t",
                "--message",
                "--file",
                "--author",
                "--date",
                "--template",
                "--cleanup",
                "--reuse-message",
                "--reedit-message",
                "--fixup",
                "--squash",
            }:
                i += 2
                continue
            if t == "-n":
                return True
            if t.startswith("-") and not t.startswith("--") and len(t) > 1:
                for ch in t[1:]:
                    if ch in {"m", "F", "c", "C", "t", "S", "u"}:
                        break
                    if ch == "n":
                        return True
            i += 1
    return False


def check_violation(command: str) -> str | None:
    if DIRECT_GH_RE.search(command):
        return (
            "Blocked by ~/contribution guard: direct /opt/homebrew/{bin,Cellar}/gh invocation "
            "bypasses the personal identity shim. Use `gh` from PATH instead."
        )
    if HOOKS_PATH_RE.search(command):
        return (
            "Blocked by ~/contribution guard: overriding core.hooksPath is forbidden "
            "(personal git hooks enforce personal identity)."
        )
    if _has_no_verify_flag(command):
        return (
            "Blocked by ~/contribution guard: --no-verify is forbidden "
            "(do not bypass personal pre-commit/pre-push hooks)."
        )
    if _has_git_commit_short_n(command):
        return (
            "Blocked by ~/contribution guard: `git commit -n` is forbidden "
            "(do not bypass personal pre-commit hooks)."
        )
    return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        sys.exit(0)

    if not isinstance(data, dict):
        sys.exit(0)

    cwd = str(data.get("cwd") or "")
    if not _in_contribution(cwd):
        sys.exit(0)

    command = _extract_command(data.get("tool_input"))
    if not command:
        sys.exit(0)

    reason = check_violation(command)
    if reason:
        sys.stderr.write(reason + "\n")
        sys.exit(2)

    sys.exit(0)


if __name__ == "__main__":
    main()
