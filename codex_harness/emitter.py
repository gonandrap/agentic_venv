"""Emit --strict-config-valid OpenAI Codex CLI 0.174.0 harness bundles from IR."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from codex_harness.models import (
    DEFAULT_APPROVAL_POLICY,
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_SANDBOX_MODE,
    DEFAULT_STATUS_LINE,
    DEFAULT_TUI_THEME,
    DEFAULT_WEB_SEARCH,
    SUPPORTED_HOOK_EVENTS,
    AgentSpec,
    BashGuardRule,
    HarnessSpec,
    HookSpec,
    InstructionBlock,
    McpServerSpec,
    RuleSpec,
)
from codex_harness.snapshot import materialize_embedded_skill, validate_safe_relpath

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_STATUSLINE_ITEMS: frozenset[str] = frozenset(
    {
        "model",
        "model-with-reasoning",
        "reasoning",
        "current-dir",
        "project-name",
        "hostname",
        "git-branch",
        "pull-request-number",
        "branch-changes",
        "run-state",
        "permissions",
        "approval-mode",
        "context-remaining",
        "context-used",
        "five-hour-limit",
        "weekly-limit",
        "codex-version",
        "context-window-size",
        "used-tokens",
        "total-input-tokens",
        "total-output-tokens",
        "thread-credits",
        "estimated-thread-cost",
        "thread-id",
        "fast-mode",
        "daybreak",
        "raw-output",
        "thread-name",
        "thread-title",
        "workspace-headline",
        "task-progress",
        "profile",
        "provider",
    }
)

WORK_SCOPED_MCPS: frozenset[str] = frozenset(
    {
        "atlassian",
        "atlassian-rovo-mcp-server",
        "gcloud",
        "observability",
        "developer-knowledge",
    }
)

VALID_DECISIONS: frozenset[str] = frozenset({"allow", "prompt", "forbidden"})


@dataclass
class EmitResult:
    """Structured result (or dry-run plan) returned by ``emit_harness``."""

    output_dir: Path
    dry_run: bool
    files: list[str] = field(default_factory=list)
    symlinks: dict[str, str] = field(default_factory=dict)
    manifest: dict[str, Any] = field(default_factory=dict)


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_multiline_str(value: str) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    # Escape backslashes and any triple double-quote sequences inside multiline string
    escaped = normalized.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    # Also avoid trailing double quote merging with closing delimiter
    if escaped.endswith('"'):
        escaped = escaped[:-1] + '\\"'
    # Escape non-tab/newline control chars
    escaped = re.sub(
        r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
        lambda m: f"\\u{ord(m.group(0)):04x}",
        escaped,
    )
    return f'"""\n{escaped}\n"""'


def _toml_list(values: list[str], multiline_threshold: int = 4) -> str:
    if not values:
        return "[]"
    encoded = [_toml_str(v) for v in values]
    if len(values) < multiline_threshold and sum(len(s) for s in encoded) <= 72:
        return "[" + ", ".join(encoded) + "]"
    inner = ",\n".join(f"  {s}" for s in encoded)
    return f"[\n{inner},\n]"


def _toml_inline_table(mapping: dict[str, str]) -> str:
    pairs = [f"{_toml_key(k)} = {_toml_str(v)}" for k, v in mapping.items()]
    return "{ " + ", ".join(pairs) + " }"


def _starlark_pattern(pattern: list[str | list[str]]) -> str:
    parts: list[str] = []
    for elem in pattern:
        if isinstance(elem, list):
            inner = ", ".join(json.dumps(str(x), ensure_ascii=False) for x in elem)
            parts.append(f"[{inner}]")
        else:
            parts.append(json.dumps(str(elem), ensure_ascii=False))
    return "[" + ", ".join(parts) + "]"


def _normalize_theme(theme: str | None) -> str:
    if not theme:
        return DEFAULT_TUI_THEME
    cleaned = theme.strip().lower().replace("_", "-").replace(" ", "-")
    if cleaned in {"dark-ansi", "light-ansi", "ansi"}:
        return "ansi"
    return cleaned


def _resolve_status_line(items: list[str]) -> list[str]:
    valid = [item for item in items if item in VALID_STATUSLINE_ITEMS]
    return valid if valid else list(DEFAULT_STATUS_LINE)


def format_instructions_markdown(instructions: list[InstructionBlock]) -> str:
    """Render ordered user -> project instructions with clear origin headers."""
    if not instructions:
        return ""
    sections: list[str] = []
    for block in instructions:
        body = block.content.strip()
        if not body:
            continue
        title = block.title.strip() or block.source or "Instructions"
        origin = f"{block.scope}: {block.source}" if block.source else block.scope
        sections.append(f"## {title} ({origin})\n{body}")
    return "\n\n".join(sections)


def _render_mcp_server(srv: McpServerSpec, force_disable: bool = False) -> str:
    lines: list[str] = [f"[mcp_servers.{_toml_key(srv.name)}]"]
    if srv.transport == "http" or (srv.url and not srv.command):
        if srv.url:
            lines.append(f"url = {_toml_str(srv.url)}")
        if srv.bearer_token_env_var:
            lines.append(
                f"bearer_token_env_var = {_toml_str(srv.bearer_token_env_var)}"
            )
        if srv.env_http_headers:
            lines.append(
                f"env_http_headers = {_toml_inline_table(srv.env_http_headers)}"
            )
    else:
        if srv.command:
            lines.append(f"command = {_toml_str(srv.command)}")
        if srv.args:
            lines.append(f"args = {_toml_list(srv.args)}")
        if srv.cwd:
            lines.append(f"cwd = {_toml_str(srv.cwd)}")
        if srv.env_vars:
            lines.append(f"env_vars = {_toml_list(srv.env_vars)}")

    if srv.enabled_tools:
        lines.append(f"enabled_tools = {_toml_list(srv.enabled_tools)}")
    if srv.disabled_tools:
        lines.append(f"disabled_tools = {_toml_list(srv.disabled_tools)}")

    effective_enabled = False if force_disable else srv.enabled
    if not effective_enabled:
        lines.append("enabled = false")
    lines.append("required = false")
    return "\n".join(lines)


def render_project_config_toml(
    spec: HarnessSpec,
    *,
    profile: str = "default",
) -> str:
    """Render project-safe profiles/<profile>.config.toml (no status_line_provider/notify)."""
    is_contrib = profile == "contribution"
    model = "gpt-6.2-astra" if is_contrib else (spec.model or DEFAULT_MODEL)
    effort = spec.reasoning_effort or DEFAULT_REASONING_EFFORT
    approval = spec.approval_policy or DEFAULT_APPROVAL_POLICY
    sandbox = spec.sandbox_mode or DEFAULT_SANDBOX_MODE
    web_search = spec.web_search or DEFAULT_WEB_SEARCH

    lines: list[str] = [
        f"# OpenAI Codex CLI 0.174.0 project-level harness configuration (profile: {profile})",
        "# Generated by codex-harness. Validated with: codex app-server --strict-config --print-startup-config",
        "# Note: instructions live in developer_instructions so repo CLAUDE.md / AGENTS.md is never shadowed.",
        "",
        f"model = {_toml_str(model)}",
        f"model_reasoning_effort = {_toml_str(effort)}",
        f"approval_policy = {_toml_str(approval)}",
        f"sandbox_mode = {_toml_str(sandbox)}",
        f"web_search = {_toml_str(web_search)}",
        "",
        "project_doc_max_bytes = 65536",
        'project_doc_fallback_filenames = ["CLAUDE.md", "GEMINI.md"]',
    ]

    instr_md = format_instructions_markdown(spec.instructions)
    if instr_md:
        lines.extend(["", f"developer_instructions = {_toml_multiline_str(instr_md)}"])

    lines.extend(
        [
            "",
            "[sandbox_workspace_write]",
            "network_access = false",
            "",
            "[features]",
            "hooks = true",
            "guardian_approval = true",
        ]
    )
    for feat_k, feat_v in sorted(spec.features.items()):
        if feat_k in {"hooks", "guardian_approval", "tui_extensions_statusline"}:
            continue
        lines.append(f"{_toml_key(feat_k)} = {'true' if feat_v else 'false'}")

    theme = _normalize_theme(spec.tui.theme)
    status_line = _resolve_status_line(spec.tui.status_line)
    lines.extend(
        [
            "",
            "[tui]",
            f"theme = {_toml_str(theme)}",
            f"status_line = {_toml_list(status_line, multiline_threshold=3)}",
            "status_line_use_colors = true",
            'terminal_title = ["spinner", "project"]',
            "",
            "[agents]",
            "max_concurrent_threads_per_session = 6",
            'default_subagent_model = "gpt-6-luna"',
            'default_subagent_reasoning_effort = "medium"',
            "interrupt_message = true",
        ]
    )

    if spec.mcp_servers:
        lines.extend(
            [
                "",
                "# --- MCP Servers (all required = false so missing auth/env never blocks startup) ---",
            ]
        )
        for srv in spec.mcp_servers:
            force_disable = is_contrib and srv.name in WORK_SCOPED_MCPS
            lines.extend(["", _render_mcp_server(srv, force_disable=force_disable)])

    rendered = "\n".join(lines).rstrip() + "\n"
    tomllib.loads(rendered)
    return rendered


def render_user_promote_config_toml(
    spec: HarnessSpec,
    *,
    statusline_server_path: Path,
) -> str:
    """Render user-promote/config.toml (supports custom MCP statusline when enabled)."""
    model = spec.model or DEFAULT_MODEL
    effort = spec.reasoning_effort or DEFAULT_REASONING_EFFORT
    approval = spec.approval_policy or DEFAULT_APPROVAL_POLICY
    sandbox = spec.sandbox_mode or DEFAULT_SANDBOX_MODE
    web_search = spec.web_search or DEFAULT_WEB_SEARCH

    lines: list[str] = [
        "# OpenAI Codex CLI 0.174.0 user configuration",
        "# Generated by codex-harness. Validated with: codex app-server --strict-config --print-startup-config",
        "",
        f"model = {_toml_str(model)}",
        f"model_reasoning_effort = {_toml_str(effort)}",
        f"approval_policy = {_toml_str(approval)}",
        f"sandbox_mode = {_toml_str(sandbox)}",
        f"web_search = {_toml_str(web_search)}",
        "",
        "project_doc_max_bytes = 65536",
        'project_doc_fallback_filenames = ["CLAUDE.md", "GEMINI.md"]',
        "",
        "[sandbox_workspace_write]",
        "network_access = false",
        "",
        "[features]",
        "hooks = true",
        "guardian_approval = true",
    ]
    if spec.tui.use_custom_statusline:
        lines.append("tui_extensions_statusline = true")
    for feat_k, feat_v in sorted(spec.features.items()):
        if feat_k in {"hooks", "guardian_approval", "tui_extensions_statusline"}:
            continue
        lines.append(f"{_toml_key(feat_k)} = {'true' if feat_v else 'false'}")

    theme = _normalize_theme(spec.tui.theme)
    status_line = _resolve_status_line(spec.tui.status_line)
    lines.extend(
        [
            "",
            "[tui]",
            f"theme = {_toml_str(theme)}",
            f"status_line = {_toml_list(status_line, multiline_threshold=3)}",
            "status_line_use_colors = true",
            'terminal_title = ["spinner", "project"]',
            "screen_reader_detection_done = true",
        ]
    )
    if spec.tui.use_custom_statusline:
        lines.extend(
            [
                "",
                "[tui.status_line_provider]",
                'server = "codex-statusline"',
                'tool = "statusline"',
            ]
        )

    lines.extend(
        [
            "",
            "[agents]",
            "max_concurrent_threads_per_session = 6",
            'default_subagent_model = "gpt-6-luna"',
            'default_subagent_reasoning_effort = "medium"',
            "interrupt_message = true",
        ]
    )

    if spec.tui.use_custom_statusline or spec.mcp_servers:
        lines.extend(
            [
                "",
                "# --- MCP Servers (all required = false so missing auth/env never blocks startup) ---",
            ]
        )

    if spec.tui.use_custom_statusline:
        lines.extend(
            [
                "",
                "[mcp_servers.codex-statusline]",
                'command = "python3"',
                f"args = {_toml_list(['-u', str(statusline_server_path)])}",
                "required = false",
            ]
        )

    for srv in spec.mcp_servers:
        if srv.name == "codex-statusline" and spec.tui.use_custom_statusline:
            continue
        lines.extend(["", _render_mcp_server(srv)])

    rendered = "\n".join(lines).rstrip() + "\n"
    tomllib.loads(rendered)
    return rendered


def render_user_promote_contribution_toml(spec: HarnessSpec) -> str:
    """Render Config Profile V2 overlay user-promote/contribution.config.toml."""
    effort = spec.reasoning_effort or DEFAULT_REASONING_EFFORT
    approval = spec.approval_policy or DEFAULT_APPROVAL_POLICY
    sandbox = spec.sandbox_mode or DEFAULT_SANDBOX_MODE
    web_search = spec.web_search or DEFAULT_WEB_SEARCH

    lines: list[str] = [
        "# OpenAI Codex CLI 0.174.0 Config Profile V2: codex -p contribution",
        "# Layers on top of config.toml for isolated personal ~/contribution repos.",
        "",
        'model = "gpt-6.2-astra"',
        f"model_reasoning_effort = {_toml_str(effort)}",
        f"approval_policy = {_toml_str(approval)}",
        f"sandbox_mode = {_toml_str(sandbox)}",
        f"web_search = {_toml_str(web_search)}",
        "",
        "[sandbox_workspace_write]",
        "network_access = false",
    ]

    work_mcps = [srv.name for srv in spec.mcp_servers if srv.name in WORK_SCOPED_MCPS]
    if work_mcps:
        lines.extend(["", "# Disable work-scoped MCP servers in personal contribution sessions"])
        for name in work_mcps:
            lines.extend(["", f"[mcp_servers.{_toml_key(name)}]", "enabled = false"])

    rendered = "\n".join(lines).rstrip() + "\n"
    tomllib.loads(rendered)
    return rendered


def render_agents_md(spec: HarnessSpec) -> str:
    """Render user-promote/AGENTS.md from merged instructions."""
    body = format_instructions_markdown(spec.instructions)
    if not body:
        return "# Codex Harness Instructions\n"
    return f"# Codex Harness Instructions\n\n{body}\n"


def render_rules_starlark(rules: list[RuleSpec]) -> str:
    """Render valid Starlark execpolicy rules/default.rules."""
    lines: list[str] = [
        "# OpenAI Codex CLI 0.174.0 execpolicy rules",
        "# Generated by codex-harness.",
    ]
    if not rules:
        lines.append("# (No prefix_rule entries extracted for this harness.)")
        return "\n".join(lines) + "\n"

    for rule in rules:
        if not rule.pattern:
            continue
        decision = rule.decision if rule.decision in VALID_DECISIONS else "prompt"
        lines.append("")
        if rule.source:
            lines.append(f"# Source: {rule.scope} ({rule.source})")
        lines.append("prefix_rule(")
        lines.append(f"    pattern = {_starlark_pattern(rule.pattern)},")
        lines.append(f"    decision = {json.dumps(decision)},")
        if rule.justification:
            lines.append(
                f"    justification = {json.dumps(rule.justification, ensure_ascii=False)},"
            )
        if rule.match:
            match_items = ", ".join(json.dumps(m, ensure_ascii=False) for m in rule.match)
            lines.append(f"    match = [{match_items}],")
        if rule.not_match:
            nm_items = ", ".join(json.dumps(m, ensure_ascii=False) for m in rule.not_match)
            lines.append(f"    not_match = [{nm_items}],")
        lines.append(")")
    return "\n".join(lines) + "\n"


def render_agent_toml(agent: AgentSpec) -> tuple[str, str]:
    """Render a standalone Codex 0.174.0 agent TOML (filename, content).

    Never emits unsupported keys such as sandbox_mode, approval_policy, or isolation.
    """
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", agent.name.strip()).strip("-") or "agent"
    description = agent.description.strip() or f"Custom agent {agent.name}"
    instructions = agent.developer_instructions.strip() or f"Act as {agent.name}."

    lines: list[str] = [
        f"name = {_toml_str(agent.name)}",
        f"description = {_toml_str(description)}",
    ]
    if agent.model:
        lines.append(f"model = {_toml_str(agent.model)}")
    if agent.reasoning_effort:
        lines.append(f"model_reasoning_effort = {_toml_str(agent.reasoning_effort)}")

    lines.extend(["", f"developer_instructions = {_toml_multiline_str(instructions)}"])

    if agent.features:
        lines.extend(["", "[features]"])
        for k, v in sorted(agent.features.items()):
            lines.append(f"{_toml_key(k)} = {'true' if v else 'false'}")

    rendered = "\n".join(lines).rstrip() + "\n"
    tomllib.loads(rendered)
    return f"{safe_name}.toml", rendered


def render_policy_guard_script(guards: list[BashGuardRule]) -> str:
    """Generate a stdlib-only PreToolUse(Bash) hook enforcing BashGuardRule globs/regexes."""
    serialized_rules = json.dumps(
        [
            {
                "pattern": g.pattern,
                "reason": g.reason or f"Blocked by policy guard: {g.pattern}",
                "scope": g.scope,
                "source": g.source,
                "is_regex": bool(g.is_regex),
            }
            for g in guards
        ],
        ensure_ascii=False,
    )
    return f'''#!/usr/bin/env python3
"""Generated Codex CLI PreToolUse(Bash) policy guard for mid-command deny rules."""

from __future__ import annotations

import fnmatch
import json
import re
import sys

RULES = json.loads({json.dumps(serialized_rules)})


def _extract_command(tool_input) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        for key in ("command", "cmd", "script"):
            val = tool_input.get(key)
            if isinstance(val, str):
                return val
    return ""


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
                continue
        elif fnmatch.fnmatchcase(cmd, pat) or fnmatch.fnmatchcase(cmd, f"*{{pat}}*"):
            return rule["reason"]
    return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {{}}
    except (OSError, ValueError):
        sys.exit(0)

    if not isinstance(payload, dict):
        sys.exit(0)

    command = _extract_command(payload.get("tool_input"))
    reason = check_command(command)
    if reason:
        sys.stderr.write(reason + "\\n")
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
'''


def _build_hooks_payload(
    hooks: list[HookSpec],
    bash_guards: list[BashGuardRule],
    output_hooks_dir: Path,
    bundle_hooks_dir: Path,
) -> tuple[dict[str, Any], list[tuple[Path, Path]], bool]:
    """Assemble hooks.json data, list of (src, dst) builtin scripts to copy, and needs_policy_guard."""
    scripts_to_copy: dict[str, tuple[Path, Path]] = {}
    grouped: dict[str, dict[str | None, list[dict[str, Any]]]] = {}
    supported_set = set(SUPPORTED_HOOK_EVENTS)

    def _add_handler(
        event: str,
        matcher: str | None,
        command: str,
        timeout: int,
        status_message: str | None,
    ) -> None:
        if event not in supported_set or not command.strip():
            return
        by_matcher = grouped.setdefault(event, {})
        handlers = by_matcher.setdefault(matcher or None, [])
        handler: dict[str, Any] = {
            "type": "command",
            "command": command.strip(),
            "timeout": timeout if isinstance(timeout, int) and timeout > 0 else 5,
        }
        if status_message:
            handler["statusMessage"] = status_message
        if handler not in handlers:
            handlers.append(handler)

    for hook in hooks:
        if hook.event not in supported_set:
            continue
        cmd = hook.command
        if hook.builtin_script:
            src_script = bundle_hooks_dir / hook.builtin_script
            dst_script = output_hooks_dir / hook.builtin_script
            if src_script.is_file():
                scripts_to_copy[hook.builtin_script] = (src_script, dst_script)
                cmd = f"python3 {dst_script}"
        _add_handler(
            hook.event,
            hook.matcher,
            cmd,
            hook.timeout,
            hook.status_message,
        )

    needs_policy_guard = bool(bash_guards)
    if needs_policy_guard:
        guard_path = output_hooks_dir / "policy-guard.py"
        _add_handler(
            "PreToolUse",
            "Bash",
            f"python3 {guard_path}",
            5,
            "Checking extracted bash deny guards",
        )

    hooks_json: dict[str, list[dict[str, Any]]] = {}
    for event, by_matcher in grouped.items():
        entries: list[dict[str, Any]] = []
        for matcher, handlers in by_matcher.items():
            entry: dict[str, Any] = {}
            if matcher:
                entry["matcher"] = matcher
            entry["hooks"] = handlers
            entries.append(entry)
        hooks_json[event] = entries

    return {"hooks": hooks_json}, list(scripts_to_copy.values()), needs_policy_guard


def _safe_chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _validate_safe_skill_name(name: str, skills_root: Path) -> Path:
    """Validate that a skill name is a single safe directory entry under ``skills_root``."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError(f"Unsafe skill name: {name!r}")
    if "/" in name or "\\" in name or ":" in name or name in {".", ".."}:
        raise ValueError(f"Unsafe skill name (path separator/traversal not allowed): {name!r}")
    root_resolved = skills_root.resolve()
    dst = (root_resolved / name).resolve()
    if dst.parent != root_resolved or dst == root_resolved:
        raise ValueError(f"Skill name escapes skills directory: {name!r}")
    return skills_root / name


def emit_harness(
    spec: HarnessSpec,
    output_dir: Path,
    *,
    vendor: str = "both",
    project_dir: Path | None = None,
    include_user: tuple[str, ...] = (),
    bundle_root: Path | None = None,
    embedded_skills: dict[str, dict[str, str]] | None = None,
    snapshot_digest: str | None = None,
    snapshot_source: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> EmitResult:
    """Emit a complete Codex 0.174.0 harness bundle into ``output_dir``.

    When ``embedded_skills`` contains files for a skill name, those files are
    materialized safely under ``output_dir/skills/<name>/`` instead of symlinking
    ``skill.source_path``.

    When ``dry_run=True``, all TOML/Starlark/JSON artifacts and embedded skill
    paths are validated in memory and an ``EmitResult`` plan is returned without
    writing.
    """
    norm = spec.normalized()
    out = Path(output_dir)
    root = Path(bundle_root) if bundle_root is not None else REPO_ROOT
    emb_map = embedded_skills or {}

    output_hooks_dir = out / "hooks"
    statusline_dst = out / "statusline" / "server.py"
    statusline_src = root / "statusline" / "server.py"

    # Render and validate all textual artifacts upfront
    default_cfg = render_project_config_toml(norm, profile="default")
    contrib_cfg = render_project_config_toml(norm, profile="contribution")
    user_cfg = render_user_promote_config_toml(
        norm, statusline_server_path=statusline_dst
    )
    user_contrib_cfg = render_user_promote_contribution_toml(norm)
    agents_md = render_agents_md(norm)
    rules_text = render_rules_starlark(norm.rules)

    hooks_payload, builtin_copies, needs_policy_guard = _build_hooks_payload(
        norm.hooks,
        norm.bash_guards,
        output_hooks_dir=output_hooks_dir,
        bundle_hooks_dir=root / "hooks",
    )
    hooks_json_text = json.dumps(hooks_payload, indent=2) + "\n"
    json.loads(hooks_json_text)

    policy_guard_text = (
        render_policy_guard_script(norm.bash_guards) if needs_policy_guard else None
    )

    agent_files: list[tuple[str, str]] = [render_agent_toml(a) for a in norm.agents]

    has_caveman = bool(norm.caveman_mode) or any(
        h.builtin_script == "caveman-activate.py" for h in norm.hooks
    )

    # Validate skill names and embedded skill paths upfront (even on dry_run)
    skills_root = out / "skills"
    materialized_skill_files: list[str] = []
    planned_symlinks: dict[str, str] = {}
    for skill in norm.skills:
        _validate_safe_skill_name(skill.name, skills_root)
        if skill.name in emb_map and emb_map[skill.name]:
            for rel in sorted(emb_map[skill.name].keys()):
                safe_rel = validate_safe_relpath(rel)
                materialized_skill_files.append(
                    f"skills/{skill.name}/{safe_rel.as_posix()}"
                )
        else:
            planned_symlinks[f"skills/{skill.name}"] = str(skill.source_path)

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "name": out.name,
        "vendor": vendor,
        "project_dir": str(project_dir) if project_dir is not None else None,
        "include_user": list(include_user),
        "use_custom_statusline": bool(norm.tui.use_custom_statusline),
        "counts": {
            "instructions": len(norm.instructions),
            "skills": len(norm.skills),
            "agents": len(norm.agents),
            "rules": len(norm.rules),
            "bash_guards": len(norm.bash_guards),
            "hooks": len(norm.hooks) + (1 if needs_policy_guard else 0),
            "mcp_servers": len(norm.mcp_servers),
            "unmapped": len(norm.unmapped),
        },
        "skills": sorted(s.name for s in norm.skills),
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
            for u in norm.unmapped
        ],
    }
    if snapshot_digest:
        manifest["snapshot_digest"] = snapshot_digest
    if snapshot_source:
        manifest["snapshot_source"] = {
            k: v
            for k, v in snapshot_source.items()
            if k in {"vendor", "project_dir", "include_user", "exported_at", "snapshot_path", "digest_verified"}
        }
    manifest_text = json.dumps(manifest, indent=2) + "\n"

    planned_files: list[str] = [
        "profiles/default.config.toml",
        "profiles/contribution.config.toml",
        "user-promote/config.toml",
        "user-promote/contribution.config.toml",
        "user-promote/AGENTS.md",
        "rules/default.rules",
        "hooks/hooks.json",
        "manifest.json",
    ]
    for _src, dst in builtin_copies:
        planned_files.append(f"hooks/{dst.name}")
    if needs_policy_guard:
        planned_files.append("hooks/policy-guard.py")
    for fname, _content in agent_files:
        planned_files.append(f"agents/{fname}")
    planned_files.extend(materialized_skill_files)
    if norm.tui.use_custom_statusline and statusline_src.is_file():
        planned_files.append("statusline/server.py")
    if has_caveman:
        planned_files.append(".caveman-active")

    result = EmitResult(
        output_dir=out,
        dry_run=dry_run,
        files=planned_files,
        symlinks=planned_symlinks,
        manifest=manifest,
    )
    if dry_run:
        return result

    # Create standard bundle directory tree
    for sub in ("profiles", "user-promote", "rules", "hooks", "agents", "skills"):
        (out / sub).mkdir(parents=True, exist_ok=True)

    (out / "profiles" / "default.config.toml").write_text(default_cfg, encoding="utf-8")
    (out / "profiles" / "contribution.config.toml").write_text(
        contrib_cfg, encoding="utf-8"
    )
    (out / "user-promote" / "config.toml").write_text(user_cfg, encoding="utf-8")
    (out / "user-promote" / "contribution.config.toml").write_text(
        user_contrib_cfg, encoding="utf-8"
    )
    (out / "user-promote" / "AGENTS.md").write_text(agents_md, encoding="utf-8")
    (out / "rules" / "default.rules").write_text(rules_text, encoding="utf-8")
    (out / "hooks" / "hooks.json").write_text(hooks_json_text, encoding="utf-8")

    for src, dst in builtin_copies:
        shutil.copy2(src, dst)
        _safe_chmod(dst, 0o755)

    if policy_guard_text is not None:
        guard_path = out / "hooks" / "policy-guard.py"
        guard_path.write_text(policy_guard_text, encoding="utf-8")
        _safe_chmod(guard_path, 0o755)

    for fname, content in agent_files:
        (out / "agents" / fname).write_text(content, encoding="utf-8")

    for skill in norm.skills:
        skill_dst = _validate_safe_skill_name(skill.name, skills_root)
        if skill_dst.is_symlink() or skill_dst.is_file():
            skill_dst.unlink()
        elif skill_dst.is_dir():
            shutil.rmtree(skill_dst)

        if skill.name in emb_map and emb_map[skill.name]:
            materialize_embedded_skill(skill_dst, emb_map[skill.name])
        else:
            os.symlink(str(skill.source_path), str(skill_dst))

    if norm.tui.use_custom_statusline and statusline_src.is_file():
        statusline_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(statusline_src, statusline_dst)
        _safe_chmod(statusline_dst, 0o755)

    if has_caveman:
        flag_path = out / ".caveman-active"
        flag_path.write_text(f"{norm.caveman_mode or 'full'}\n", encoding="utf-8")
        _safe_chmod(flag_path, 0o600)

    (out / "manifest.json").write_text(manifest_text, encoding="utf-8")
    return result


emit_codex_harness = emit_harness
