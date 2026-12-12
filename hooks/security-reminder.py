#!/usr/bin/env python3
"""Codex CLI PostToolUse hook — fast zero-dependency security footgun reminder."""

import json
import re
import sys

RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "eval",
        re.compile(r"(?<![.\w])eval\s*\("),
        "`eval(...)` detected — avoid dynamic code evaluation on untrusted input.",
    ),
    (
        "exec",
        re.compile(r"(?<![.\w])exec\s*\("),
        "`exec(...)` detected — avoid dynamic code execution on untrusted input.",
    ),
    (
        "os_system",
        re.compile(r"\bos\.system\s*\("),
        "`os.system(...)` detected — prefer `subprocess.run([...], shell=False)` to avoid shell injection.",
    ),
    (
        "shell_true",
        re.compile(r"\bshell\s*=\s*True\b"),
        "`shell=True` detected — prefer argument list with `shell=False` to avoid shell injection.",
    ),
    (
        "pickle",
        re.compile(r"\bpickle\.loads?\s*\("),
        "`pickle.load/loads(...)` detected — untrusted pickle data enables arbitrary code execution.",
    ),
    (
        "yaml_load",
        re.compile(r"\byaml\.load\s*\((?![^)\n]*(?:SafeLoader|CSafeLoader|BaseLoader))"),
        "`yaml.load(...)` without SafeLoader detected — use `yaml.safe_load(...)`.",
    ),
    (
        "dangerously_set_inner_html",
        re.compile(r"\bdangerouslySetInnerHTML\b"),
        "`dangerouslySetInnerHTML` detected — verify HTML is sanitized to prevent XSS.",
    ),
    (
        "private_key",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
        "Hardcoded private key header detected — never commit private keys or secrets.",
    ),
]


def _extract_added_lines(text: str) -> str:
    """For apply_patch / unified diffs, scan only added lines to avoid noise."""
    lines = text.splitlines()
    if any(
        line.startswith(("*** Begin Patch", "*** Update File:", "*** Add File:", "@@"))
        for line in lines[:20]
    ):
        added = [
            line[1:]
            for line in lines
            if line.startswith("+") and not line.startswith("+++ ")
        ]
        return "\n".join(added)
    return text


def _extract_texts(tool_name: str, tool_input) -> list[str]:
    texts: list[str] = []
    if isinstance(tool_input, str):
        texts.append(_extract_added_lines(tool_input))
        return texts
    if not isinstance(tool_input, dict):
        return texts

    for key in ("command", "patch", "input", "diff"):
        val = tool_input.get(key)
        if isinstance(val, str):
            texts.append(_extract_added_lines(val))

    for key in ("content", "text", "new_string", "new_source"):
        val = tool_input.get(key)
        if isinstance(val, str):
            texts.append(val)

    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict) and isinstance(item.get("new_string"), str):
                texts.append(item["new_string"])

    return texts


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        return

    if not isinstance(data, dict):
        return

    tool_name = str(data.get("tool_name") or "")
    texts = _extract_texts(tool_name, data.get("tool_input"))
    if not texts:
        return

    combined = "\n".join(texts)
    if not combined.strip():
        return

    warnings: list[str] = []
    for _rule_id, pattern, message in RULES:
        if pattern.search(combined):
            warnings.append(message)

    if warnings:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": "Security reminder:\n- " + "\n- ".join(warnings),
                    }
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
