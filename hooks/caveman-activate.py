#!/usr/bin/env python3
"""Codex CLI SessionStart hook — activates Caveman mode and injects ruleset."""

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

SCRIPT_ROOT = Path(__file__).resolve().parent.parent
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
HARNESS_HOME = Path(os.environ.get("CODEX_HARNESS_HOME") or SCRIPT_ROOT)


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
    if env_mode in VALID_MODES:
        return env_mode

    xdg = os.environ.get("XDG_CONFIG_HOME")
    cfg_dir = os.path.join(xdg, "caveman") if xdg else os.path.expanduser("~/.config/caveman")
    cfg_path = os.path.join(cfg_dir, "config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        mode = str(cfg.get("defaultMode", "")).strip().lower()
        if mode in VALID_MODES:
            return mode
    except (OSError, ValueError, TypeError):
        pass

    return "full"


def safe_write_flag(path: str, content: str) -> None:
    try:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        if os.path.islink(parent):
            return
        try:
            if os.path.islink(path):
                return
        except OSError:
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


def load_ruleset(mode_label: str) -> str:
    skill_candidates = [
        str(HARNESS_HOME / "skills" / "caveman" / "SKILL.md"),
        str(SCRIPT_ROOT / "skills" / "caveman" / "SKILL.md"),
        str(CODEX_HOME / "skills" / "caveman" / "SKILL.md"),
        os.path.expanduser("~/.agents/skills/caveman/SKILL.md"),
    ]
    skill_text = ""
    seen: set[str] = set()
    for candidate in skill_candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                skill_text = f.read()
            break
        except OSError:
            continue

    if skill_text:
        body = re.sub(r"^---[\s\S]*?---\s*", "", skill_text)
        filtered: list[str] = []
        for line in body.splitlines():
            m_row = re.match(r"^\|\s*\*\*(\S+?)\*\*\s*\|", line)
            if m_row:
                if m_row.group(1) == mode_label:
                    filtered.append(line)
                continue
            m_ex = re.match(r"^- (\S+?):\s", line)
            if m_ex:
                if m_ex.group(1) == mode_label:
                    filtered.append(line)
                continue
            filtered.append(line)
        return f"CAVEMAN MODE ACTIVE — level: {mode_label}\n\n" + "\n".join(filtered)

    return (
        f"CAVEMAN MODE ACTIVE — level: {mode_label}\n\n"
        "Respond terse like smart caveman. All technical substance stay. Only fluff die.\n\n"
        "## Persistence\n"
        f"ACTIVE EVERY RESPONSE. Current level: **{mode_label}**. Switch: `/caveman lite|full|ultra`. "
        'Off only: "stop caveman" or "normal mode".\n\n'
        "## Rules\n"
        "Drop articles (a/an/the), filler (just/really/basically/actually/simply), pleasantries, hedging. "
        "Fragments OK. Short synonyms. Keep commands, paths, code blocks, errors, technical details verbatim.\n\n"
        "## Auto-Clarity & Boundaries\n"
        "Drop caveman for security warnings, irreversible confirmations, or when user asks to clarify. "
        "Code, commits, PR descriptions: write normal."
    )


def main() -> None:
    try:
        sys.stdin.read()
    except OSError:
        pass

    mode = get_default_mode()
    if mode == "off":
        try:
            if not os.path.islink(FLAG_PATH):
                os.unlink(FLAG_PATH)
        except OSError:
            pass
        return

    safe_write_flag(FLAG_PATH, mode)

    if mode in INDEPENDENT_MODES:
        context = f"CAVEMAN MODE ACTIVE — level: {mode}. Follow $caveman:caveman-{mode} skill."
    else:
        mode_label = "wenyan-full" if mode == "wenyan" else mode
        context = load_ruleset(mode_label)

    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
