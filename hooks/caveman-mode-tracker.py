#!/usr/bin/env python3
"""Codex CLI UserPromptSubmit hook — tracks and reinforces Caveman mode."""

import json
import os
import re
import sys
import time
from pathlib import Path

VALID_MODES = {
    "off",
    "lite",
    "full",
    "ultra",
    "wenyan-lite",
    "wenyan",
    "wenyan-full",
    "wenyan-ultra",
    "commit",
    "review",
    "compress",
}
INDEPENDENT_MODES = {"commit", "review", "compress"}
MAX_FLAG_BYTES = 64

SCRIPT_ROOT = Path(__file__).resolve().parent.parent
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


def _resolve_state_dir() -> Path:
    env_state = os.environ.get("CODEX_HARNESS_STATE_DIR")
    if env_state:
        return Path(env_state)
    env_harness = os.environ.get("CODEX_HARNESS_HOME")
    if env_harness:
        return Path(env_harness)
    # In bundle layout, keep state inside the bundle root (never touch ~/.codex).
    if (SCRIPT_ROOT / "bin" / "codex-harness").exists() or (SCRIPT_ROOT / "profiles").is_dir():
        return SCRIPT_ROOT
    # When promoted (e.g. ~/.codex/hooks/), prefer $CODEX_HOME if set, else SCRIPT_ROOT.
    env_codex = os.environ.get("CODEX_HOME")
    if env_codex:
        return Path(env_codex)
    return SCRIPT_ROOT if SCRIPT_ROOT.is_dir() else CODEX_HOME


STATE_DIR = _resolve_state_dir()
FLAG_PATH = str(STATE_DIR / ".caveman-active")


def get_default_mode() -> str:
    env_mode = (os.environ.get("CAVEMAN_DEFAULT_MODE") or "").strip().lower()
    if env_mode in VALID_MODES and env_mode != "off":
        return env_mode
    return "full"


def safe_write_flag(path: str, content: str) -> None:
    try:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        if os.path.islink(parent):
            return
        if os.path.islink(path):
            return
        tmp_path = os.path.join(parent, f".caveman-active.{os.getpid()}.{int(time.time() * 1000)}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            os.write(fd, (content + "\n").encode("utf-8"))
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
    except OSError:
        pass


def safe_unlink_flag(path: str) -> None:
    try:
        if not os.path.islink(path):
            os.unlink(path)
    except OSError:
        pass


def safe_read_flag(path: str) -> str | None:
    try:
        st = os.lstat(path)
        if os.path.islink(path) or not os.path.isfile(path):
            return None
        if st.st_size > MAX_FLAG_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            raw = os.read(fd, MAX_FLAG_BYTES).decode("utf-8", errors="ignore").strip().lower()
        finally:
            os.close(fd)
        return raw if raw in VALID_MODES else None
    except OSError:
        return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        return

    if not isinstance(data, dict):
        return

    prompt = str(data.get("prompt") or data.get("user_prompt") or "").strip().lower()

    # Check explicit /caveman or $caveman commands
    cmd_match = re.match(r"^[/$](caveman(?:-[a-z]+)?)(?:\s+(\S+))?", prompt)
    if cmd_match:
        cmd = cmd_match.group(1)
        arg = (cmd_match.group(2) or "").strip()
        mode: str | None = None
        if cmd == "caveman-commit":
            mode = "commit"
        elif cmd == "caveman-review":
            mode = "review"
        elif cmd == "caveman-compress":
            mode = "compress"
        elif cmd == "caveman":
            if arg in {"off", "stop", "disable", "normal"}:
                mode = "off"
            elif arg in VALID_MODES:
                mode = arg
            else:
                mode = get_default_mode()

        if mode == "off":
            safe_unlink_flag(FLAG_PATH)
        elif mode:
            safe_write_flag(FLAG_PATH, mode)
    else:
        # Natural language deactivation takes precedence
        deact = bool(
            re.search(r"\b(stop|disable|deactivate|turn off)\b.*\bcaveman\b", prompt)
            or re.search(r"\bcaveman\b.*\b(stop|disable|deactivate|turn off)\b", prompt)
            or re.search(r"\bnormal mode\b", prompt)
        )
        act = bool(
            re.search(r"\b(activate|enable|turn on|start|talk like)\b.*\bcaveman\b", prompt)
            or re.search(r"\bcaveman\b.*\b(mode|activate|enable|turn on|start)\b", prompt)
        )
        if deact:
            safe_unlink_flag(FLAG_PATH)
        elif act:
            lvl = re.search(r"\b(lite|full|ultra)\b", prompt)
            safe_write_flag(FLAG_PATH, lvl.group(1) if lvl else get_default_mode())

    active = safe_read_flag(FLAG_PATH)
    if active and active != "off" and active not in INDEPENDENT_MODES:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": (
                            f"CAVEMAN MODE ACTIVE ({active}). "
                            "Drop articles/filler/pleasantries/hedging. Fragments OK. "
                            "Code/commits/security/paths/commands: keep verbatim."
                        ),
                    }
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
