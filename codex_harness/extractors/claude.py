"""Claude Code harness extractor targeting Codex 0.174.0 IR.

Extracts user-level (~/.claude + ~/.claude.json, or isolated profiles like
~/.claude-contribution + ~/.claude-contribution/.claude.json) and project-level
(<project>/.claude/*, CLAUDE.md, .mcp.json) configurations using Python stdlib
only. Never reads or emits plaintext secrets, tokens, or API keys.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from codex_harness.models import (
    DEFAULT_STATUS_LINE,
    SUPPORTED_HOOK_EVENTS,
    AgentSpec,
    BashGuardRule,
    ExtractRequest,
    HarnessSpec,
    HookSpec,
    InstructionBlock,
    McpServerSpec,
    RuleSpec,
    SkillRef,
    TuiSpec,
    UnmappedItem,
)

VENDOR = "claude"

CLAUDE_ONLY_PLUGINS = frozenset({"hookify", "claude-code-setup"})
CLAUDE_ONLY_HOOK_FIELDS = ("holdsTools", "asyncRewake", "if")
VALID_REASONING_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "ultra"})

_ENV_VAR_BRACED_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::[-?+][^}]*)?\}$")
_ENV_VAR_PLAIN_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)$")
_ANY_ENV_BRACE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::[-?+][^}]*)?\}")
_BEARER_ENV_BRACED_RE = re.compile(
    r"^Bearer\s+\$\{([A-Za-z_][A-Za-z0-9_]*)(?::[-?+][^}]*)?\}$", re.IGNORECASE
)
_BEARER_ENV_PLAIN_RE = re.compile(
    r"^Bearer\s+\$([A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE
)
_PERM_RULE_RE = re.compile(r"^([A-Za-z0-9_:-]+)\((.*)\)$", re.DOTALL)
_SECRET_KEY_RE = re.compile(
    r"(TOKEN|SECRET|API[_-]?KEY|PASSWORD|PASSWD|AUTH|CREDENTIAL|BEARER|PRIVATE[_-]?KEY|ACCESS[_-]?KEY)",
    re.IGNORECASE,
)
_SECRET_VALUE_PREFIXES = (
    "sk-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "github_pat_",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "AIza",
    "AKIA",
    "eyJ",
    "Bearer ",
    "Basic ",
)
_GLOB_CHARS = ("*", "?", "[")
_READ_ONLY_DISALLOWED = frozenset({"Edit", "Write", "NotebookEdit", "MultiEdit"})


# ---------------------------------------------------------------------------
# Generic I/O & parsing helpers
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str | None:
    """Safely read UTF-8 text from ``path``, returning None on error."""
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _read_json(path: Path) -> dict[str, Any] | None:
    """Safely read a JSON object from ``path``, returning None on error."""
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _unquote_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if len(val) >= 2 and (
        (val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")
    ):
        inner = val[1:-1]
        if val[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if val.startswith("[") and val.endswith("]"):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_unquote_yaml_scalar(part) for part in inner.split(",") if part.strip()]
    return val


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse minimal YAML frontmatter delimited by ``---`` lines."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not normalized.startswith("---\n") and normalized != "---":
        return {}, normalized

    lines = normalized.split("\n")
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        stripped = lines[idx].strip()
        if stripped in ("---", "..."):
            end_idx = idx
            break
    if end_idx is None:
        return {}, normalized

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")

    meta: dict[str, Any] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in line or line[0].isspace():
            i += 1
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        val_raw = rest.strip()
        i += 1

        if val_raw in ("|", ">", "|-", ">-", "|+", ">+"):
            block_lines: list[str] = []
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.strip() == "":
                    block_lines.append("")
                    i += 1
                elif nxt[0].isspace():
                    block_lines.append(nxt.strip())
                    i += 1
                else:
                    break
            joiner = "\n" if val_raw.startswith("|") else " "
            meta[key] = joiner.join(block_lines).strip()
            continue

        if val_raw == "":
            # Check for indented block list (`  - item`) or indented scalar
            items: list[Any] = []
            while i < len(fm_lines):
                nxt = fm_lines[i]
                nxt_strip = nxt.strip()
                if not nxt_strip:
                    i += 1
                    continue
                if nxt[0].isspace() and nxt_strip.startswith("- "):
                    items.append(_unquote_yaml_scalar(nxt_strip[2:]))
                    i += 1
                elif nxt[0].isspace() and nxt_strip == "-":
                    i += 1
                else:
                    break
            meta[key] = items if items else ""
            continue

        meta[key] = _unquote_yaml_scalar(val_raw)

    return meta, body


def _normalize_string_list(value: Any) -> list[str]:
    """Normalize YAML list or comma-separated string into a clean list of strings."""
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(value).strip()]


def _extract_env_var_ref(value: str) -> str | None:
    """If ``value`` is purely ``${VAR}`` or ``$VAR``, return ``VAR``."""
    stripped = value.strip()
    m = _ENV_VAR_BRACED_RE.match(stripped) or _ENV_VAR_PLAIN_RE.match(stripped)
    return m.group(1) if m else None


def _extract_bearer_env_var(value: str) -> str | None:
    """If ``value`` is ``Bearer ${VAR}`` or ``Bearer $VAR``, return ``VAR``."""
    stripped = value.strip()
    m = _BEARER_ENV_BRACED_RE.match(stripped) or _BEARER_ENV_PLAIN_RE.match(stripped)
    return m.group(1) if m else None


def _looks_like_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))


def _looks_like_secret_value(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    if any(stripped.startswith(prefix) for prefix in _SECRET_VALUE_PREFIXES):
        return True
    return False


def _map_claude_model(
    raw_model: Any,
    *,
    scope: str,
    item_label: str,
    unmapped: list[UnmappedItem],
) -> str | None:
    """Translate Claude model alias/id into Codex 0.174.0 model id."""
    if raw_model is None:
        return None
    model = str(raw_model).strip()
    if not model or model.lower() == "inherit":
        return None
    low = model.lower()
    if low in ("opus", "fable") or "opus" in low:
        return "gpt-6.2-astra"
    if low == "sonnet" or "sonnet" in low:
        return "gpt-6.2-sol"
    if low == "haiku" or "haiku" in low:
        return "gpt-6-luna"
    if low.startswith("gpt-"):
        return model
    unmapped.append(
        UnmappedItem(
            vendor=VENDOR,
            scope=scope,
            category="model",
            item=f"{item_label}={model}",
            reason=f"Unrecognized Claude model '{model}'; falling back to default Codex model",
        )
    )
    return None


def _map_claude_theme(raw_theme: Any) -> str | None:
    """Map Claude settings.json theme to Codex TUI theme name."""
    if not isinstance(raw_theme, str) or not raw_theme.strip():
        return None
    low = raw_theme.strip().lower()
    if "ansi" in low:
        return "ansi"
    if low.startswith("dark"):
        return "dark"
    if low.startswith("light"):
        return "light"
    return low


def _resolve_claude_json_path(claude_home: Path) -> Path | None:
    """Locate the companion ``.claude.json`` for standard or isolated profiles.

    - Isolated profiles (e.g. ``~/.claude-contribution``) store ``.claude.json``
      inside ``claude_home``.
    - Standard ``~/.claude`` stores ``.claude.json`` as a sibling ``~/.claude.json``.
    """
    inside = claude_home / ".claude.json"
    if inside.is_file():
        return inside
    if claude_home.name == ".claude":
        sibling = claude_home.parent / ".claude.json"
        if sibling.is_file():
            return sibling
    return None


def _load_settings_pair(base_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return existing (path, dict) pairs for settings.json and settings.local.json."""
    out: list[tuple[Path, dict[str, Any]]] = []
    for filename in ("settings.json", "settings.local.json"):
        p = base_dir / filename
        data = _read_json(p)
        if data is not None:
            out.append((p, data))
    return out


# ---------------------------------------------------------------------------
# Plugin discovery
# ---------------------------------------------------------------------------


def _version_sort_key(name: str) -> tuple[int, tuple[int, ...], str]:
    """Sort version directories numerically when semver-like, else lexically."""
    cleaned = name.lstrip("v")
    parts = cleaned.split(".")
    if parts and all(p.isdigit() for p in parts):
        return (1, tuple(int(p) for p in parts), name)
    return (0, (), name)


def _pick_plugin_version_dir(candidate: Path) -> Path | None:
    """Return ``candidate`` if it looks like a plugin root, else its latest version dir."""
    if not candidate.is_dir():
        return None
    markers = ("skills", "agents", "hooks", ".mcp.json", "plugin.json", ".claude-plugin", "SKILL.md")
    if any((candidate / m).exists() for m in markers):
        return candidate
    try:
        subdirs = [d for d in candidate.iterdir() if d.is_dir() and not d.name.startswith(".")]
    except OSError:
        return None
    if not subdirs:
        return None
    subdirs.sort(key=lambda d: _version_sort_key(d.name))
    return subdirs[-1]


def _resolve_installed_plugins(claude_home: Path) -> dict[str, Path]:
    """Optionally read installed_plugins.json installPath mappings if present."""
    result: dict[str, Path] = {}
    data = _read_json(claude_home / "plugins" / "installed_plugins.json")
    if not data:
        return result
    plugins_obj = data.get("plugins") if isinstance(data.get("plugins"), dict) else data
    if not isinstance(plugins_obj, dict):
        return result
    for key, val in plugins_obj.items():
        if isinstance(val, list) and val:
            entry = val[-1]
        elif isinstance(val, dict):
            entry = val
        else:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("installPath"), str):
            p = Path(entry["installPath"]).expanduser()
            if p.is_dir():
                result[key] = p
    return result


def _discover_enabled_plugins(
    claude_home: Path,
    settings_pairs: list[tuple[Path, dict[str, Any]]],
) -> list[tuple[str, str, Path | None]]:
    """Return list of ``(plugin_key, plugin_name, plugin_root)`` for enabled plugins."""
    enabled_map: dict[str, bool] = {}
    for _, data in settings_pairs:
        ep = data.get("enabledPlugins")
        if isinstance(ep, dict):
            for k, v in ep.items():
                if isinstance(k, str):
                    enabled_map[k] = bool(v)

    installed = _resolve_installed_plugins(claude_home)
    cache_root = claude_home / "plugins" / "cache"
    results: list[tuple[str, str, Path | None]] = []

    for plugin_key, is_enabled in enabled_map.items():
        if not is_enabled:
            continue
        if "@" in plugin_key:
            plugin_name, marketplace = plugin_key.split("@", 1)
        else:
            plugin_name, marketplace = plugin_key, None

        plugin_root: Path | None = None
        if plugin_key in installed:
            plugin_root = installed[plugin_key]
        elif cache_root.is_dir():
            candidates: list[Path] = []
            if marketplace:
                candidates.append(cache_root / marketplace / plugin_name)
            candidates.append(cache_root / plugin_name)
            for cand in candidates:
                resolved = _pick_plugin_version_dir(cand)
                if resolved is not None:
                    plugin_root = resolved
                    break
            if plugin_root is None:
                # Scan any marketplace subdirectory for matching plugin_name
                try:
                    for mkt in sorted(cache_root.iterdir()):
                        if mkt.is_dir() and not mkt.name.startswith("."):
                            resolved = _pick_plugin_version_dir(mkt / plugin_name)
                            if resolved is not None:
                                plugin_root = resolved
                                break
                except OSError:
                    pass

        results.append((plugin_key, plugin_name, plugin_root))

    return results


# ---------------------------------------------------------------------------
# Part 1: Instructions
# ---------------------------------------------------------------------------


def _extract_rules_dir(
    rules_dir: Path,
    *,
    scope: str,
    prefix_title: str,
    spec: HarnessSpec,
) -> None:
    if not rules_dir.is_dir():
        return
    try:
        md_files = sorted(p for p in rules_dir.rglob("*.md") if p.is_file())
    except OSError:
        return
    for md_path in md_files:
        raw = _read_text(md_path)
        if not raw or not raw.strip():
            continue
        meta, body = _parse_frontmatter(raw)
        content = body.strip()
        if not content:
            continue
        rel = md_path.relative_to(rules_dir).with_suffix("")
        title = f"{prefix_title}: {rel.as_posix()}"
        paths_scope = _normalize_string_list(meta.get("paths") or meta.get("globs"))
        if paths_scope:
            content = f"Applies to paths: {', '.join(paths_scope)}\n\n{content}"
        spec.instructions.append(
            InstructionBlock(
                source=str(md_path),
                scope=scope,
                title=title,
                content=content,
            )
        )


def _extract_user_instructions(
    claude_home: Path,
    enabled_plugins: list[tuple[str, str, Path | None]],
    spec: HarnessSpec,
) -> None:
    claude_md = claude_home / "CLAUDE.md"
    text = _read_text(claude_md)
    if text and text.strip():
        spec.instructions.append(
            InstructionBlock(
                source=str(claude_md),
                scope="user",
                title="Claude User Instructions (CLAUDE.md)",
                content=text.strip(),
            )
        )

    _extract_rules_dir(
        claude_home / "rules",
        scope="user",
        prefix_title="Claude User Rule",
        spec=spec,
    )

    caveman_plugin_enabled = any(name == "caveman" for _, name, _ in enabled_plugins)
    caveman_flag = claude_home / ".caveman-active"
    caveman_flag_text = _read_text(caveman_flag)
    caveman_mode: str | None = None
    if caveman_flag_text is not None:
        cleaned = caveman_flag_text.strip()
        if cleaned.lower() not in ("", "off", "false", "0", "disabled"):
            caveman_mode = cleaned
    elif caveman_plugin_enabled:
        caveman_mode = "full"

    if caveman_mode is not None:
        spec.caveman_mode = caveman_mode
        source = str(caveman_flag) if caveman_flag.is_file() else "plugin:caveman"
        spec.instructions.append(
            InstructionBlock(
                source=source,
                scope="user",
                title="Caveman Persona (Claude)",
                content=(
                    f"Caveman response mode is active (intensity: `{caveman_mode}`). "
                    "Respond in terse, direct caveman voice: answer first, drop filler "
                    "and pleasantries, and keep every command, code block, path, and "
                    "technical detail verbatim."
                ),
            )
        )


def _extract_project_instructions(project_dir: Path, spec: HarnessSpec) -> None:
    candidates = [
        (project_dir / "CLAUDE.md", "Project Instructions (CLAUDE.md)"),
        (project_dir / ".claude" / "CLAUDE.md", "Project Instructions (.claude/CLAUDE.md)"),
        (project_dir / "CLAUDE.local.md", "Project Local Instructions (CLAUDE.local.md)"),
    ]
    for path, title in candidates:
        text = _read_text(path)
        if text and text.strip():
            spec.instructions.append(
                InstructionBlock(
                    source=str(path),
                    scope="project",
                    title=title,
                    content=text.strip(),
                )
            )

    _extract_rules_dir(
        project_dir / ".claude" / "rules",
        scope="project",
        prefix_title="Project Rule",
        spec=spec,
    )


# ---------------------------------------------------------------------------
# Part 2: Skills
# ---------------------------------------------------------------------------


def _read_skill_name(skill_dir: Path) -> str | None:
    skill_md = skill_dir / "SKILL.md"
    raw = _read_text(skill_md)
    if raw is None:
        return None
    meta, _ = _parse_frontmatter(raw)
    name = meta.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return skill_dir.name


def _scan_skills_dir(
    skills_dir: Path,
    *,
    scope: str,
    spec: HarnessSpec,
    skip_dirs: frozenset[str] = frozenset(),
) -> None:
    if not skills_dir.is_dir():
        return
    try:
        entries = sorted(skills_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(".") or entry.name in skip_dirs:
            continue
        if not entry.is_dir():
            continue
        name = _read_skill_name(entry)
        if name is None:
            continue
        spec.skills.append(
            SkillRef(
                name=name,
                source_path=entry.resolve(),
                scope=scope,
                vendor=VENDOR,
            )
        )


def _extract_user_skills(
    claude_home: Path,
    enabled_plugins: list[tuple[str, str, Path | None]],
    spec: HarnessSpec,
) -> None:
    # 1. Enabled plugin skills first (so explicit user skills in ~/.claude/skills override)
    for _, plugin_name, plugin_root in enabled_plugins:
        if plugin_name in CLAUDE_ONLY_PLUGINS:
            skipped_any = False
            if plugin_root is not None and (plugin_root / "skills").is_dir():
                try:
                    for entry in sorted((plugin_root / "skills").iterdir(), key=lambda p: p.name):
                        if entry.is_dir() and (entry / "SKILL.md").is_file():
                            skipped_any = True
                            spec.unmapped.append(
                                UnmappedItem(
                                    vendor=VENDOR,
                                    scope="user",
                                    category="skills",
                                    item=f"{plugin_name}/{entry.name}",
                                    reason=(
                                        f"Skipped Claude-only '{plugin_name}' plugin skill "
                                        "(not applicable to Codex)"
                                    ),
                                )
                            )
                except OSError:
                    pass
            if not skipped_any:
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope="user",
                        category="skills",
                        item=f"plugin:{plugin_name}",
                        reason=(
                            f"Skipped Claude-only '{plugin_name}' plugin skills "
                            "(not applicable to Codex)"
                        ),
                    )
                )
            continue

        if plugin_root is None:
            continue
        _scan_skills_dir(plugin_root / "skills", scope="user", spec=spec)
        root_skill_name = _read_skill_name(plugin_root)
        if root_skill_name is not None:
            spec.skills.append(
                SkillRef(
                    name=root_skill_name,
                    source_path=plugin_root.resolve(),
                    scope="user",
                    vendor=VENDOR,
                )
            )

    # 2. Explicit user skills in <claude_home>/skills/* (skipping synced/)
    _scan_skills_dir(
        claude_home / "skills",
        scope="user",
        spec=spec,
        skip_dirs=frozenset({"synced"}),
    )


def _extract_project_skills(project_dir: Path, spec: HarnessSpec) -> None:
    _scan_skills_dir(project_dir / ".claude" / "skills", scope="project", spec=spec)


# ---------------------------------------------------------------------------
# Part 3: Agents
# ---------------------------------------------------------------------------


def _parse_agent_file(
    agent_md: Path,
    *,
    scope: str,
    spec: HarnessSpec,
) -> AgentSpec | None:
    raw = _read_text(agent_md)
    if raw is None or not raw.strip():
        return None
    meta, body = _parse_frontmatter(raw)
    name = str(meta.get("name") or agent_md.stem).strip()
    if not name:
        return None

    desc = meta.get("description")
    if isinstance(desc, str) and desc.strip():
        description = desc.strip()
    else:
        first_line = next((ln.strip().lstrip("# ") for ln in body.splitlines() if ln.strip()), "")
        description = first_line or f"Claude agent {name}"

    model = _map_claude_model(
        meta.get("model"),
        scope=scope,
        item_label=f"agent:{name}.model",
        unmapped=spec.unmapped,
    )

    raw_effort = meta.get("effort") or meta.get("reasoning_effort")
    reasoning_effort: str | None = None
    if isinstance(raw_effort, str) and raw_effort.strip():
        eff = raw_effort.strip().lower()
        if eff in VALID_REASONING_EFFORTS:
            reasoning_effort = eff
        else:
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="agents",
                    item=f"{name}.effort={raw_effort}",
                    reason=f"Unsupported reasoning effort '{raw_effort}' for Codex 0.174.0",
                )
            )
    elif model == "gpt-6.2-astra":
        reasoning_effort = "high"

    tools = _normalize_string_list(meta.get("tools"))
    disallowed = _normalize_string_list(
        meta.get("disallowedTools") or meta.get("disallowed_tools")
    )
    isolation = meta.get("isolation")
    if isinstance(isolation, str) and isolation.strip():
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="agents",
                item=f"{name}.isolation={isolation.strip()}",
                reason=(
                    "Codex 0.174.0 subagent TOMLs do not support per-agent isolation "
                    "(use session-level `codex --worktree` instead)"
                ),
            )
        )

    restriction_lines: list[str] = []
    if disallowed:
        disallowed_set = set(disallowed)
        if _READ_ONLY_DISALLOWED.intersection(disallowed_set):
            restriction_lines.append(
                "- Read-only role: do NOT edit, write, or modify files "
                f"(Claude disallowedTools: {', '.join(disallowed)})."
            )
        else:
            restriction_lines.append(
                f"- Disallowed tools (from Claude Code): {', '.join(disallowed)}."
            )
        if "Agent" in disallowed_set or "Task" in disallowed_set:
            restriction_lines.append("- Do NOT spawn nested subagents.")
    if tools:
        restriction_lines.append(
            f"- Preferred/allowed tool scope (from Claude Code): {', '.join(tools)}."
        )

    body_clean = body.strip()
    if restriction_lines:
        header = "## Tool & Permission Constraints (Migrated from Claude Code)\n" + "\n".join(
            restriction_lines
        )
        dev_instructions = f"{header}\n\n{body_clean}" if body_clean else header
    else:
        dev_instructions = body_clean or description

    return AgentSpec(
        name=name,
        description=description,
        developer_instructions=dev_instructions,
        model=model,
        reasoning_effort=reasoning_effort,
        source=str(agent_md),
        scope=scope,
    )


def _scan_agents_dir(agents_dir: Path, *, scope: str, spec: HarnessSpec) -> None:
    if not agents_dir.is_dir():
        return
    try:
        md_files = sorted(p for p in agents_dir.glob("*.md") if p.is_file())
    except OSError:
        return
    for md_path in md_files:
        agent = _parse_agent_file(md_path, scope=scope, spec=spec)
        if agent is not None:
            spec.agents.append(agent)


def _extract_user_agents(
    claude_home: Path,
    enabled_plugins: list[tuple[str, str, Path | None]],
    spec: HarnessSpec,
) -> None:
    for _, plugin_name, plugin_root in enabled_plugins:
        if plugin_root is None:
            continue
        agents_dir = plugin_root / "agents"
        if not agents_dir.is_dir():
            continue
        if plugin_name in CLAUDE_ONLY_PLUGINS:
            try:
                for md_path in sorted(agents_dir.glob("*.md")):
                    if md_path.is_file():
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope="user",
                                category="agents",
                                item=f"{plugin_name}/{md_path.stem}",
                                reason=(
                                    f"Skipped Claude-only '{plugin_name}' plugin agent "
                                    "(not applicable to Codex)"
                                ),
                            )
                        )
            except OSError:
                pass
            continue
        _scan_agents_dir(agents_dir, scope="user", spec=spec)

    _scan_agents_dir(claude_home / "agents", scope="user", spec=spec)


def _extract_project_agents(project_dir: Path, spec: HarnessSpec) -> None:
    _scan_agents_dir(project_dir / ".claude" / "agents", scope="project", spec=spec)


# ---------------------------------------------------------------------------
# Part 4: Permissions & autoMode
# ---------------------------------------------------------------------------


def _tokenize_command(expr: str) -> list[str]:
    try:
        return shlex.split(expr)
    except ValueError:
        return expr.split()


def _has_glob(text: str) -> bool:
    return any(ch in text for ch in _GLOB_CHARS)


def _looks_like_filesystem_path(token: str) -> bool:
    return token.startswith(("/", "~/", "./", "../"))


def _parse_allow_entry(
    entry: str,
    *,
    source: str,
    scope: str,
    spec: HarnessSpec,
) -> None:
    m = _PERM_RULE_RE.match(entry.strip())
    if not m:
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="permissions",
                item=entry,
                reason="Unrecognized Claude permission rule syntax",
            )
        )
        return

    tool, inner = m.group(1), m.group(2).strip()
    if tool != "Bash":
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="permissions",
                item=entry,
                reason=f"Non-Bash Claude permission rule ({tool}) has no Starlark execpolicy equivalent",
            )
        )
        return

    # Strip Claude trailing prefix wildcard syntax (`:*`, ` *`, or lone `*`)
    prefix_expr = inner
    if prefix_expr.endswith(":*"):
        prefix_expr = prefix_expr[:-2].strip()
    elif prefix_expr.endswith(" *"):
        prefix_expr = prefix_expr[:-2].strip()
    elif prefix_expr == "*":
        prefix_expr = ""

    if not prefix_expr:
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="permissions",
                item=entry,
                reason="Wildcard-only Bash allow rule is too broad for Starlark prefix_rule",
            )
        )
        return

    tokens = _tokenize_command(prefix_expr)
    if not tokens or any(_has_glob(tok) for tok in tokens):
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="permissions",
                item=entry,
                reason="Bash allow rule contains embedded glob unsupported by Starlark prefix_rule",
            )
        )
        return

    first = tokens[0]
    if _looks_like_filesystem_path(first):
        expanded = Path(first).expanduser()
        if not expanded.exists():
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="permissions",
                    item=entry,
                    reason=f"Skipped Bash allow rule referencing missing path '{first}'",
                )
            )
            return

    spec.rules.append(
        RuleSpec(
            pattern=tokens,
            decision="allow",
            justification=f"Migrated from Claude allow rule: {entry}",
            match=[shlex.join(tokens)],
            source=source,
            scope=scope,
        )
    )


def _parse_deny_entry(
    entry: str,
    *,
    source: str,
    scope: str,
    spec: HarnessSpec,
) -> None:
    m = _PERM_RULE_RE.match(entry.strip())
    if not m:
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="permissions",
                item=entry,
                reason="Unrecognized Claude deny rule syntax",
            )
        )
        return

    tool, inner = m.group(1), m.group(2).strip()
    if tool != "Bash":
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="permissions",
                item=entry,
                reason=f"Non-Bash Claude deny rule ({tool}) has no Starlark execpolicy equivalent",
            )
        )
        return

    if not inner:
        return

    # Case 1: Clean exact prefix (no globs, or only trailing `:*` / ` *`)
    clean_prefix: str | None = None
    if inner.endswith(":*"):
        cand = inner[:-2].strip()
        if cand and not _has_glob(cand):
            clean_prefix = cand
    elif inner.endswith(" *"):
        cand = inner[:-2].strip()
        if cand and not _has_glob(cand):
            clean_prefix = cand
    elif not _has_glob(inner):
        clean_prefix = inner

    if clean_prefix is not None:
        tokens = _tokenize_command(clean_prefix)
        if tokens:
            spec.rules.append(
                RuleSpec(
                    pattern=tokens,
                    decision="forbidden",
                    justification=f"Migrated from Claude deny rule: {entry}",
                    match=[shlex.join(tokens)],
                    source=source,
                    scope=scope,
                )
            )
            return

    # Case 2: Trailing `*` directly attached to last token (no leading/mid globs),
    # e.g. `git commit -n*` or `git -c core.hooksPath*`.
    # Emit BOTH a Starlark prefix_rule (blocks exact token prefix) and a
    # BashGuardRule (blocks attached suffixes like `core.hooksPath=/dev/null`).
    if inner.endswith("*") and not _has_glob(inner[:-1]):
        trimmed = inner[:-1].strip()
        tokens = _tokenize_command(trimmed)
        if tokens:
            spec.rules.append(
                RuleSpec(
                    pattern=tokens,
                    decision="forbidden",
                    justification=f"Migrated from Claude deny rule: {entry}",
                    match=[shlex.join(tokens)],
                    source=source,
                    scope=scope,
                )
            )
        spec.bash_guards.append(
            BashGuardRule(
                pattern=inner,
                reason=f"Migrated from Claude deny rule: {entry}",
                source=source,
                scope=scope,
            )
        )
        return

    # Case 3: Mid-command or leading glob (e.g. `git *--no-verify*`, `git commit * -n*`,
    # `*/opt/homebrew/bin/gh*`) -> BashGuardRule for PreToolUse(Bash).
    spec.bash_guards.append(
        BashGuardRule(
            pattern=inner,
            reason=f"Migrated from Claude deny rule: {entry}",
            source=source,
            scope=scope,
        )
    )


def _format_automode_environment(env_cfg: Any) -> str:
    if isinstance(env_cfg, str):
        return env_cfg.strip()
    if isinstance(env_cfg, list):
        lines = [f"- {str(item).strip()}" for item in env_cfg if str(item).strip()]
        return "\n".join(lines)
    if isinstance(env_cfg, dict):
        lines: list[str] = []
        for k, v in env_cfg.items():
            if isinstance(v, list):
                joined = ", ".join(str(x).strip() for x in v if str(x).strip())
                if joined:
                    lines.append(f"- **{k}**: {joined}")
            elif v is not None and str(v).strip():
                lines.append(f"- **{k}**: {str(v).strip()}")
        return "\n".join(lines)
    return ""


def _extract_permissions(
    settings_pairs: list[tuple[Path, dict[str, Any]]],
    *,
    scope: str,
    spec: HarnessSpec,
) -> None:
    for path, data in settings_pairs:
        source = str(path)
        perms = data.get("permissions")
        if isinstance(perms, dict):
            default_mode = perms.get("defaultMode")
            if isinstance(default_mode, str):
                low = default_mode.strip().lower()
                if low == "auto":
                    spec.approval_policy = "on-request"
                    spec.sandbox_mode = "workspace-write"
                elif low == "plan":
                    spec.sandbox_mode = "read-only"
                elif low == "bypasspermissions":
                    spec.approval_policy = "on-request"
                    spec.unmapped.append(
                        UnmappedItem(
                            vendor=VENDOR,
                            scope=scope,
                            category="permissions",
                            item="permissions.defaultMode=bypassPermissions",
                            reason=(
                                "Mapped safely to approval_policy='on-request'; pass "
                                "--dangerously-bypass-approvals-and-sandbox explicitly if desired"
                            ),
                        )
                    )

            allow_list = perms.get("allow")
            if isinstance(allow_list, list):
                for entry in allow_list:
                    if isinstance(entry, str) and entry.strip():
                        _parse_allow_entry(entry, source=source, scope=scope, spec=spec)

            deny_list = perms.get("deny")
            if isinstance(deny_list, list):
                for entry in deny_list:
                    if isinstance(entry, str) and entry.strip():
                        _parse_deny_entry(entry, source=source, scope=scope, spec=spec)

        auto_mode = data.get("autoMode")
        if isinstance(auto_mode, dict) and "environment" in auto_mode:
            formatted = _format_automode_environment(auto_mode["environment"])
            if formatted:
                spec.instructions.append(
                    InstructionBlock(
                        source=source,
                        scope=scope,
                        title="Safety Guardrails (Claude autoMode.environment)",
                        content=formatted,
                    )
                )


# ---------------------------------------------------------------------------
# Part 5: Hooks
# ---------------------------------------------------------------------------


def _substitute_hook_vars(
    command: str,
    *,
    plugin_root: Path | None = None,
    project_dir: Path | None = None,
) -> str:
    out = command
    if plugin_root is not None:
        root_str = str(plugin_root)
        out = out.replace("${CLAUDE_PLUGIN_ROOT}", root_str).replace(
            "$CLAUDE_PLUGIN_ROOT", root_str
        )
    if project_dir is not None:
        proj_str = str(project_dir)
        out = out.replace("${CLAUDE_PROJECT_DIR}", proj_str).replace(
            "$CLAUDE_PROJECT_DIR", proj_str
        )
    return out


def _extract_hooks_dict(
    hooks_obj: Any,
    *,
    source: str,
    scope: str,
    spec: HarnessSpec,
    plugin_root: Path | None = None,
    project_dir: Path | None = None,
) -> None:
    if not isinstance(hooks_obj, dict):
        return
    # Plugin hooks.json may wrap event map inside top-level {"hooks": {...}}
    if "hooks" in hooks_obj and isinstance(hooks_obj["hooks"], dict):
        hooks_map = hooks_obj["hooks"]
    else:
        hooks_map = hooks_obj

    for event_name, groups in hooks_map.items():
        if not isinstance(event_name, str) or not isinstance(groups, list):
            continue
        if event_name not in SUPPORTED_HOOK_EVENTS:
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="hooks",
                    item=f"event:{event_name}",
                    reason=f"Claude hook event '{event_name}' is not supported by Codex 0.174.0",
                )
            )
            continue

        for group in groups:
            if not isinstance(group, dict):
                continue
            raw_matcher = group.get("matcher")
            matcher = (
                str(raw_matcher).strip()
                if isinstance(raw_matcher, str) and raw_matcher.strip()
                else None
            )
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                for claude_field in CLAUDE_ONLY_HOOK_FIELDS:
                    if claude_field in entry and entry[claude_field]:
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope=scope,
                                category="hooks",
                                item=f"{event_name}.{claude_field}",
                                reason=(
                                    f"Claude-only hook field '{claude_field}' is not "
                                    "supported in Codex 0.174.0 hooks.json"
                                ),
                            )
                        )

                hook_type = str(entry.get("type", "command")).strip()
                if hook_type != "command":
                    spec.unmapped.append(
                        UnmappedItem(
                            vendor=VENDOR,
                            scope=scope,
                            category="hooks",
                            item=f"{event_name}.type={hook_type}",
                            reason=(
                                f"Claude hook type '{hook_type}' is not supported by "
                                "Codex 0.174.0 (command hooks only)"
                            ),
                        )
                    )
                    continue

                raw_cmd = entry.get("command")
                if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                    continue
                cmd = _substitute_hook_vars(
                    raw_cmd.strip(),
                    plugin_root=plugin_root,
                    project_dir=project_dir,
                )

                raw_timeout = entry.get("timeout", 5)
                try:
                    timeout = max(1, int(raw_timeout))
                except (TypeError, ValueError):
                    timeout = 5

                status_msg = entry.get("statusMessage") or entry.get("status_message")
                status_message = (
                    str(status_msg).strip()
                    if isinstance(status_msg, str) and status_msg.strip()
                    else None
                )

                spec.hooks.append(
                    HookSpec(
                        event=event_name,
                        matcher=matcher,
                        command=cmd,
                        timeout=timeout,
                        status_message=status_message,
                        source=source,
                        scope=scope,
                    )
                )


def _extract_user_hooks(
    settings_pairs: list[tuple[Path, dict[str, Any]]],
    enabled_plugins: list[tuple[str, str, Path | None]],
    spec: HarnessSpec,
) -> None:
    # 1. Known plugin hooks -> verified Codex-native builtin scripts
    for _, plugin_name, plugin_root in enabled_plugins:
        if plugin_name == "caveman":
            spec.hooks.append(
                HookSpec(
                    event="SessionStart",
                    matcher="startup|resume|clear|compact",
                    timeout=5,
                    status_message="Loading caveman mode",
                    source="plugin:caveman",
                    scope="user",
                    builtin_script="caveman-activate.py",
                )
            )
            spec.hooks.append(
                HookSpec(
                    event="UserPromptSubmit",
                    matcher=None,
                    timeout=5,
                    status_message="Tracking caveman mode",
                    source="plugin:caveman",
                    scope="user",
                    builtin_script="caveman-mode-tracker.py",
                )
            )
        elif plugin_name == "superpowers":
            spec.hooks.append(
                HookSpec(
                    event="SessionStart",
                    matcher="startup|clear|compact",
                    timeout=5,
                    status_message="Loading superpowers skill discipline",
                    source="plugin:superpowers",
                    scope="user",
                    builtin_script="superpowers-bootstrap.py",
                )
            )
        elif plugin_name == "security-guidance":
            spec.hooks.append(
                HookSpec(
                    event="PostToolUse",
                    matcher="apply_patch|Edit|Write",
                    timeout=5,
                    status_message="Scanning edits for security footguns",
                    source="plugin:security-guidance",
                    scope="user",
                    builtin_script="security-reminder.py",
                )
            )
        elif plugin_name == "hookify":
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope="user",
                    category="hooks",
                    item="plugin:hookify",
                    reason=(
                        "Claude hookify plugin uses Claude-specific hookify rules/runtime "
                        "and is not mapped to Codex hooks"
                    ),
                )
            )
        elif plugin_root is not None:
            hooks_file = plugin_root / "hooks" / "hooks.json"
            data = _read_json(hooks_file)
            if data is not None:
                _extract_hooks_dict(
                    data,
                    source=str(hooks_file),
                    scope="user",
                    spec=spec,
                    plugin_root=plugin_root,
                )

    # 2. User settings.json & settings.local.json hooks
    for path, data in settings_pairs:
        if "hooks" in data:
            _extract_hooks_dict(
                data["hooks"],
                source=str(path),
                scope="user",
                spec=spec,
            )


def _extract_project_hooks(
    project_dir: Path,
    settings_pairs: list[tuple[Path, dict[str, Any]]],
    spec: HarnessSpec,
) -> None:
    for path, data in settings_pairs:
        if "hooks" in data:
            _extract_hooks_dict(
                data["hooks"],
                source=str(path),
                scope="project",
                spec=spec,
                project_dir=project_dir,
            )


# ---------------------------------------------------------------------------
# Part 6: MCP Servers (with strict secret redaction)
# ---------------------------------------------------------------------------


def _sanitize_url(
    url: str,
    *,
    server_name: str,
    scope: str,
    spec: HarnessSpec,
) -> str:
    """Strip embedded credentials or secret query params from an HTTP MCP URL."""
    parts = urlsplit(url)
    netloc = parts.netloc
    changed = False

    if parts.username or parts.password:
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        netloc = host
        changed = True
        spec.unmapped.append(
            UnmappedItem(
                vendor=VENDOR,
                scope=scope,
                category="mcp",
                item=f"{server_name}.url.credentials",
                reason="Stripped embedded credentials from MCP URL for secret safety",
            )
        )

    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        kept: list[tuple[str, str]] = []
        stripped_any = False
        for k, v in pairs:
            if not _extract_env_var_ref(v) and (
                _looks_like_secret_key(k) or _looks_like_secret_value(v)
            ):
                stripped_any = True
            else:
                kept.append((k, v))
        if stripped_any:
            query = urlencode(kept)
            changed = True
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="mcp",
                    item=f"{server_name}.url.query",
                    reason="Stripped query parameter containing potential secret from MCP URL",
                )
            )

    if not changed:
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _infer_env_var_from_flag(flag_name: str) -> str:
    inferred = re.sub(r"[^A-Za-z0-9]+", "_", flag_name.lstrip("-")).strip("_").upper()
    return inferred or "SECRET"


def _sanitize_mcp_args(
    raw_args: list[Any],
    *,
    server_name: str,
    scope: str,
    spec: HarnessSpec,
    env_vars: list[str],
    plugin_root: Path | None = None,
    project_dir: Path | None = None,
) -> list[str]:
    """Expand Claude path variables and redact plaintext secrets from MCP CLI args."""
    sanitized: list[str] = []
    pending_secret_flag: str | None = None

    def _add_env(var_name: str) -> None:
        if var_name and var_name not in env_vars:
            env_vars.append(var_name)

    for raw_arg in raw_args:
        arg = _substitute_hook_vars(
            str(raw_arg), plugin_root=plugin_root, project_dir=project_dir
        )
        for m in _ANY_ENV_BRACE_RE.finditer(arg):
            _add_env(m.group(1))

        # Handle value following a secret-like flag (`--token <secret>`)
        if pending_secret_flag is not None:
            flag_name = pending_secret_flag
            pending_secret_flag = None
            env_ref = _extract_env_var_ref(arg)
            if env_ref:
                _add_env(env_ref)
                sanitized.append(arg)
                continue
            if not arg.startswith("-") or _looks_like_secret_value(arg):
                inferred = _infer_env_var_from_flag(flag_name)
                _add_env(inferred)
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="mcp",
                        item=f"{server_name}.args.{flag_name}",
                        reason=(
                            "Literal secret in MCP CLI arg redacted; "
                            f"pass via env var '{inferred}'"
                        ),
                    )
                )
                sanitized.append(f"${{{inferred}}}")
                continue

        # Handle `--flag=value` form
        if arg.startswith("-") and "=" in arg:
            flag_part, _, val_part = arg.partition("=")
            env_ref = _extract_env_var_ref(val_part)
            if env_ref:
                _add_env(env_ref)
                sanitized.append(arg)
                continue
            if val_part and (
                _looks_like_secret_key(flag_part) or _looks_like_secret_value(val_part)
            ):
                inferred = _infer_env_var_from_flag(flag_part)
                _add_env(inferred)
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="mcp",
                        item=f"{server_name}.args.{flag_part}",
                        reason=(
                            "Literal secret in MCP CLI arg redacted; "
                            f"pass via env var '{inferred}'"
                        ),
                    )
                )
                sanitized.append(f"{flag_part}=${{{inferred}}}")
                continue

        # Standalone secret-prefixed positional arg
        if not arg.startswith("-") and not _extract_env_var_ref(arg) and _looks_like_secret_value(arg):
            _add_env("REDACTED_SECRET")
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="mcp",
                    item=f"{server_name}.args.secret",
                    reason=(
                        "Literal secret in MCP CLI arg redacted; "
                        "pass via env var 'REDACTED_SECRET'"
                    ),
                )
            )
            sanitized.append("${REDACTED_SECRET}")
            continue

        if arg.startswith("-") and "=" not in arg and _looks_like_secret_key(arg):
            pending_secret_flag = arg

        sanitized.append(arg)

    return sanitized


def _parse_mcp_servers_map(
    servers_obj: Any,
    *,
    source: str,
    scope: str,
    spec: HarnessSpec,
    plugin_root: Path | None = None,
    project_dir: Path | None = None,
) -> None:
    if not isinstance(servers_obj, dict):
        return
    # Unwrap {"mcpServers": {...}} if passed directly
    if "mcpServers" in servers_obj and isinstance(servers_obj["mcpServers"], dict):
        servers_map = servers_obj["mcpServers"]
    else:
        servers_map = servers_obj

    for name, cfg in servers_map.items():
        if not isinstance(name, str) or not isinstance(cfg, dict):
            continue

        raw_type = str(cfg.get("type", "")).strip().lower()
        if raw_type in ("http", "streamable-http", "streamablehttp", "sse"):
            transport = "http"
        elif raw_type == "stdio":
            transport = "stdio"
        elif "url" in cfg:
            transport = "http"
        elif "command" in cfg:
            transport = "stdio"
        else:
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="mcp",
                    item=name,
                    reason="MCP server entry missing both 'command' and 'url'",
                )
            )
            continue

        command: str | None = None
        args: list[str] = []
        cwd: str | None = None
        url: str | None = None
        env_vars: list[str] = []
        env_http_headers: dict[str, str] = {}
        bearer_token_env_var: str | None = None

        if transport == "stdio":
            raw_cmd = cfg.get("command")
            if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                continue
            command = _substitute_hook_vars(
                raw_cmd.strip(), plugin_root=plugin_root, project_dir=project_dir
            )
            raw_args = cfg.get("args")
            if isinstance(raw_args, list):
                args = _sanitize_mcp_args(
                    raw_args,
                    server_name=name,
                    scope=scope,
                    spec=spec,
                    env_vars=env_vars,
                    plugin_root=plugin_root,
                    project_dir=project_dir,
                )
            raw_cwd = cfg.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                cwd = _substitute_hook_vars(
                    raw_cwd.strip(), plugin_root=plugin_root, project_dir=project_dir
                )
        else:
            raw_url = cfg.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            url = _sanitize_url(
                raw_url.strip(), server_name=name, scope=scope, spec=spec
            )

        # Parse HTTP headers safely (env var references only; NEVER copy literals)
        headers = cfg.get("headers")
        if isinstance(headers, dict):
            for hdr_name, hdr_val in headers.items():
                if not isinstance(hdr_name, str) or not isinstance(hdr_val, str):
                    continue
                if hdr_name.lower() == "authorization":
                    bearer_var = _extract_bearer_env_var(hdr_val)
                    if bearer_var:
                        bearer_token_env_var = bearer_var
                        continue
                    env_ref = _extract_env_var_ref(hdr_val)
                    if env_ref:
                        env_http_headers[hdr_name] = env_ref
                        continue
                    spec.unmapped.append(
                        UnmappedItem(
                            vendor=VENDOR,
                            scope=scope,
                            category="mcp",
                            item=f"{name}.headers.{hdr_name}",
                            reason=(
                                "Literal Authorization header omitted for secret safety; "
                                "configure bearer_token_env_var instead"
                            ),
                        )
                    )
                else:
                    env_ref = _extract_env_var_ref(hdr_val)
                    if env_ref:
                        env_http_headers[hdr_name] = env_ref
                    else:
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope=scope,
                                category="mcp",
                                item=f"{name}.headers.{hdr_name}",
                                reason=(
                                    "Literal HTTP header value omitted for secret safety; "
                                    "use ${ENV_VAR} reference for env_http_headers"
                                ),
                            )
                        )

        # Parse env dict safely (env var names only; NEVER emit literal values)
        env_cfg = cfg.get("env")
        if isinstance(env_cfg, dict):
            for env_key, env_val in env_cfg.items():
                if not isinstance(env_key, str) or not env_key.strip():
                    continue
                if env_val is None or (isinstance(env_val, str) and not env_val.strip()):
                    if env_key not in env_vars:
                        env_vars.append(env_key)
                    continue
                val_str = str(env_val)
                env_ref = _extract_env_var_ref(val_str)
                if env_ref:
                    if env_ref not in env_vars:
                        env_vars.append(env_ref)
                else:
                    if env_key not in env_vars:
                        env_vars.append(env_key)
                    if _looks_like_secret_key(env_key) or _looks_like_secret_value(val_str):
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope=scope,
                                category="mcp",
                                item=f"{name}.env.{env_key}",
                                reason=(
                                    "Literal secret value in MCP env omitted; export "
                                    f"{env_key} in your shell environment instead"
                                ),
                            )
                        )

        enabled = True
        if "enabled" in cfg:
            enabled = bool(cfg["enabled"])
        elif cfg.get("disabled"):
            enabled = False

        spec.mcp_servers.append(
            McpServerSpec(
                name=name,
                transport=transport,
                command=command,
                args=args,
                url=url,
                cwd=cwd,
                env_vars=env_vars,
                env_http_headers=env_http_headers,
                bearer_token_env_var=bearer_token_env_var,
                enabled=enabled,
                source=source,
                scope=scope,
            )
        )


def _extract_plugin_mcp(
    plugin_root: Path,
    spec: HarnessSpec,
) -> None:
    mcp_json = plugin_root / ".mcp.json"
    data = _read_json(mcp_json)
    if data is not None:
        _parse_mcp_servers_map(
            data,
            source=str(mcp_json),
            scope="user",
            spec=spec,
            plugin_root=plugin_root,
        )

    for pjson_path in (
        plugin_root / "plugin.json",
        plugin_root / ".claude-plugin" / "plugin.json",
    ):
        pdata = _read_json(pjson_path)
        if not pdata or "mcpServers" not in pdata:
            continue
        mcp_field = pdata["mcpServers"]
        if isinstance(mcp_field, dict):
            _parse_mcp_servers_map(
                mcp_field,
                source=str(pjson_path),
                scope="user",
                spec=spec,
                plugin_root=plugin_root,
            )
        elif isinstance(mcp_field, str) and mcp_field.strip():
            rel_path = (plugin_root / mcp_field.strip()).resolve()
            rel_data = _read_json(rel_path)
            if rel_data is not None:
                _parse_mcp_servers_map(
                    rel_data,
                    source=str(rel_path),
                    scope="user",
                    spec=spec,
                    plugin_root=plugin_root,
                )


def _extract_user_mcp(
    claude_json_path: Path | None,
    claude_json: dict[str, Any] | None,
    enabled_plugins: list[tuple[str, str, Path | None]],
    spec: HarnessSpec,
) -> None:
    # 1. Enabled plugin MCP servers first
    for _, plugin_name, plugin_root in enabled_plugins:
        if plugin_name in CLAUDE_ONLY_PLUGINS or plugin_root is None:
            continue
        _extract_plugin_mcp(plugin_root, spec)

    # 2. User-level ~/.claude.json -> mcpServers (overrides plugin MCPs)
    if claude_json is not None and claude_json_path is not None:
        mcp_servers = claude_json.get("mcpServers")
        if isinstance(mcp_servers, dict):
            _parse_mcp_servers_map(
                mcp_servers,
                source=str(claude_json_path),
                scope="user",
                spec=spec,
            )


def _extract_project_mcp(
    project_dir: Path,
    claude_json_path: Path | None,
    claude_json: dict[str, Any] | None,
    spec: HarnessSpec,
) -> None:
    # 1. Project-specific entry in ~/.claude.json -> projects["<project>"].mcpServers
    if claude_json is not None and claude_json_path is not None:
        projects = claude_json.get("projects")
        if isinstance(projects, dict):
            keys_to_check = [str(project_dir)]
            resolved_str = str(project_dir.resolve())
            if resolved_str not in keys_to_check:
                keys_to_check.append(resolved_str)
            for key in keys_to_check:
                proj_cfg = projects.get(key)
                if isinstance(proj_cfg, dict) and isinstance(
                    proj_cfg.get("mcpServers"), dict
                ):
                    _parse_mcp_servers_map(
                        proj_cfg["mcpServers"],
                        source=f"{claude_json_path}#projects.{key}",
                        scope="project",
                        spec=spec,
                        project_dir=project_dir,
                    )

    # 2. <project>/.claude/.mcp.json
    claude_mcp = project_dir / ".claude" / ".mcp.json"
    data = _read_json(claude_mcp)
    if data is not None:
        _parse_mcp_servers_map(
            data,
            source=str(claude_mcp),
            scope="project",
            spec=spec,
            project_dir=project_dir,
        )

    # 3. <project>/.mcp.json (highest precedence)
    root_mcp = project_dir / ".mcp.json"
    data = _read_json(root_mcp)
    if data is not None:
        _parse_mcp_servers_map(
            data,
            source=str(root_mcp),
            scope="project",
            spec=spec,
            project_dir=project_dir,
        )


# ---------------------------------------------------------------------------
# Part 7: Statusline & TUI
# ---------------------------------------------------------------------------


def _extract_statusline(
    settings_pairs: list[tuple[Path, dict[str, Any]]],
    spec: HarnessSpec,
) -> None:
    theme: str | None = None
    use_custom = False
    for _, data in settings_pairs:
        if data.get("statusLine"):
            use_custom = True
        mapped_theme = _map_claude_theme(data.get("theme"))
        if mapped_theme is not None:
            theme = mapped_theme

    if theme is not None or use_custom:
        spec.tui = TuiSpec(
            theme=theme,
            status_line=list(DEFAULT_STATUS_LINE) if use_custom else [],
            use_custom_statusline=use_custom,
        )


# ---------------------------------------------------------------------------
# Top-level entrypoint
# ---------------------------------------------------------------------------


def _extract_model_preference(
    settings_pairs: list[tuple[Path, dict[str, Any]]],
    *,
    scope: str,
    spec: HarnessSpec,
) -> None:
    for _, data in settings_pairs:
        if "model" in data and data["model"]:
            mapped = _map_claude_model(
                data["model"],
                scope=scope,
                item_label="settings.model",
                unmapped=spec.unmapped,
            )
            if mapped is not None:
                spec.model = mapped


def extract_claude(req: ExtractRequest) -> HarnessSpec:
    """Extract a Codex 0.174.0 ``HarnessSpec`` from Claude Code configuration."""
    claude_home = req.claude_home.expanduser()
    claude_json_path = _resolve_claude_json_path(claude_home)
    claude_json = _read_json(claude_json_path) if claude_json_path else None

    user_spec = HarnessSpec()
    any_user_part = bool(req.effective_user_parts())
    if any_user_part:
        user_settings = _load_settings_pair(claude_home)
        enabled_plugins = _discover_enabled_plugins(claude_home, user_settings)

        if req.wants_user_part("instructions"):
            _extract_user_instructions(claude_home, enabled_plugins, user_spec)
            _extract_model_preference(user_settings, scope="user", spec=user_spec)
        if req.wants_user_part("skills"):
            _extract_user_skills(claude_home, enabled_plugins, user_spec)
        if req.wants_user_part("agents"):
            _extract_user_agents(claude_home, enabled_plugins, user_spec)
        if req.wants_user_part("permissions"):
            _extract_permissions(user_settings, scope="user", spec=user_spec)
        if req.wants_user_part("hooks"):
            _extract_user_hooks(user_settings, enabled_plugins, user_spec)
        if req.wants_user_part("mcp"):
            _extract_user_mcp(claude_json_path, claude_json, enabled_plugins, user_spec)
        if req.wants_user_part("statusline"):
            _extract_statusline(user_settings, user_spec)

    project_spec = HarnessSpec()
    if req.project_dir is not None:
        project_dir = req.project_dir.expanduser()
        project_settings = _load_settings_pair(project_dir / ".claude")

        if req.wants_project_part("instructions"):
            _extract_project_instructions(project_dir, project_spec)
            _extract_model_preference(
                project_settings, scope="project", spec=project_spec
            )
        if req.wants_project_part("skills"):
            _extract_project_skills(project_dir, project_spec)
        if req.wants_project_part("agents"):
            _extract_project_agents(project_dir, project_spec)
        if req.wants_project_part("permissions"):
            _extract_permissions(project_settings, scope="project", spec=project_spec)
        if req.wants_project_part("hooks"):
            _extract_project_hooks(project_dir, project_settings, project_spec)
        if req.wants_project_part("mcp"):
            _extract_project_mcp(
                project_dir, claude_json_path, claude_json, project_spec
            )
        if req.wants_project_part("statusline"):
            _extract_statusline(project_settings, project_spec)

    return user_spec.merge(project_spec)
