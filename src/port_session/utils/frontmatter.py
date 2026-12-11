"""YAML frontmatter parser, double-quoted glob emitter, and Tier-3 Markdown fence manager."""

from __future__ import annotations

import re
from typing import Any

import yaml

_FRONTMATTER_RE = re.compile(r"\A(?:\ufeff)?---[ \t]*\r?\n([\s\S]*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE)


def parse_frontmatter(md: str) -> tuple[dict[str, Any], str]:
    """Parse optional YAML frontmatter from Markdown, returning (metadata_dict, body)."""
    m = _FRONTMATTER_RE.match(md)
    if not m:
        return {}, md

    raw_yaml = m.group(1)
    body = md[m.end() :]
    if not raw_yaml.strip():
        return {}, body

    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return {}, md

    if parsed is None:
        return {}, body
    if isinstance(parsed, dict):
        return parsed, body
    return {}, md


def _escape_dq(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def emit_frontmatter(
    meta: dict[str, Any],
    body: str,
    quote_list_keys: tuple[str, ...] = ("paths",),
) -> str:
    """Emit deterministic YAML frontmatter double-quoting glob list keys (e.g. paths:)."""
    if not meta:
        return body

    lines: list[str] = []
    for key, val in meta.items():
        if key in quote_list_keys and isinstance(val, (list, tuple)):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    lines.append(f'  - "{_escape_dq(str(item))}"')
        elif isinstance(val, str) and ("\n" not in val) and any(ch in val for ch in ("*", "{", "}", ":", "#")):
            lines.append(f'{key}: "{_escape_dq(val)}"')
        else:
            dumped = yaml.safe_dump(
                {key: val},
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
                width=10_000,
            ).rstrip("\n")
            lines.append(dumped)

    return "---\n" + "\n".join(lines) + "\n---\n" + body


render_frontmatter = emit_frontmatter


def expand_brace_globs(pattern: str) -> list[str]:
    """Recursively expand {a,b} brace expressions in file globs (SPEC-02 §2.2.B.1)."""
    # Find the first balanced top-level {...} group containing a comma
    depth = 0
    start_idx = -1
    comma_positions: list[int] = []
    for idx, ch in enumerate(pattern):
        if ch == "{":
            if depth == 0:
                start_idx = idx
                comma_positions = []
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0:
                if start_idx != -1 and comma_positions:
                    prefix = pattern[:start_idx]
                    suffix = pattern[idx + 1 :]
                    inner = pattern[start_idx + 1 : idx]
                    parts: list[str] = []
                    last = 0
                    for c_pos in comma_positions:
                        rel_pos = c_pos - (start_idx + 1)
                        parts.append(inner[last:rel_pos])
                        last = rel_pos + 1
                    parts.append(inner[last:])
                    results: list[str] = []
                    for part in parts:
                        results.extend(expand_brace_globs(f"{prefix}{part}{suffix}"))
                    return results
                start_idx = -1
        elif ch == "," and depth == 1:
            comma_positions.append(idx)
    return [pattern]


def upsert_markdown_fence(
    text: str,
    port_id: str,
    meta_kv: str,
    body: str,
    before_heading: str | None = None,
) -> str:
    """Idempotently insert or replace a Tier-3 <!-- BEGIN/END PORT-SESSION:<port_id> --> block."""
    clean_meta = meta_kv.strip()
    meta_suffix = f" {clean_meta}" if clean_meta else ""
    clean_body = body.rstrip("\r\n")
    block = f"<!-- BEGIN PORT-SESSION:{port_id}{meta_suffix} -->\n{clean_body}\n<!-- END PORT-SESSION:{port_id} -->"

    # 1. Exact port_id fence replacement
    same_id_re = re.compile(
        r"<!-- BEGIN PORT-SESSION:"
        + re.escape(port_id)
        + r"(?: [^>]*)? -->\r?\n[\s\S]*?<!-- END PORT-SESSION:"
        + re.escape(port_id)
        + r" -->"
    )
    if same_id_re.search(text):
        return same_id_re.sub(lambda _: block, text, count=1)

    # 2. Re-port idempotency: same source+session metadata under a prior port_id
    if clean_meta:
        same_meta_re = re.compile(
            r"<!-- BEGIN PORT-SESSION:([A-Za-z0-9_-]+) "
            + re.escape(clean_meta)
            + r" -->\r?\n[\s\S]*?<!-- END PORT-SESSION:\1 -->"
        )
        if same_meta_re.search(text):
            return same_meta_re.sub(lambda _: block, text, count=1)

    if not text.strip():
        return block + "\n"

    if before_heading:
        heading_re = re.compile(r"(?m)^" + re.escape(before_heading) + r"(?:[ \t]*\r?\n|\Z)")
        m_head = heading_re.search(text)
        if m_head:
            prefix = text[: m_head.start()].rstrip("\r\n")
            suffix = text[m_head.start() :]
            if prefix:
                return f"{prefix}\n\n{block}\n\n{suffix}"
            return f"{block}\n\n{suffix}"

    return f"{text.rstrip()}\n\n{block}\n"


def strip_markdown_fence(text: str, port_id: str) -> str:
    """Strip ONLY <!-- BEGIN/END PORT-SESSION:<port_id> --> while preserving user edits outside."""
    if not text:
        return ""

    had_leading_nl = text.startswith(("\n", "\r\n"))
    had_trailing_nl = text.endswith("\n")
    fence_re = re.compile(
        r"\r?\n?<!-- BEGIN PORT-SESSION:"
        + re.escape(port_id)
        + r"(?: [^>]*)? -->\r?\n[\s\S]*?<!-- END PORT-SESSION:"
        + re.escape(port_id)
        + r" -->\r?\n?"
    )
    stripped = fence_re.sub("\n", text)
    stripped = re.sub(r"\n{3,}", "\n\n", stripped)
    if not stripped.strip():
        return ""
    if not had_leading_nl:
        stripped = stripped.lstrip("\r\n")
    stripped = stripped.rstrip("\r\n")
    if had_trailing_nl:
        stripped += "\n"
    return stripped
