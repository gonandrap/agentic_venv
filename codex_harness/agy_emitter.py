"""Emit Antigravity (AGY / Gemini CLI) harness bundles from normalized IR.

Stdlib-only emitter targeting both Antigravity CLI (`.agents/` / `~/.gemini/config/`)
and Gemini CLI (`.gemini/` / `~/.gemini/`) customization schemas.

Security & safety guarantees:
- Python 3 stdlib only.
- NEVER emits plaintext secrets/tokens/API keys (only `${ENV_VAR}` placeholders).
- Always validates generated TOML and JSON artifacts in memory before writing.
"""

from __future__ import annotations

import datetime
import itertools
import json
import os
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

from codex_harness.emitter import EmitResult
from codex_harness.models import (
    AgentSpec,
    BashGuardRule,
    HarnessSpec,
    HookSpec,
    InstructionBlock,
    McpServerSpec,
    RuleSpec,
    UnmappedItem,
)
from codex_harness.snapshot import materialize_embedded_skill, validate_safe_relpath

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_AGY_THEME = "ANSI"
DEFAULT_AGY_FOOTER_ITEMS: tuple[str, ...] = (
    "model",
    "context",
    "tokens",
    "cwd",
    "sandbox",
)

# Normalized IR status_line items -> Gemini CLI ui.footer.items
CODEX_TO_AGY_FOOTER_MAP: dict[str, str] = {
    "model": "model",
    "model-with-reasoning": "model",
    "context-used": "context",
    "context-remaining": "context",
    "context-window-size": "context",
    "used-tokens": "tokens",
    "total-input-tokens": "tokens",
    "total-output-tokens": "tokens",
    "current-dir": "cwd",
    "project-name": "cwd",
    "permissions": "sandbox",
    "approval-mode": "sandbox",
    "git-branch": "git",
}

# Normalized IR hook events -> Gemini CLI settings.json hook events
GEMINI_CLI_HOOK_EVENT_MAP: dict[str, str] = {
    "SessionStart": "SessionStart",
    "SessionEnd": "SessionEnd",
    "UserPromptSubmit": "BeforeAgent",
    "PreToolUse": "BeforeTool",
    "PostToolUse": "AfterTool",
    "PreCompact": "PreCompress",
    "Stop": "AfterAgent",
}

# Normalized IR hook events -> native AGY hooks.json events
# (verified against agy-customizations/docs/hooks.md)
AGY_NATIVE_HOOK_EVENT_MAP: dict[str, str] = {
    "SessionStart": "SessionStart",
    "UserPromptSubmit": "PreInvocation",
    "PreToolUse": "PreToolUse",
    "PostToolUse": "PostToolUse",
    "Stop": "Stop",
}

AGY_GROUPED_HOOK_EVENTS: frozenset[str] = frozenset({"PreToolUse", "PostToolUse"})
GEMINI_TOOL_HOOK_EVENTS: frozenset[str] = frozenset({"BeforeTool", "AfterTool"})

# Tool matcher translation (Claude / Codex tool names -> Gemini CLI & AGY native)
_GEMINI_TOOL_MATCHER_MAP: dict[str, str] = {
    "bash": "run_shell_command",
    "shell": "run_shell_command",
    "shell_tool": "run_shell_command",
    "run_command": "run_shell_command",
    "run_shell_command": "run_shell_command",
    "read": "read_file",
    "view_file": "read_file",
    "write": "write_file",
    "edit": "replace",
    "multiedit": "replace",
    "glob": "glob",
    "grep": "grep_search",
}

_AGY_NATIVE_TOOL_MATCHER_MAP: dict[str, str] = {
    "bash": "run_command",
    "shell": "run_command",
    "shell_tool": "run_command",
    "run_shell_command": "run_command",
    "run_command": "run_command",
    "read": "read_file",
    "view_file": "read_file",
    "write": "write_file",
    "edit": "edit_file",
    "multiedit": "edit_file",
}

# AGY per-file rule size cap (24,000 bytes per agy-customizations/docs/rules.md)
AGY_RULE_MAX_BYTES = 24_000

_SECRET_VALUE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AIza[0-9A-Za-z_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,})"
)


def _slugify(value: str, default: str = "item") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip().lower()).strip("-.")
    return cleaned[:64] if cleaned else default


def _yaml_scalar(value: str) -> str:
    """Safely encode a single-line YAML string using JSON double-quoting."""
    one_line = re.sub(r"\s+", " ", value).strip()
    return json.dumps(one_line, ensure_ascii=False)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_list(values: list[str], multiline_threshold: int = 4) -> str:
    if not values:
        return "[]"
    encoded = [_toml_str(v) for v in values]
    if len(values) < multiline_threshold and sum(len(s) for s in encoded) <= 72:
        return "[" + ", ".join(encoded) + "]"
    inner = ",\n".join(f"  {s}" for s in encoded)
    return f"[\n{inner},\n]"


def _safe_chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _translate_matcher(matcher: str | None, table: dict[str, str]) -> str | None:
    if not matcher or not matcher.strip():
        return None
    raw = matcher.strip()
    if raw == "*":
        return "*"
    parts = [p.strip() for p in raw.split("|") if p.strip()]
    mapped: list[str] = []
    for part in parts:
        replacement = table.get(part.lower(), part)
        if replacement not in mapped:
            mapped.append(replacement)
    return "|".join(mapped) if mapped else raw


def _map_model_to_gemini(raw_model: str | None) -> str | None:
    """Translate Codex/Claude model hints into AGY / Gemini CLI model names."""
    if not raw_model or not raw_model.strip():
        return None
    val = raw_model.strip()
    low = val.lower()
    if low.startswith("gemini-") or low == "auto":
        return val
    tokens = set(re.split(r"[^a-z0-9]+", low))
    if "flash-lite" in low or (tokens & {"luna", "haiku", "lite", "mini", "nano", "fast"}):
        return "gemini-2.5-flash-lite"
    if tokens & {"astra", "pro", "opus", "ultra", "thinking", "deep"}:
        return "gemini-2.5-pro"
    if tokens & {"sol", "sonnet", "flash", "terra"}:
        return "gemini-2.5-flash"
    return None


def _normalize_effort(raw_effort: str | None) -> str | None:
    if not raw_effort or not raw_effort.strip():
        return None
    low = raw_effort.strip().lower()
    if low in {"low", "medium", "high"}:
        return low
    if low in {"xhigh", "max", "ultra"}:
        return "high"
    return None


def _normalize_agy_theme(theme: str | None) -> str:
    if not theme or not theme.strip():
        return DEFAULT_AGY_THEME
    cleaned = theme.strip().lower().replace("_", "-")
    if cleaned in {"ansi", "dark-ansi", "light-ansi"}:
        return "ANSI"
    if cleaned == "dark":
        return "Default"
    if cleaned == "light":
        return "Default Light"
    return theme.strip()


def _resolve_agy_footer_items(status_line: list[str]) -> list[str]:
    mapped: list[str] = []
    for item in status_line:
        key = item.strip().lower()
        target = CODEX_TO_AGY_FOOTER_MAP.get(key)
        if target and target not in mapped:
            mapped.append(target)
    return mapped if mapped else list(DEFAULT_AGY_FOOTER_ITEMS)


def _truncate_utf8_lines(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    kept: list[str] = []
    total = 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if total + line_bytes > max_bytes:
            break
        kept.append(line)
        total += line_bytes
    return "".join(kept).rstrip() + "\n"


def render_rule_files(instructions: list[InstructionBlock]) -> list[tuple[str, str]]:
    """Render AGY always-on rule markdown files (filename, content) with YAML frontmatter.

    Names files ``harness-<nn>-<slug>.md`` so attaching to a project adds
    ``.gemini/rules/harness-*.md`` without clobbering existing ``AGENTS.md``,
    ``GEMINI.md``, or ``CLAUDE.md`` files.
    """
    rendered: list[tuple[str, str]] = []
    used_names: set[str] = set()

    for idx, block in enumerate(instructions, start=1):
        body = block.content.strip()
        if not body:
            continue
        title = block.title.strip() or f"Harness Rule {idx}"
        slug = _slugify(title, default=f"rule-{idx}")
        base_name = f"harness-{idx:02d}-{slug}"
        fname = f"{base_name}.md"
        counter = 2
        while fname in used_names:
            fname = f"{base_name}-{counter}.md"
            counter += 1
        used_names.add(fname)

        origin = f"{block.scope}: {block.source}" if block.source else block.scope
        description = f"{title} ({origin})"
        frontmatter = (
            "---\n"
            "trigger: always_on\n"
            f"name: {_yaml_scalar(title)}\n"
            f"description: {_yaml_scalar(description)}\n"
            "---\n\n"
        )
        full_text = f"{frontmatter}# {title}\n\n{body}\n"
        full_text = _truncate_utf8_lines(full_text, AGY_RULE_MAX_BYTES)
        rendered.append((fname, full_text))

    return rendered


def render_agent_markdown(agent: AgentSpec) -> tuple[str, str]:
    """Render an AGY / Gemini CLI agent markdown file (filename, content)."""
    safe_name = _slugify(agent.name, default="agent")
    description = agent.description.strip() or f"Custom agent {agent.name}"
    instructions = agent.developer_instructions.strip() or f"Act as {agent.name}."

    fm_lines: list[str] = [
        "---",
        f"name: {_yaml_scalar(agent.name.strip() or safe_name)}",
        f"description: {_yaml_scalar(description)}",
    ]
    gemini_model = _map_model_to_gemini(agent.model)
    if gemini_model:
        fm_lines.append(f"model: {_yaml_scalar(gemini_model)}")
    effort = _normalize_effort(agent.reasoning_effort)
    if effort:
        fm_lines.append(f"effort: {_yaml_scalar(effort)}")
    if agent.features.get("shell_tool") is False:
        fm_lines.append("disallowedTools: [run_shell_command]")
    fm_lines.append("---")

    content = "\n".join(fm_lines) + "\n\n" + instructions + "\n"
    return f"{safe_name}.md", content


def _expand_rule_prefixes(pattern: list[str | list[str]]) -> list[str]:
    """Expand a RuleSpec prefix pattern (including nested alternatives) to command prefixes."""
    if not pattern:
        return []
    slots: list[list[str]] = []
    for elem in pattern:
        if isinstance(elem, (list, tuple)):
            opts = [str(x).strip() for x in elem if str(x).strip()]
            if not opts:
                return []
            slots.append(opts)
        else:
            token = str(elem).strip()
            if not token:
                return []
            slots.append([token])

    prefixes: list[str] = []
    for combo in itertools.product(*slots):
        joined = " ".join(combo).strip()
        if joined and joined not in prefixes:
            prefixes.append(joined)
    return prefixes


def render_policies_toml(
    rules: list[RuleSpec],
    mcp_servers: list[McpServerSpec],
) -> tuple[str, int]:
    """Render AGY / Gemini CLI ``policies/harness.toml`` matching ``~/.gemini/policies/main.toml``.

    Returns ``(toml_text, rule_block_count)``.
    """
    lines: list[str] = [
        "# Antigravity (AGY / Gemini CLI) policy rules",
        "# Generated by agy-harness. Matches ~/.gemini/policies/main.toml schema.",
    ]
    rule_count = 0

    # Group shell command prefixes by (decision, justification) to keep output tidy
    decision_map = {
        "allow": ("allow", 100),
        "prompt": ("ask_user", 150),
        "forbidden": ("deny", 200),
    }

    for rule in rules:
        prefixes = _expand_rule_prefixes(rule.pattern)
        if not prefixes:
            continue
        agy_decision, priority = decision_map.get(rule.decision, ("ask_user", 150))
        lines.append("")
        if rule.source:
            lines.append(f"# Source: {rule.scope} ({rule.source})")
        lines.append("[[rule]]")
        lines.append('toolName = "run_shell_command"')
        lines.append(f"commandPrefix = {_toml_list(prefixes)}")
        lines.append(f"decision = {_toml_str(agy_decision)}")
        if rule.justification:
            lines.append(f"description = {_toml_str(rule.justification)}")
        lines.append(f"priority = {priority}")
        rule_count += 1

    # Translate MCP server tool allowlists / denylists into [[rule]] blocks
    for srv in mcp_servers:
        if srv.enabled_tools:
            lines.append("")
            lines.append(f"# MCP allowlist for {srv.name}")
            lines.append("[[rule]]")
            lines.append(f"mcpName = {_toml_str(srv.name)}")
            lines.append(f"toolName = {_toml_list(srv.enabled_tools)}")
            lines.append('decision = "allow"')
            lines.append("priority = 500")
            rule_count += 1
        if srv.disabled_tools:
            lines.append("")
            lines.append(f"# MCP denylist for {srv.name}")
            lines.append("[[rule]]")
            lines.append(f"mcpName = {_toml_str(srv.name)}")
            lines.append(f"toolName = {_toml_list(srv.disabled_tools)}")
            lines.append('decision = "deny"')
            lines.append("priority = 550")
            rule_count += 1

    if rule_count == 0:
        lines.append("# (No policy rules extracted for this harness.)")

    rendered = "\n".join(lines).rstrip() + "\n"
    tomllib.loads(rendered)
    return rendered, rule_count


def render_agy_policy_guard_script(guards: list[BashGuardRule]) -> str:
    """Generate a stdlib-only AGY PreToolUse / Gemini CLI BeforeTool policy guard script.

    Speaks the canonical AGY / Gemini CLI JSON hook protocol:
    - Reads JSON payload from stdin (supports AGY ``toolCall.args.CommandLine``,
      Gemini CLI ``tool_input.command``, and flat fallback shapes).
    - Exits 0 and writes ``{"decision": "deny", "reason": "..."}`` to stdout when
      a command matches any extracted deny glob/regex pattern.
    - Exits 0 and writes ``{"decision": "allow"}`` when safe.
    """
    serialized_rules = json.dumps(
        [
            {
                "pattern": g.pattern,
                "reason": g.reason or f"Blocked by AGY policy guard: {g.pattern}",
                "is_regex": bool(getattr(g, "is_regex", False)),
                "scope": g.scope,
                "source": g.source,
            }
            for g in guards
        ],
        indent=2,
        ensure_ascii=False,
    )
    return f'''#!/usr/bin/env python3
"""Generated AGY PreToolUse / Gemini CLI BeforeTool policy guard for deny rules."""

from __future__ import annotations

import fnmatch
import json
import re
import sys

RULES = json.loads({json.dumps(serialized_rules)})


def _extract_from_mapping(mapping: object) -> str:
    if isinstance(mapping, str):
        return mapping
    if isinstance(mapping, dict):
        for key in ("CommandLine", "command", "cmd", "script"):
            val = mapping.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def extract_command(payload: object) -> str:
    """Extract shell command from AGY PreToolUse or Gemini CLI BeforeTool payloads."""
    if not isinstance(payload, dict):
        return ""
    # 1. Native AGY PreToolUse: toolCall.args.CommandLine
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        cmd = _extract_from_mapping(tool_call.get("args"))
        if cmd:
            return cmd
    # 2. Gemini CLI BeforeTool / Claude PreToolUse: tool_input.command
    cmd = _extract_from_mapping(payload.get("tool_input"))
    if cmd:
        return cmd
    # 3. Alternate toolInput / args / top-level fallbacks
    for key in ("toolInput", "args"):
        cmd = _extract_from_mapping(payload.get(key))
        if cmd:
            return cmd
    return _extract_from_mapping(payload)


def check_command(command: str) -> str | None:
    cmd = command.strip()
    if not cmd:
        return None
    for rule in RULES:
        pat = rule["pattern"]
        if rule.get("is_regex"):
            try:
                if re.search(pat, cmd):
                    return rule["reason"]
            except re.error:
                pass
            continue
        if fnmatch.fnmatchcase(cmd, pat) or fnmatch.fnmatchcase(cmd, f"*{{pat}}*"):
            return rule["reason"]
    return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {{}}
    except (OSError, ValueError):
        sys.stdout.write(json.dumps({{"decision": "allow"}}) + "\\n")
        sys.exit(0)

    command = extract_command(payload)
    reason = check_command(command)
    if reason:
        sys.stdout.write(
            json.dumps({{"decision": "deny", "reason": reason}}, ensure_ascii=False)
            + "\\n"
        )
        sys.exit(0)

    sys.stdout.write(json.dumps({{"decision": "allow"}}) + "\\n")
    sys.exit(0)


if __name__ == "__main__":
    main()
'''


def _sanitize_arg(arg: str) -> str:
    if _SECRET_VALUE_RE.search(arg):
        return "${REDACTED_SECRET}"
    return arg


def _render_mcp_entry(srv: McpServerSpec, *, style: str) -> dict[str, Any]:
    """Render a single MCP server config dict using ``${ENV_VAR}`` placeholders only.

    ``style`` is ``"settings"`` (Gemini CLI ``settings.json``) or ``"mcp_config"``
    (AGY ``mcp_config.json``).
    """
    entry: dict[str, Any] = {}
    if srv.transport == "http" or (srv.url and not srv.command):
        if srv.url:
            if style == "settings":
                entry["httpUrl"] = srv.url
            else:
                entry["url"] = srv.url
        headers: dict[str, str] = {}
        if srv.bearer_token_env_var:
            headers["Authorization"] = f"Bearer ${{{srv.bearer_token_env_var}}}"
        for header_name, env_var in sorted(srv.env_http_headers.items()):
            headers[header_name] = f"${{{env_var}}}"
        if headers:
            entry["headers"] = headers
    else:
        if srv.command:
            entry["command"] = srv.command
        if srv.args:
            entry["args"] = [_sanitize_arg(a) for a in srv.args]
        if srv.cwd:
            entry["cwd"] = srv.cwd
        if srv.env_vars:
            entry["env"] = {var: f"${{{var}}}" for var in srv.env_vars}

    if style == "settings":
        if srv.enabled_tools:
            entry["includeTools"] = list(srv.enabled_tools)
        if srv.disabled_tools:
            entry["excludeTools"] = list(srv.disabled_tools)
        if not srv.enabled:
            entry["disabled"] = True
    return entry


def render_mcp_config_json(mcp_servers: list[McpServerSpec]) -> dict[str, Any]:
    """Render AGY-native ``mcp_config.json`` per ``agy-customizations/docs/mcp_servers.md``."""
    servers: dict[str, Any] = {}
    for srv in mcp_servers:
        if not srv.enabled:
            continue
        servers[srv.name] = _render_mcp_entry(srv, style="mcp_config")
    return {"mcpServers": servers}


def _dynamic_project_hook_cmd(script_name: str) -> str:
    """Build a dynamic hook command that resolves ``.gemini/hooks/<script>`` from any subdir."""
    return (
        'python3 "$(git rev-parse --show-toplevel 2>/dev/null || pwd)'
        f'/.gemini/hooks/{script_name}"'
    )


def _build_hooks_artifacts(
    hooks: list[HookSpec],
    bash_guards: list[BashGuardRule],
    *,
    output_hooks_dir: Path,
    bundle_hooks_dir: Path,
    vendor: str,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    list[tuple[Path, Path]],
    bool,
    list[UnmappedItem],
    int,
]:
    """Build Gemini CLI ``settings.json`` hooks, native AGY ``hooks/hooks.json``,
    builtin script copy list, policy-guard flag, and extra unmapped items.
    """
    scripts_to_copy: dict[str, tuple[Path, Path]] = {}
    extra_unmapped: list[UnmappedItem] = []

    gemini_grouped: dict[str, dict[str | None, list[dict[str, Any]]]] = {}
    agy_flat: dict[str, list[dict[str, Any]]] = {}
    agy_grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    active_hook_count = 0

    def _add_gemini_handler(
        gem_event: str,
        matcher: str | None,
        command: str,
        timeout: int,
        status_message: str | None,
    ) -> None:
        by_matcher = gemini_grouped.setdefault(gem_event, {})
        key = matcher if gem_event in GEMINI_TOOL_HOOK_EVENTS else (matcher or None)
        handlers = by_matcher.setdefault(key, [])
        handler: dict[str, Any] = {
            "type": "command",
            "command": command,
            "timeout": timeout if isinstance(timeout, int) and timeout > 0 else 10,
        }
        if status_message:
            handler["name"] = status_message
        if handler not in handlers:
            handlers.append(handler)

    def _add_agy_handler(
        agy_event: str,
        matcher: str | None,
        command: str,
        timeout: int,
    ) -> None:
        handler: dict[str, Any] = {
            "type": "command",
            "command": command,
            "timeout": timeout if isinstance(timeout, int) and timeout > 0 else 10,
        }
        if agy_event in AGY_GROUPED_HOOK_EVENTS:
            m_val = matcher or "*"
            by_matcher = agy_grouped.setdefault(agy_event, {})
            handlers = by_matcher.setdefault(m_val, [])
            if handler not in handlers:
                handlers.append(handler)
        else:
            handlers = agy_flat.setdefault(agy_event, [])
            if handler not in handlers:
                handlers.append(handler)

    for hook in hooks:
        gem_event = GEMINI_CLI_HOOK_EVENT_MAP.get(hook.event)
        agy_event = AGY_NATIVE_HOOK_EVENT_MAP.get(hook.event)

        if gem_event is None and agy_event is None:
            extra_unmapped.append(
                UnmappedItem(
                    vendor=vendor,
                    scope=hook.scope,
                    category="hooks",
                    item=f"{hook.event}:{hook.matcher or '*'}",
                    reason=(
                        f"Hook event '{hook.event}' has no Antigravity / Gemini CLI "
                        "lifecycle hook equivalent"
                    ),
                )
            )
            continue

        gem_cmd = hook.command.strip()
        agy_cmd = hook.command.strip()
        if hook.builtin_script:
            src_script = bundle_hooks_dir / hook.builtin_script
            dst_script = output_hooks_dir / hook.builtin_script
            if src_script.is_file():
                scripts_to_copy[hook.builtin_script] = (src_script, dst_script)
                gem_cmd = _dynamic_project_hook_cmd(hook.builtin_script)
                agy_cmd = f"python3 ./{hook.builtin_script}"

        if not gem_cmd:
            continue

        active_hook_count += 1
        if gem_event is not None:
            gem_matcher = (
                _translate_matcher(hook.matcher, _GEMINI_TOOL_MATCHER_MAP)
                if gem_event in GEMINI_TOOL_HOOK_EVENTS
                else hook.matcher
            )
            _add_gemini_handler(
                gem_event,
                gem_matcher,
                gem_cmd,
                hook.timeout,
                hook.status_message,
            )
        if agy_event is not None:
            agy_matcher = (
                _translate_matcher(hook.matcher, _AGY_NATIVE_TOOL_MATCHER_MAP)
                if agy_event in AGY_GROUPED_HOOK_EVENTS
                else None
            )
            _add_agy_handler(agy_event, agy_matcher, agy_cmd, hook.timeout)

    needs_policy_guard = bool(bash_guards)
    if needs_policy_guard:
        active_hook_count += 1
        _add_gemini_handler(
            "BeforeTool",
            "run_shell_command",
            _dynamic_project_hook_cmd("policy-guard.py"),
            5,
            "policy-guard",
        )
        _add_agy_handler(
            "PreToolUse",
            "run_command",
            "python3 ./policy-guard.py",
            5,
        )

    gemini_hooks_obj: dict[str, list[dict[str, Any]]] = {}
    for gem_event, by_matcher in gemini_grouped.items():
        entries: list[dict[str, Any]] = []
        for matcher, handlers in by_matcher.items():
            entry: dict[str, Any] = {}
            if matcher:
                entry["matcher"] = matcher
            entry["hooks"] = handlers
            entries.append(entry)
        gemini_hooks_obj[gem_event] = entries

    agy_hook_spec: dict[str, Any] = {}
    for agy_event, handlers in agy_flat.items():
        agy_hook_spec[agy_event] = handlers
    for agy_event, by_matcher in agy_grouped.items():
        agy_hook_spec[agy_event] = [
            {"matcher": matcher, "hooks": handlers}
            for matcher, handlers in by_matcher.items()
        ]
    agy_hooks_json: dict[str, Any] = (
        {"agy-harness": agy_hook_spec} if agy_hook_spec else {}
    )

    return (
        gemini_hooks_obj,
        agy_hooks_json,
        list(scripts_to_copy.values()),
        needs_policy_guard,
        extra_unmapped,
        active_hook_count,
    )


def render_settings_json(
    spec: HarnessSpec,
    *,
    gemini_hooks: dict[str, Any],
) -> dict[str, Any]:
    """Render AGY / Gemini CLI ``settings.json`` (UI theme/footer, MCP servers, hooks)."""
    theme = _normalize_agy_theme(spec.tui.theme)
    footer_items = _resolve_agy_footer_items(spec.tui.status_line)

    settings: dict[str, Any] = {
        "ui": {
            "theme": theme,
            "footer": {
                "hideContextPercentage": False,
                "items": footer_items,
            },
        },
        "context": {
            "fileName": ["AGENTS.md", "CONTEXT.md", "GEMINI.md"],
        },
    }

    if spec.mcp_servers:
        settings["mcpServers"] = {
            srv.name: _render_mcp_entry(srv, style="settings")
            for srv in spec.mcp_servers
        }
    else:
        settings["mcpServers"] = {}

    if gemini_hooks:
        settings["hooks"] = gemini_hooks
    else:
        settings["hooks"] = {}

    return settings


def _validate_safe_skill_name(name: str) -> str:
    cleaned = name.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned in {".", ".."}
        or ".." in Path(cleaned).parts
    ):
        raise ValueError(f"Unsafe skill name: {name!r}")
    return cleaned


def emit_agy_harness(
    spec: HarnessSpec,
    output_dir: Path,
    *,
    source_meta: dict[str, Any] | None = None,
    bundle_root: Path | None = None,
    embedded_skills: dict[str, dict[str, str]] | None = None,
    dry_run: bool = False,
) -> EmitResult:
    """Emit a complete Antigravity (AGY / Gemini CLI) harness bundle into ``output_dir``.

    When ``embedded_skills`` provides file maps for a skill name, those files
    are materialized directly under ``<output_dir>/skills/<name>/...`` (with
    strict path-traversal checks) instead of symlinking ``skill.source_path``.

    When ``dry_run=True``, all Markdown/TOML/JSON artifacts are rendered and
    validated in memory and an ``EmitResult`` plan is returned without writing.
    """
    norm = spec.normalized()
    out = Path(output_dir)
    meta_in = dict(source_meta) if source_meta else {}
    vendor = str(meta_in.get("vendor") or "both")
    project_dir = meta_in.get("project_dir")
    include_user = list(meta_in.get("include_user") or [])
    snapshot_digest = meta_in.get("snapshot_digest") or meta_in.get("digest")
    snapshot_source = meta_in.get("snapshot_source") or meta_in.get("snapshot_path")
    root = Path(bundle_root) if bundle_root is not None else REPO_ROOT

    output_hooks_dir = out / "hooks"

    # 1. Rules (always_on YAML frontmatter markdown files)
    rule_files = render_rule_files(norm.instructions)

    # 2. Skills (materialize embedded skills OR validate SKILL.md symlink)
    valid_symlink_skills: list[tuple[str, Path]] = []
    materialized_skills: dict[str, dict[str, str]] = {}
    all_skill_names: list[str] = []
    extra_unmapped: list[UnmappedItem] = []

    embedded_map = embedded_skills or {}
    for skill in norm.skills:
        safe_skill_name = _validate_safe_skill_name(skill.name)
        emb_files = embedded_map.get(skill.name)
        if isinstance(emb_files, dict) and emb_files:
            validated_map: dict[str, str] = {}
            for rel_str, text_val in sorted(emb_files.items()):
                rel_p = validate_safe_relpath(rel_str)
                validated_map[rel_p.as_posix()] = str(text_val)
            materialized_skills[safe_skill_name] = validated_map
            all_skill_names.append(safe_skill_name)
            continue

        skill_md = skill.source_path / "SKILL.md"
        if skill.source_path.is_dir() and skill_md.is_file():
            valid_symlink_skills.append((safe_skill_name, skill.source_path))
            all_skill_names.append(safe_skill_name)
        else:
            extra_unmapped.append(
                UnmappedItem(
                    vendor=skill.vendor or vendor,
                    scope=skill.scope,
                    category="skills",
                    item=skill.name,
                    reason=f"Skill directory missing valid SKILL.md: {skill.source_path}",
                )
            )

    seen_skills = set(all_skill_names)
    for raw_name, emb_files in sorted(embedded_map.items()):
        if raw_name in seen_skills or not isinstance(emb_files, dict) or not emb_files:
            continue
        safe_skill_name = _validate_safe_skill_name(raw_name)
        validated_map = {
            validate_safe_relpath(rel_str).as_posix(): str(text_val)
            for rel_str, text_val in sorted(emb_files.items())
        }
        materialized_skills[safe_skill_name] = validated_map
        all_skill_names.append(safe_skill_name)
        seen_skills.add(safe_skill_name)

    # 3. Agents (AGY markdown with YAML frontmatter)
    agent_files = [render_agent_markdown(a) for a in norm.agents]

    # 4. Policies (policies/harness.toml)
    policies_toml, policy_rule_count = render_policies_toml(
        norm.rules, norm.mcp_servers
    )

    # 5. Hooks (settings.json hooks + native hooks/hooks.json + scripts)
    (
        gemini_hooks,
        agy_hooks_json,
        builtin_copies,
        needs_policy_guard,
        hook_unmapped,
        active_hook_count,
    ) = _build_hooks_artifacts(
        norm.hooks,
        norm.bash_guards,
        output_hooks_dir=output_hooks_dir,
        bundle_hooks_dir=root / "hooks",
        vendor=vendor,
    )
    extra_unmapped.extend(hook_unmapped)

    agy_hooks_text = json.dumps(agy_hooks_json, indent=2, ensure_ascii=False) + "\n"
    json.loads(agy_hooks_text)

    policy_guard_text = (
        render_agy_policy_guard_script(norm.bash_guards) if needs_policy_guard else None
    )

    # 6. settings.json & mcp_config.json
    settings_obj = render_settings_json(norm, gemini_hooks=gemini_hooks)
    settings_text = json.dumps(settings_obj, indent=2, ensure_ascii=False) + "\n"
    json.loads(settings_text)

    mcp_config_obj = render_mcp_config_json(norm.mcp_servers)
    mcp_config_text = json.dumps(mcp_config_obj, indent=2, ensure_ascii=False) + "\n"
    json.loads(mcp_config_text)

    # 7. Manifest
    all_unmapped = [*norm.unmapped, *extra_unmapped]
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "target": "agy",
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "name": out.name,
        "vendor": vendor,
        "project_dir": str(project_dir) if project_dir is not None else None,
        "include_user": include_user,
        "counts": {
            "instructions": len(norm.instructions),
            "rules": len(rule_files),
            "skills": len(all_skill_names),
            "agents": len(agent_files),
            "policy_rules": policy_rule_count,
            "bash_guards": len(norm.bash_guards),
            "hooks": active_hook_count,
            "mcp_servers": len(norm.mcp_servers),
            "unmapped": len(all_unmapped),
        },
        "rules": [fname for fname, _ in rule_files],
        "skills": sorted(all_skill_names),
        "agents": sorted(a.name for a in norm.agents),
        "mcp_servers": sorted(m.name for m in norm.mcp_servers),
        "unmapped": [
            {
                "vendor": u.vendor,
                "scope": u.scope,
                "category": u.category,
                "item": u.item,
                "reason": u.reason,
            }
            for u in all_unmapped
        ],
    }
    if snapshot_digest:
        manifest["snapshot_digest"] = str(snapshot_digest)
    if snapshot_source:
        manifest["snapshot_source"] = str(snapshot_source)

    manifest_text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    json.loads(manifest_text)

    planned_files: list[str] = [
        "settings.json",
        "mcp_config.json",
        "policies/harness.toml",
        "hooks/hooks.json",
        "manifest.json",
    ]
    for fname, _ in rule_files:
        planned_files.append(f"rules/{fname}")
    for fname, _ in agent_files:
        planned_files.append(f"agents/{fname}")
    for _src, dst in builtin_copies:
        planned_files.append(f"hooks/{dst.name}")
    if needs_policy_guard:
        planned_files.append("hooks/policy-guard.py")
    for sname, files_map in sorted(materialized_skills.items()):
        for rel_str in sorted(files_map):
            planned_files.append(f"skills/{sname}/{rel_str}")

    planned_symlinks: dict[str, str] = {
        f"skills/{name}": str(src_path) for name, src_path in valid_symlink_skills
    }

    result = EmitResult(
        output_dir=out,
        dry_run=dry_run,
        files=planned_files,
        symlinks=planned_symlinks,
        manifest=manifest,
    )
    if dry_run:
        return result

    for sub in ("rules", "skills", "agents", "policies", "hooks"):
        (out / sub).mkdir(parents=True, exist_ok=True)

    (out / "settings.json").write_text(settings_text, encoding="utf-8")
    (out / "mcp_config.json").write_text(mcp_config_text, encoding="utf-8")
    (out / "policies" / "harness.toml").write_text(policies_toml, encoding="utf-8")
    (out / "hooks" / "hooks.json").write_text(agy_hooks_text, encoding="utf-8")

    for fname, content in rule_files:
        (out / "rules" / fname).write_text(content, encoding="utf-8")

    for fname, content in agent_files:
        (out / "agents" / fname).write_text(content, encoding="utf-8")

    for src, dst in builtin_copies:
        shutil.copy2(src, dst)
        _safe_chmod(dst, 0o755)

    if policy_guard_text is not None:
        guard_path = out / "hooks" / "policy-guard.py"
        guard_path.write_text(policy_guard_text, encoding="utf-8")
        _safe_chmod(guard_path, 0o755)

    skills_dir = out / "skills"
    for name, src_path in valid_symlink_skills:
        link = skills_dir / name
        if link.is_symlink() or link.is_file():
            link.unlink()
        elif link.is_dir():
            shutil.rmtree(link)
        os.symlink(str(src_path), str(link))

    for sname, files_map in sorted(materialized_skills.items()):
        skill_root = skills_dir / sname
        if skill_root.is_symlink() or skill_root.is_file():
            skill_root.unlink()
        elif skill_root.is_dir():
            shutil.rmtree(skill_root)
        materialize_embedded_skill(skill_root, files_map)

    (out / "manifest.json").write_text(manifest_text, encoding="utf-8")
    return result


__all__ = [
    "AGY_NATIVE_HOOK_EVENT_MAP",
    "AGY_RULE_MAX_BYTES",
    "DEFAULT_AGY_FOOTER_ITEMS",
    "DEFAULT_AGY_THEME",
    "GEMINI_CLI_HOOK_EVENT_MAP",
    "emit_agy_harness",
    "render_agent_markdown",
    "render_agy_policy_guard_script",
    "render_mcp_config_json",
    "render_policies_toml",
    "render_rule_files",
    "render_settings_json",
]
