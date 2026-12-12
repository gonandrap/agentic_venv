"""Antigravity (AGY / Gemini CLI) harness extractor.

Extracts user-level and project-level AGY / Gemini CLI configuration into the
vendor-neutral ``HarnessSpec`` IR targeting OpenAI Codex CLI 0.174.0.

Security & safety guarantees:
- Python 3 stdlib only.
- NEVER reads ``.env`` files (e.g., ``~/.gemini/.env``).
- NEVER emits plaintext secrets/tokens/API keys (only env var names).
- Gracefully skips unreadable or system-protected files without crashing.
"""

from __future__ import annotations

import fnmatch
import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from codex_harness.models import (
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

VENDOR = "agy"

# Valid OpenAI Codex CLI 0.174.0 models and reasoning efforts.
VALID_CODEX_MODELS: frozenset[str] = frozenset(
    {
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-5.5",
    }
)
VALID_CODEX_EFFORTS: frozenset[str] = frozenset(
    {"low", "medium", "high", "xhigh", "max", "ultra"}
)

# Gemini CLI UI footer items -> Codex 0.174.0 [tui] status_line entries.
FOOTER_ITEM_MAP: dict[str, list[str]] = {
    "model": ["model-with-reasoning"],
    "context": ["context-used", "context-remaining"],
    "tokens": ["used-tokens"],
    "cwd": ["current-dir"],
    "sandbox": ["permissions"],
    "git": ["git-branch"],
    "branch": ["git-branch"],
    "git-branch": ["git-branch"],
}

# Gemini CLI hook event aliases -> Codex 0.174.0 hook event names.
GEMINI_HOOK_EVENT_MAP: dict[str, str] = {
    "SessionStart": "SessionStart",
    "SessionEnd": "SessionEnd",
    "UserPromptSubmit": "UserPromptSubmit",
    "BeforeAgent": "UserPromptSubmit",
    "PreToolUse": "PreToolUse",
    "BeforeTool": "PreToolUse",
    "PostToolUse": "PostToolUse",
    "AfterTool": "PostToolUse",
    "PreCompact": "PreCompact",
    "PreCompress": "PreCompact",
    "SubagentStart": "SubagentStart",
    "SubagentStop": "SubagentStop",
    "Stop": "Stop",
}

# Per-agent frontmatter keys that Codex 0.174.0 does NOT support.
UNSUPPORTED_AGENT_KEYS: tuple[str, ...] = (
    "sandbox",
    "sandbox_mode",
    "approval_policy",
    "isolation",
)

# Env / placeholder patterns.
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL
)
_EXACT_ENV_BRACE_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}$")
_EXACT_ENV_DOLLAR_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)$")
_BEARER_ENV_RE = re.compile(
    r"^Bearer\s+(?:\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*))$",
    re.IGNORECASE,
)
_ANY_ENV_BRACE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")
_PATH_MACRO_NAMES: frozenset[str] = frozenset(
    {
        "extensionPath",
        "pluginPath",
        "workspacePath",
        "projectDir",
        "CLAUDE_PLUGIN_ROOT",
    }
)
_SECRET_NAME_RE = re.compile(
    r"(?:api[_-]?key|token|secret|pass(?:word)?|auth|cred(?:ential)?|bearer|cookie|private[_-]?key)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"^(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|AIza[0-9A-Za-z_-]{16,}|xox[baprs]-[A-Za-z0-9-]{8,}|Bearer\s+\S+)",
    re.IGNORECASE,
)
_ARG_SECRET_FLAG_RE = re.compile(
    r"^(--?(?:[a-z0-9_-]*(?:api[_-]?key|token|secret|password)))=([^$\s].*)$",
    re.IGNORECASE,
)
_SEMVER_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


# ---------------------------------------------------------------------------
# Safe I/O & Parsing Helpers
# ---------------------------------------------------------------------------


def _is_forbidden_secret_file(path: Path) -> bool:
    name = path.name
    return name == ".env" or name.startswith(".env.")


def _safe_read_text(path: Path) -> str | None:
    if _is_forbidden_secret_file(path):
        return None
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _safe_read_json(path: Path) -> Any | None:
    text = _safe_read_text(path)
    if text is None or not text.strip():
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def _safe_read_toml(path: Path) -> dict[str, Any] | None:
    if _is_forbidden_secret_file(path):
        return None
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        if not raw.strip():
            return None
        data = tomllib.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return None


def _safe_iterdir(path: Path) -> list[Path]:
    try:
        if not path.is_dir():
            return []
        return sorted(path.iterdir(), key=lambda p: p.name)
    except OSError:
        return []


def _unquote_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return val[1:-1]
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "none", "~"):
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_unquote_yaml_scalar(part) for part in inner.split(",")]
    return val


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse leading YAML frontmatter using stdlib only; return (meta, body)."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    yaml_block = m.group(1)
    body = text[m.end() :]
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    current_block_key: str | None = None
    block_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal current_block_key, block_lines
        if current_block_key is not None:
            meta[current_block_key] = " ".join(
                ln.strip() for ln in block_lines if ln.strip()
            )
            current_block_key = None
            block_lines = []

    for raw_line in yaml_block.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()

        if current_block_key is not None:
            if not stripped or line.startswith((" ", "\t")):
                block_lines.append(stripped)
                continue
            _flush_block()

        if not stripped or stripped.startswith("#"):
            continue

        if current_list_key is not None and re.match(r"^\s*-\s+", line):
            item_raw = re.sub(r"^\s*-\s+", "", line, count=1)
            meta[current_list_key].append(_unquote_yaml_scalar(item_raw))
            continue

        current_list_key = None
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        if not key:
            continue
        rest_stripped = rest.strip()
        if rest_stripped in (">", "|", ">-", "|-"):
            current_block_key = key
            block_lines = []
        elif not rest_stripped:
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _unquote_yaml_scalar(rest_stripped)

    _flush_block()
    return meta, body


def _parse_semver(version: Any) -> tuple[int, int, int]:
    if not isinstance(version, str):
        return (0, 0, 0)
    m = _SEMVER_RE.search(version)
    if not m:
        return (0, 0, 0)
    return (
        int(m.group(1) or 0),
        int(m.group(2) or 0),
        int(m.group(3) or 0),
    )


def _match_override_pattern(target_paths: list[str], pattern: str) -> bool:
    pat = pattern.strip()
    if not pat:
        return False
    # Normalize trailing /* or /** so `/Users/foo/*` matches `/Users/foo` as well
    # as `/Users/foo/subproject`.
    prefix: str | None = None
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
    elif pat.endswith("/*"):
        prefix = pat[:-2].rstrip("/")

    for target in target_paths:
        if fnmatch.fnmatch(target, pat) or fnmatch.fnmatch(target + "/", pat):
            return True
        if prefix is not None and (
            target == prefix or target.startswith(prefix + "/")
        ):
            return True
    return False


def _is_extension_enabled(
    ext_name: str,
    enablement: dict[str, Any] | None,
    target_paths: list[str],
) -> bool:
    if not enablement:
        return True

    # Support optional list-based schemas: {"enabled": [...]} / {"disabled": [...]}
    if "enabled" in enablement and isinstance(enablement["enabled"], list):
        return ext_name in enablement["enabled"]
    if "disabled" in enablement and isinstance(enablement["disabled"], list):
        if ext_name in enablement["disabled"]:
            return False

    if ext_name not in enablement:
        # When an explicit per-extension map is present, unlisted extensions
        # are treated as disabled.
        has_per_ext_entries = any(
            k not in ("enabled", "disabled") for k in enablement
        )
        return not has_per_ext_entries

    entry = enablement[ext_name]
    if isinstance(entry, bool):
        return entry
    if not isinstance(entry, dict):
        return True
    if "enabled" in entry and isinstance(entry["enabled"], bool):
        if not entry["enabled"]:
            return False

    overrides = entry.get("overrides")
    if isinstance(overrides, list) and overrides:
        has_positive = any(
            isinstance(p, str) and not p.strip().startswith("!")
            for p in overrides
        )
        # If only negative overrides exist, start enabled; otherwise require a
        # matching positive override.
        state = not has_positive
        for raw_pat in overrides:
            if not isinstance(raw_pat, str) or not raw_pat.strip():
                continue
            pat = raw_pat.strip()
            if pat.startswith("!"):
                if _match_override_pattern(target_paths, pat[1:]):
                    state = False
            else:
                if _match_override_pattern(target_paths, pat):
                    state = True
        return state

    return True


def _discover_enabled_extensions(
    gemini_home: Path, project_dir: Path | None
) -> list[tuple[str, Path]]:
    ext_root = gemini_home / "extensions"
    entries = _safe_iterdir(ext_root)
    if not entries:
        return []

    enablement_data = _safe_read_json(ext_root / "extension-enablement.json")
    enablement = enablement_data if isinstance(enablement_data, dict) else None

    target_base = project_dir if project_dir is not None else gemini_home.parent
    target_paths = [str(target_base)]
    try:
        resolved = str(target_base.resolve())
        if resolved not in target_paths:
            target_paths.append(resolved)
    except OSError:
        pass

    enabled: list[tuple[str, Path]] = []
    for child in entries:
        if child.name.startswith("."):
            continue
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        if _is_extension_enabled(child.name, enablement, target_paths):
            enabled.append((child.name, child))
    return enabled


def _discover_plugins(gemini_home: Path) -> list[tuple[str, Path]]:
    plugins_root = gemini_home / "config" / "plugins"
    plugins: list[tuple[str, Path]] = []
    for child in _safe_iterdir(plugins_root):
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir():
                plugins.append((child.name, child))
        except OSError:
            continue
    return plugins


def _expand_path_macros(
    text: str,
    *,
    extension_path: Path | None = None,
    plugin_path: Path | None = None,
    project_dir: Path | None = None,
) -> str:
    out = text
    if extension_path is not None:
        out = out.replace("${extensionPath}", str(extension_path))
    if plugin_path is not None:
        out = out.replace("${pluginPath}", str(plugin_path))
        out = out.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_path))
    if project_dir is not None:
        out = out.replace("${workspacePath}", str(project_dir))
        out = out.replace("${projectDir}", str(project_dir))
    return out


def _extract_exact_env_var(value: str) -> str | None:
    stripped = value.strip()
    m = _EXACT_ENV_BRACE_RE.match(stripped)
    if m and m.group(1) not in _PATH_MACRO_NAMES:
        return m.group(1)
    m = _EXACT_ENV_DOLLAR_RE.match(stripped)
    if m and m.group(1) not in _PATH_MACRO_NAMES:
        return m.group(1)
    return None


def _looks_like_secret(name: str, value: str) -> bool:
    if _SECRET_VALUE_RE.search(value.strip()):
        return True
    if _SECRET_NAME_RE.search(name) and value.strip() and not _extract_exact_env_var(value):
        return True
    return False


def _sanitize_url(
    url: str,
    server_name: str,
    scope: str,
    unmapped: list[UnmappedItem],
) -> str:
    """Strip literal credentials from URL userinfo or secret query parameters."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url

    changed = False
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, hostport = netloc.rpartition("@")
        if ":" in userinfo:
            netloc = hostport
            changed = True
            unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="mcp",
                    item=f"{server_name}.url",
                    reason="Literal credentials stripped from MCP URL userinfo for secret safety",
                )
            )

    query = parts.query
    if query:
        kept_params: list[tuple[str, str]] = []
        for k, v in parse_qsl(query, keep_blank_values=True):
            if _looks_like_secret(k, v):
                changed = True
                unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="mcp",
                        item=f"{server_name}.url.{k}",
                        reason="Literal secret query parameter stripped from MCP URL; use env headers instead",
                    )
                )
            else:
                kept_params.append((k, v))
        if changed:
            query = urlencode(kept_params)

    if not changed:
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


# ---------------------------------------------------------------------------
# 1. Instructions
# ---------------------------------------------------------------------------


def _extract_rules_dir(
    rules_dir: Path,
    scope: str,
    title_prefix: str,
    spec: HarnessSpec,
) -> None:
    for path in _safe_iterdir(rules_dir):
        if path.suffix.lower() != ".md":
            continue
        raw = _safe_read_text(path)
        if raw is None:
            continue
        meta, body = _parse_frontmatter(raw)
        trigger = meta.get("trigger")
        if isinstance(trigger, str) and trigger.strip():
            trig_norm = trigger.strip().lower()
            if trig_norm != "always_on":
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="instructions",
                        item=str(path.name),
                        reason=(
                            f"AGY rule has restrictive trigger '{trigger}' "
                            "(only always_on or unconditional rules map to Codex instructions)"
                        ),
                    )
                )
                continue
        content = body.strip()
        if not content:
            continue
        title = (
            str(meta.get("name") or meta.get("title") or "").strip()
            or f"{title_prefix}: {path.stem}"
        )
        spec.instructions.append(
            InstructionBlock(
                source=str(path),
                scope=scope,
                title=title,
                content=content,
            )
        )
        if path.stem.lower() == "caveman" and spec.caveman_mode is None:
            spec.caveman_mode = "full"


def _extract_markdown_instruction(
    path: Path, scope: str, title: str, spec: HarnessSpec
) -> None:
    raw = _safe_read_text(path)
    if raw is None:
        return
    _, body = _parse_frontmatter(raw)
    content = body.strip()
    if not content:
        return
    spec.instructions.append(
        InstructionBlock(
            source=str(path),
            scope=scope,
            title=title,
            content=content,
        )
    )


def _extract_user_instructions(gemini_home: Path, spec: HarnessSpec) -> None:
    _extract_rules_dir(
        gemini_home / "config" / "rules",
        scope="user",
        title_prefix="AGY Rule",
        spec=spec,
    )
    _extract_markdown_instruction(
        gemini_home / "AGENTS.md",
        scope="user",
        title="AGY Global AGENTS.md",
        spec=spec,
    )
    _extract_markdown_instruction(
        gemini_home / "GEMINI.md",
        scope="user",
        title="AGY Global GEMINI.md",
        spec=spec,
    )
    for plugin_name, plugin_dir in _discover_plugins(gemini_home):
        _extract_rules_dir(
            plugin_dir / "rules",
            scope="user",
            title_prefix=f"AGY Plugin Rule ({plugin_name})",
            spec=spec,
        )


def _extract_project_instructions(project_dir: Path, spec: HarnessSpec) -> None:
    for rel, title in (
        (project_dir / "AGENTS.md", "Project AGENTS.md"),
        (project_dir / "GEMINI.md", "Project GEMINI.md"),
        (project_dir / "CONTEXT.md", "Project CONTEXT.md"),
        (project_dir / ".gemini" / "GEMINI.md", "Project .gemini/GEMINI.md"),
    ):
        _extract_markdown_instruction(rel, scope="project", title=title, spec=spec)

    _extract_rules_dir(
        project_dir / ".gemini" / "rules",
        scope="project",
        title_prefix="Project AGY Rule",
        spec=spec,
    )


# ---------------------------------------------------------------------------
# 2. Skills
# ---------------------------------------------------------------------------


def _read_skill_dir(skill_dir: Path, scope: str) -> SkillRef | None:
    skill_md = skill_dir / "SKILL.md"
    raw = _safe_read_text(skill_md)
    if raw is None or not raw.strip():
        return None
    meta, _ = _parse_frontmatter(raw)
    name = str(meta.get("name") or "").strip() or skill_dir.name
    if not name:
        return None
    return SkillRef(
        name=name,
        source_path=skill_dir,
        scope=scope,
        vendor=VENDOR,
    )


def _extract_user_skills(
    gemini_home: Path,
    agents_home: Path,
    enabled_extensions: list[tuple[str, Path]],
    spec: HarnessSpec,
) -> None:
    # Deduplicate by SKILL.md frontmatter `name`, preferring highest rank:
    #   tier 1: extensions & plugins (ordered by semver, then plugin > extension)
    #   tier 2: <agents_home>/skills/*
    #   tier 3: <gemini_home>/skills/* (most specific user skills)
    ranked: dict[str, tuple[tuple[int, tuple[int, int, int], int], SkillRef]] = {}

    def _register(
        ref: SkillRef | None,
        tier: int,
        semver: tuple[int, int, int] = (0, 0, 0),
        tie: int = 0,
    ) -> None:
        if ref is None:
            return
        rank = (tier, semver, tie)
        existing = ranked.get(ref.name)
        if existing is None or rank >= existing[0]:
            ranked[ref.name] = (rank, ref)

    # 1a. Enabled extensions: <ext>/skills/* and extension-root <ext>/SKILL.md
    for _, ext_dir in enabled_extensions:
        ext_manifest = _safe_read_json(ext_dir / "gemini-extension.json")
        ext_ver = (
            _parse_semver(ext_manifest.get("version"))
            if isinstance(ext_manifest, dict)
            else (0, 0, 0)
        )
        # Extension-root SKILL.md (e.g. single-skill extension)
        _register(_read_skill_dir(ext_dir, "user"), tier=1, semver=ext_ver, tie=0)
        for skill_dir in _safe_iterdir(ext_dir / "skills"):
            if skill_dir.name.startswith("."):
                continue
            _register(
                _read_skill_dir(skill_dir, "user"), tier=1, semver=ext_ver, tie=0
            )

    # 1b. AGY plugins: <gemini_home>/config/plugins/*/skills/*
    for _, plugin_dir in _discover_plugins(gemini_home):
        plugin_manifest = _safe_read_json(plugin_dir / "plugin.json")
        plugin_ver = (
            _parse_semver(plugin_manifest.get("version"))
            if isinstance(plugin_manifest, dict)
            else (0, 0, 0)
        )
        for skill_dir in _safe_iterdir(plugin_dir / "skills"):
            if skill_dir.name.startswith("."):
                continue
            _register(
                _read_skill_dir(skill_dir, "user"),
                tier=1,
                semver=plugin_ver,
                tie=1,
            )

    # 2. Cross-agent user skills: <agents_home>/skills/*
    for skill_dir in _safe_iterdir(agents_home / "skills"):
        if skill_dir.name.startswith("."):
            continue
        _register(_read_skill_dir(skill_dir, "user"), tier=2)

    # 3. Direct user AGY skills: <gemini_home>/skills/*
    for skill_dir in _safe_iterdir(gemini_home / "skills"):
        if skill_dir.name.startswith("."):
            continue
        _register(_read_skill_dir(skill_dir, "user"), tier=3)

    for _, ref in ranked.values():
        spec.skills.append(ref)


def _extract_project_skills(project_dir: Path, spec: HarnessSpec) -> None:
    # .agents/skills/* first, then .gemini/skills/* (most specific overrides).
    for skills_root in (
        project_dir / ".agents" / "skills",
        project_dir / ".gemini" / "skills",
    ):
        for skill_dir in _safe_iterdir(skills_root):
            if skill_dir.name.startswith("."):
                continue
            ref = _read_skill_dir(skill_dir, "project")
            if ref is not None:
                spec.skills.append(ref)


# ---------------------------------------------------------------------------
# 3. Agents
# ---------------------------------------------------------------------------


def _map_agent_model_and_effort(
    name: str, meta: dict[str, Any]
) -> tuple[str, str]:
    raw_model = str(meta.get("model") or "").strip()
    raw_effort = str(
        meta.get("model_reasoning_effort")
        or meta.get("reasoning_effort")
        or meta.get("effort")
        or ""
    ).strip().lower()

    if raw_model in VALID_CODEX_MODELS:
        model = raw_model
    elif raw_model:
        low = raw_model.lower()
        tokens = set(re.split(r"[^a-z0-9]+", low))
        if "flash-lite" in low or (
            tokens & {"lite", "nano", "mini", "haiku", "fast"}
        ):
            model = "gpt-6-luna"
        elif tokens & {"pro", "ultra", "opus", "fable", "thinking", "deep"}:
            model = "gpt-6.2-astra"
        else:
            model = "gpt-6.2-sol"
    else:
        name_low = name.lower()
        if any(tok in name_low for tok in ("review", "architect", "audit")):
            model = "gpt-6.2-astra"
        else:
            model = "gpt-6.2-sol"

    if raw_effort in VALID_CODEX_EFFORTS:
        effort = raw_effort
    else:
        effort = "high" if model == "gpt-6.2-astra" else "medium"

    return model, effort


def _normalize_tool_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [part.strip() for part in val.split(",") if part.strip()]
    return []


def _parse_agent_file(
    path: Path, scope: str, spec: HarnessSpec
) -> AgentSpec | None:
    raw = _safe_read_text(path)
    if raw is None or not raw.strip():
        return None
    meta, body = _parse_frontmatter(raw)
    name = str(meta.get("name") or "").strip() or path.stem
    body_clean = body.strip()

    description = str(meta.get("description") or "").strip()
    if not description:
        for line in body_clean.splitlines():
            s = line.strip().lstrip("#").strip()
            if s:
                description = s[:200]
                break
        if not description:
            description = f"AGY agent {name}"

    model, effort = _map_agent_model_and_effort(name, meta)
    features: dict[str, bool] = {}

    allowed_tools = _normalize_tool_list(meta.get("tools"))
    disallowed_tools = _normalize_tool_list(
        meta.get("disallowedTools") or meta.get("disallowed_tools")
    )
    shell_names = {"bash", "run_shell_command", "shell", "shell_tool"}
    if any(t.lower() in shell_names for t in disallowed_tools):
        features["shell_tool"] = False
    elif allowed_tools and not any(
        t.lower() in shell_names for t in allowed_tools
    ):
        features["shell_tool"] = False

    notes: list[str] = []
    if allowed_tools:
        notes.append(f"Allowed tools: {', '.join(allowed_tools)}.")
    if disallowed_tools:
        notes.append(f"Disallowed tools: {', '.join(disallowed_tools)}.")
    if meta.get("readonly") is True or meta.get("read_only") is True:
        notes.append("Read-only agent: do not modify files.")
        features["shell_tool"] = False

    dev_instructions = body_clean
    if notes:
        suffix = "\n\n## Tool Restrictions\n" + "\n".join(f"- {n}" for n in notes)
        dev_instructions = (dev_instructions + suffix).strip()

    for key in UNSUPPORTED_AGENT_KEYS:
        if key in meta and meta[key] not in (None, "", False):
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="agents",
                    item=f"{name}.{key}={meta[key]}",
                    reason=(
                        "Codex 0.174.0 does not support per-agent sandbox, "
                        "approval_policy, or isolation overrides"
                    ),
                )
            )

    return AgentSpec(
        name=name,
        description=description,
        developer_instructions=dev_instructions,
        model=model,
        reasoning_effort=effort,
        features=features,
        source=str(path),
        scope=scope,
    )


def _extract_agents_dir(
    agents_dir: Path, scope: str, spec: HarnessSpec
) -> None:
    for path in _safe_iterdir(agents_dir):
        if path.suffix.lower() != ".md":
            continue
        agent = _parse_agent_file(path, scope, spec)
        if agent is not None:
            spec.agents.append(agent)


def _extract_user_agents(
    gemini_home: Path,
    enabled_extensions: list[tuple[str, Path]],
    spec: HarnessSpec,
) -> None:
    # Least specific -> most specific so user agents override plugin/extension agents.
    for _, ext_dir in enabled_extensions:
        _extract_agents_dir(ext_dir / "agents", "user", spec)
    for _, plugin_dir in _discover_plugins(gemini_home):
        _extract_agents_dir(plugin_dir / "agents", "user", spec)
    _extract_agents_dir(gemini_home / "config" / "agents", "user", spec)
    _extract_agents_dir(gemini_home / "agents", "user", spec)


def _extract_project_agents(project_dir: Path, spec: HarnessSpec) -> None:
    _extract_agents_dir(project_dir / ".agents" / "agents", "project", spec)
    _extract_agents_dir(project_dir / ".gemini" / "agents", "project", spec)


# ---------------------------------------------------------------------------
# 4. Permissions (policies/*.toml)
# ---------------------------------------------------------------------------


def _map_policy_decision(raw: Any) -> str | None:
    val = str(raw or "").strip().lower()
    if val == "allow":
        return "allow"
    if val in ("deny", "forbidden", "block"):
        return "forbidden"
    if val in ("ask_user", "ask", "prompt"):
        return "prompt"
    return None


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, str):
        return [val] if val.strip() else []
    if isinstance(val, list):
        return [str(x) for x in val if isinstance(x, str) and x.strip()]
    return []


def _extract_policies_dir(
    policies_dir: Path,
    scope: str,
    spec: HarnessSpec,
    mcp_tool_policies: dict[str, dict[str, Any]],
) -> None:
    for path in _safe_iterdir(policies_dir):
        if path.suffix.lower() != ".toml":
            continue
        data = _safe_read_toml(path)
        if not data:
            continue

        raw_rules = data.get("rule") or data.get("rules")
        if not isinstance(raw_rules, list):
            continue

        for entry in raw_rules:
            if not isinstance(entry, dict):
                continue
            decision = _map_policy_decision(entry.get("decision"))
            if decision is None:
                continue

            justification = str(
                entry.get("description")
                or entry.get("justification")
                or entry.get("reason")
                or f"AGY policy from {path.name}"
            ).strip()

            mcp_name = str(
                entry.get("mcpName")
                or entry.get("mcp_name")
                or entry.get("serverName")
                or entry.get("server_name")
                or ""
            ).strip()

            tool_names = _as_str_list(
                entry.get("toolName") or entry.get("tool_name")
            )
            cmd_prefixes = _as_str_list(
                entry.get("commandPrefix")
                or entry.get("command_prefix")
                or entry.get("commandPrefixes")
                or entry.get("command_prefixes")
            )
            cmd_regex = str(
                entry.get("commandRegex") or entry.get("command_regex") or ""
            ).strip()

            # Case 1: MCP policy rule (explicit mcpName)
            if mcp_name:
                specific_tools = [t for t in tool_names if t != "*"]
                if specific_tools:
                    bucket = mcp_tool_policies.setdefault(
                        mcp_name,
                        {
                            "allow": [],
                            "deny": [],
                            "scope": scope,
                            "source": str(path),
                        },
                    )
                    # Project scope overrides user scope on same MCP server
                    if scope == "project" and bucket["scope"] == "user":
                        bucket["allow"] = []
                        bucket["deny"] = []
                        bucket["scope"] = "project"
                        bucket["source"] = str(path)
                    target_key = "allow" if decision == "allow" else (
                        "deny" if decision == "forbidden" else None
                    )
                    if target_key is not None:
                        for t in specific_tools:
                            if t not in bucket[target_key]:
                                bucket[target_key].append(t)
                    else:
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope=scope,
                                category="permissions",
                                item=f"mcp:{mcp_name}",
                                reason=f"MCP prompt policy ({len(specific_tools)} tools) recorded without static allow/deny list",
                            )
                        )
                continue

            # Case 2: Shell command policy (run_shell_command / shell / Bash)
            is_shell = any(
                t.lower() in ("run_shell_command", "shell", "bash")
                for t in tool_names
            ) or (not tool_names and (cmd_prefixes or cmd_regex))

            if is_shell:
                for prefix in cmd_prefixes:
                    stripped = prefix.strip()
                    if not stripped:
                        continue
                    if "*" in stripped or "?" in stripped:
                        if decision == "forbidden":
                            spec.bash_guards.append(
                                BashGuardRule(
                                    pattern=stripped,
                                    reason=justification,
                                    source=str(path),
                                    scope=scope,
                                )
                            )
                        else:
                            spec.unmapped.append(
                                UnmappedItem(
                                    vendor=VENDOR,
                                    scope=scope,
                                    category="permissions",
                                    item=stripped,
                                    reason="Wildcard shell allow prefix cannot be represented as Codex prefix_rule",
                                )
                            )
                        continue
                    try:
                        tokens = shlex.split(stripped)
                    except ValueError:
                        tokens = stripped.split()
                    if not tokens:
                        continue
                    spec.rules.append(
                        RuleSpec(
                            pattern=tokens,
                            decision=decision,
                            justification=justification,
                            match=[shlex.join(tokens)],
                            source=str(path),
                            scope=scope,
                        )
                    )
                if cmd_regex:
                    if decision == "forbidden":
                        spec.bash_guards.append(
                            BashGuardRule(
                                pattern=cmd_regex,
                                reason=justification,
                                source=str(path),
                                scope=scope,
                                is_regex=True,
                            )
                        )
                    else:
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope=scope,
                                category="permissions",
                                item=cmd_regex,
                                reason="Regex shell allow policy has no Codex prefix_rule equivalent",
                            )
                        )
                continue

            # Case 3: mcp__<server>__<tool> format without explicit mcpName
            handled_mcp = False
            for tn in tool_names:
                if tn.startswith("mcp__") and tn.count("__") >= 2:
                    _, srv, tool = tn.split("__", 2)
                    if srv and tool and tool != "*":
                        handled_mcp = True
                        bucket = mcp_tool_policies.setdefault(
                            srv,
                            {
                                "allow": [],
                                "deny": [],
                                "scope": scope,
                                "source": str(path),
                            },
                        )
                        target_key = "allow" if decision == "allow" else (
                            "deny" if decision == "forbidden" else None
                        )
                        if target_key and tool not in bucket[target_key]:
                            bucket[target_key].append(tool)
            if handled_mcp:
                continue

            # Case 4: Other non-shell/non-MCP tool policies
            if tool_names:
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="permissions",
                        item=", ".join(tool_names),
                        reason=(
                            f"AGY tool policy ({decision}) has no direct "
                            "Codex execpolicy equivalent"
                        ),
                    )
                )


def _apply_mcp_tool_policies(
    spec: HarnessSpec, mcp_tool_policies: dict[str, dict[str, Any]]
) -> None:
    if not mcp_tool_policies:
        return
    by_name = {srv.name: srv for srv in spec.mcp_servers}
    for mcp_name, bucket in mcp_tool_policies.items():
        allowed: list[str] = bucket["allow"]
        denied: list[str] = bucket["deny"]
        srv = by_name.get(mcp_name)
        if srv is not None:
            for t in allowed:
                if t not in srv.enabled_tools:
                    srv.enabled_tools.append(t)
            for t in denied:
                if t not in srv.disabled_tools:
                    srv.disabled_tools.append(t)
        else:
            parts: list[str] = []
            if allowed:
                parts.append(f"allow={len(allowed)} tools")
            if denied:
                parts.append(f"deny={len(denied)} tools")
            summary = ", ".join(parts) or "policy"
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=bucket["scope"],
                    category="permissions",
                    item=f"mcp:{mcp_name}",
                    reason=(
                        f"MCP tool policy ({summary}) has no matching MCP "
                        "server in extracted harness"
                    ),
                )
            )


# ---------------------------------------------------------------------------
# 5. Hooks
# ---------------------------------------------------------------------------


def _parse_hooks_dict(
    hooks_obj: Any,
    *,
    scope: str,
    source: str,
    source_label: str,
    spec: HarnessSpec,
    extension_path: Path | None = None,
    project_dir: Path | None = None,
) -> None:
    if not isinstance(hooks_obj, dict):
        return

    # Support nested {"hooks": {...}} wrapper (e.g. hooks/hooks.json)
    if (
        "hooks" in hooks_obj
        and isinstance(hooks_obj["hooks"], dict)
        and len(hooks_obj) == 1
    ):
        hooks_obj = hooks_obj["hooks"]

    for raw_event, entries in hooks_obj.items():
        if not isinstance(entries, list):
            continue
        mapped_event = GEMINI_HOOK_EVENT_MAP.get(raw_event)
        if mapped_event is None or mapped_event not in SUPPORTED_HOOK_EVENTS:
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="hooks",
                    item=f"{source_label}:{raw_event}",
                    reason=(
                        f"Gemini CLI hook event '{raw_event}' is not supported "
                        "by Codex 0.174.0"
                    ),
                )
            )
            continue

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            matcher_raw = entry.get("matcher")
            matcher = str(matcher_raw).strip() if matcher_raw else None
            nested = entry.get("hooks")
            hook_items = nested if isinstance(nested, list) else [entry]

            for item in hook_items:
                if not isinstance(item, dict):
                    continue
                cmd_raw = item.get("command")
                if not isinstance(cmd_raw, str) or not cmd_raw.strip():
                    continue
                cmd = _expand_path_macros(
                    cmd_raw.strip(),
                    extension_path=extension_path,
                    project_dir=project_dir,
                )
                timeout_raw = item.get("timeout", 5)
                try:
                    timeout = int(timeout_raw)
                except (TypeError, ValueError):
                    timeout = 5
                status_msg = item.get("statusMessage") or item.get(
                    "status_message"
                ) or item.get("name")
                spec.hooks.append(
                    HookSpec(
                        event=mapped_event,
                        matcher=matcher,
                        command=cmd,
                        timeout=timeout,
                        status_message=(
                            str(status_msg).strip() if status_msg else None
                        ),
                        source=source,
                        scope=scope,
                    )
                )


def _extract_trusted_hooks(
    gemini_home: Path,
    project_dir: Path | None,
    spec: HarnessSpec,
) -> None:
    if project_dir is None:
        return
    trusted_path = gemini_home / "trusted_hooks.json"
    data = _safe_read_json(trusted_path)
    if not isinstance(data, dict):
        return

    project_keys = {str(project_dir)}
    try:
        project_keys.add(str(project_dir.resolve()))
    except OSError:
        pass

    existing_cmds = {h.command.strip() for h in spec.hooks if h.command.strip()}

    for raw_proj, entries in data.items():
        if not isinstance(raw_proj, str):
            continue
        candidate_keys = {raw_proj}
        try:
            candidate_keys.add(str(Path(raw_proj).resolve()))
        except OSError:
            pass
        if not (project_keys & candidate_keys):
            continue

        if isinstance(entries, list):
            items = entries
        elif isinstance(entries, dict):
            items = [
                {"name": k, **(v if isinstance(v, dict) else {"command": v})}
                for k, v in entries.items()
            ]
        else:
            continue

        for item in items:
            if isinstance(item, str):
                name: str | None = None
                cmd = item.strip()
                if ":" in cmd:
                    prefix, _, rest = cmd.partition(":")
                    if prefix and " " not in prefix and "/" not in prefix:
                        name = prefix.strip()
                        cmd = rest.strip()
                if not cmd or cmd in existing_cmds:
                    continue
                existing_cmds.add(cmd)
                spec.hooks.append(
                    HookSpec(
                        event="PostToolUse",
                        matcher=None,
                        command=cmd,
                        timeout=5,
                        status_message=(
                            f"Trusted AGY hook: {name}"
                            if name
                            else "Trusted AGY hook"
                        ),
                        source=str(trusted_path),
                        scope="project",
                    )
                )
            elif isinstance(item, dict):
                cmd_raw = str(item.get("command") or "").strip()
                if not cmd_raw or cmd_raw in existing_cmds:
                    continue
                raw_event = str(item.get("event") or "PostToolUse").strip()
                mapped_event = GEMINI_HOOK_EVENT_MAP.get(raw_event)
                if mapped_event is None or mapped_event not in SUPPORTED_HOOK_EVENTS:
                    spec.unmapped.append(
                        UnmappedItem(
                            vendor=VENDOR,
                            scope="project",
                            category="hooks",
                            item=f"trusted_hooks:{raw_event}",
                            reason=(
                                f"Trusted hook event '{raw_event}' is not "
                                "supported by Codex 0.174.0"
                            ),
                        )
                    )
                    continue
                existing_cmds.add(cmd_raw)
                spec.hooks.append(
                    HookSpec(
                        event=mapped_event,
                        matcher=item.get("matcher"),
                        command=cmd_raw,
                        timeout=int(item.get("timeout", 5)),
                        status_message=item.get("name")
                        or item.get("statusMessage"),
                        source=str(trusted_path),
                        scope="project",
                    )
                )


def _extract_user_hooks(
    gemini_home: Path,
    user_settings: dict[str, Any] | None,
    enabled_extensions: list[tuple[str, Path]],
    spec: HarnessSpec,
) -> None:
    if isinstance(user_settings, dict) and "hooks" in user_settings:
        _parse_hooks_dict(
            user_settings.get("hooks"),
            scope="user",
            source=str(gemini_home / "settings.json"),
            source_label="settings.json",
            spec=spec,
        )

    plugin_names = {name for name, _ in _discover_plugins(gemini_home)}
    added_caveman = False
    added_superpowers = False

    for ext_name, ext_dir in enabled_extensions:
        ext_low = ext_name.lower()
        if ext_low == "caveman":
            added_caveman = True
            spec.caveman_mode = spec.caveman_mode or "full"
            spec.hooks.append(
                HookSpec(
                    event="SessionStart",
                    matcher="startup|resume|clear|compact",
                    timeout=5,
                    status_message="Loading caveman mode",
                    source=str(ext_dir),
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
                    source=str(ext_dir),
                    scope="user",
                    builtin_script="caveman-mode-tracker.py",
                )
            )
            continue

        if ext_low == "superpowers":
            added_superpowers = True
            spec.hooks.append(
                HookSpec(
                    event="SessionStart",
                    matcher="startup|clear|compact",
                    timeout=5,
                    status_message="Loading superpowers skill discipline",
                    source=str(ext_dir),
                    scope="user",
                    builtin_script="superpowers-bootstrap.py",
                )
            )
            continue

        # Parse generic / Gemini-only extension hooks (e.g. ralph -> AfterAgent)
        found_hooks = False
        ext_hooks_json = _safe_read_json(ext_dir / "hooks" / "hooks.json")
        if isinstance(ext_hooks_json, dict):
            found_hooks = True
            _parse_hooks_dict(
                ext_hooks_json,
                scope="user",
                source=str(ext_dir / "hooks" / "hooks.json"),
                source_label=ext_name,
                spec=spec,
                extension_path=ext_dir,
            )

        ext_manifest = _safe_read_json(ext_dir / "gemini-extension.json")
        if isinstance(ext_manifest, dict) and isinstance(
            ext_manifest.get("hooks"), dict
        ):
            found_hooks = True
            _parse_hooks_dict(
                ext_manifest["hooks"],
                scope="user",
                source=str(ext_dir / "gemini-extension.json"),
                source_label=ext_name,
                spec=spec,
                extension_path=ext_dir,
            )

        if not found_hooks and ext_low == "ralph":
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope="user",
                    category="hooks",
                    item="ralph:AfterAgent",
                    reason=(
                        "Ralph loop relies on Gemini-only AfterAgent hook "
                        "which has no Codex 0.174.0 equivalent"
                    ),
                )
            )

    # Also emit superpowers builtin hook if installed as an AGY plugin
    if not added_superpowers and "superpowers" in plugin_names:
        spec.hooks.append(
            HookSpec(
                event="SessionStart",
                matcher="startup|clear|compact",
                timeout=5,
                status_message="Loading superpowers skill discipline",
                source=str(gemini_home / "config" / "plugins" / "superpowers"),
                scope="user",
                builtin_script="superpowers-bootstrap.py",
            )
        )
    if not added_caveman and "caveman" in plugin_names:
        spec.caveman_mode = spec.caveman_mode or "full"
        spec.hooks.append(
            HookSpec(
                event="SessionStart",
                matcher="startup|resume|clear|compact",
                timeout=5,
                status_message="Loading caveman mode",
                source=str(gemini_home / "config" / "plugins" / "caveman"),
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
                source=str(gemini_home / "config" / "plugins" / "caveman"),
                scope="user",
                builtin_script="caveman-mode-tracker.py",
            )
        )


def _extract_project_hooks(
    gemini_home: Path,
    project_dir: Path,
    project_settings: dict[str, Any] | None,
    spec: HarnessSpec,
) -> None:
    if isinstance(project_settings, dict) and "hooks" in project_settings:
        _parse_hooks_dict(
            project_settings.get("hooks"),
            scope="project",
            source=str(project_dir / ".gemini" / "settings.json"),
            source_label="project settings.json",
            spec=spec,
            project_dir=project_dir,
        )
    _extract_trusted_hooks(gemini_home, project_dir, spec)


# ---------------------------------------------------------------------------
# 6. MCP Servers
# ---------------------------------------------------------------------------


def _parse_mcp_server_entry(
    name: str,
    cfg: Any,
    *,
    scope: str,
    source: str,
    spec: HarnessSpec,
    extension_path: Path | None = None,
    plugin_path: Path | None = None,
    project_dir: Path | None = None,
) -> McpServerSpec | None:
    if not isinstance(cfg, dict):
        return None

    def _expand(s: str) -> str:
        return _expand_path_macros(
            s,
            extension_path=extension_path,
            plugin_path=plugin_path,
            project_dir=project_dir,
        )

    raw_url = cfg.get("url") or cfg.get("httpUrl") or cfg.get("serverUrl")
    raw_cmd = cfg.get("command")
    raw_type = str(cfg.get("type") or cfg.get("transport") or "").strip().lower()

    if raw_url or raw_type in ("http", "streamable-http", "sse"):
        transport = "http"
    elif raw_cmd:
        transport = "stdio"
    else:
        return None

    env_vars: list[str] = []
    env_http_headers: dict[str, str] = {}
    bearer_token_env_var: str | None = None

    def _add_env_var(var: str) -> None:
        if var and var not in _PATH_MACRO_NAMES and var not in env_vars:
            env_vars.append(var)

    # Process env dict: NEVER copy literal secret values, only env var names.
    raw_env = cfg.get("env")
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            key_str = str(k).strip()
            if not key_str:
                continue
            if isinstance(v, str):
                ref = _extract_exact_env_var(v)
                if ref is not None:
                    _add_env_var(ref)
                else:
                    embedded = [
                        m.group(1)
                        for m in _ANY_ENV_BRACE_RE.finditer(v)
                        if m.group(1) not in _PATH_MACRO_NAMES
                    ]
                    if embedded:
                        for ev in embedded:
                            _add_env_var(ev)
                    else:
                        _add_env_var(key_str)
                        if v.strip() and _looks_like_secret(key_str, v):
                            spec.unmapped.append(
                                UnmappedItem(
                                    vendor=VENDOR,
                                    scope=scope,
                                    category="mcp",
                                    item=f"{name}.env.{key_str}",
                                    reason=(
                                        "Literal secret value omitted from MCP "
                                        f"env; forwarded via env var '{key_str}'"
                                    ),
                                )
                            )
            else:
                _add_env_var(key_str)
    elif isinstance(raw_env, list):
        for item in raw_env:
            if isinstance(item, str) and item.strip():
                _add_env_var(item.strip())

    # Process HTTP headers: map ${ENV_VAR} -> env_http_headers / bearer_token_env_var
    raw_headers = cfg.get("headers") or cfg.get("httpHeaders")
    if isinstance(raw_headers, dict):
        for h_name, h_val in raw_headers.items():
            header_key = str(h_name).strip()
            if not header_key or not isinstance(h_val, str):
                continue
            val_stripped = h_val.strip()
            if header_key.lower() == "authorization":
                m_bearer = _BEARER_ENV_RE.match(val_stripped)
                if m_bearer:
                    bearer_token_env_var = m_bearer.group(1) or m_bearer.group(2)
                    continue
                ref = _extract_exact_env_var(val_stripped)
                if ref is not None:
                    env_http_headers[header_key] = ref
                    continue
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="mcp",
                        item=f"{name}.headers.{header_key}",
                        reason=(
                            "Literal Authorization header omitted for secret "
                            "safety; use ${ENV_VAR} placeholder"
                        ),
                    )
                )
                continue

            ref = _extract_exact_env_var(val_stripped)
            if ref is not None:
                env_http_headers[header_key] = ref
            else:
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="mcp",
                        item=f"{name}.headers.{header_key}",
                        reason=(
                            "Literal HTTP header value omitted for secret "
                            "safety; use ${ENV_VAR} placeholder for env_http_headers"
                        ),
                    )
                )

    # Expand command / args / cwd / url safely
    command: str | None = None
    args: list[str] = []
    cwd: str | None = None
    url: str | None = None

    if transport == "stdio":
        command = _expand(str(raw_cmd).strip())
        raw_args = cfg.get("args")
        if isinstance(raw_args, list):
            pending_secret_flag: str | None = None
            for a in raw_args:
                expanded = _expand(str(a))
                for m in _ANY_ENV_BRACE_RE.finditer(expanded):
                    _add_env_var(m.group(1))
                if pending_secret_flag is not None:
                    flag_name = pending_secret_flag
                    pending_secret_flag = None
                    if not expanded.startswith("-") and not _extract_exact_env_var(
                        expanded
                    ):
                        inferred_var = re.sub(
                            r"[^A-Za-z0-9]+", "_", flag_name.lstrip("-")
                        ).upper()
                        _add_env_var(inferred_var)
                        spec.unmapped.append(
                            UnmappedItem(
                                vendor=VENDOR,
                                scope=scope,
                                category="mcp",
                                item=f"{name}.args.{flag_name}",
                                reason=(
                                    "Literal secret in MCP CLI arg redacted; "
                                    f"pass via env var '{inferred_var}'"
                                ),
                            )
                        )
                        args.append(f"${{{inferred_var}}}")
                        continue
                m_secret_arg = _ARG_SECRET_FLAG_RE.match(expanded)
                if m_secret_arg:
                    flag_name = m_secret_arg.group(1)
                    inferred_var = re.sub(
                        r"[^A-Za-z0-9]+", "_", flag_name.lstrip("-")
                    ).upper()
                    _add_env_var(inferred_var)
                    spec.unmapped.append(
                        UnmappedItem(
                            vendor=VENDOR,
                            scope=scope,
                            category="mcp",
                            item=f"{name}.args.{flag_name}",
                            reason=(
                                "Literal secret in MCP CLI arg redacted; "
                                f"pass via env var '{inferred_var}'"
                            ),
                        )
                    )
                    args.append(f"{flag_name}=${{{inferred_var}}}")
                else:
                    if expanded.startswith("-") and _SECRET_NAME_RE.search(
                        expanded.lstrip("-")
                    ) and "=" not in expanded:
                        pending_secret_flag = expanded
                    args.append(expanded)
        raw_cwd = cfg.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cwd = _expand(raw_cwd.strip())
    else:
        url = _sanitize_url(
            _expand(str(raw_url).strip()),
            server_name=name,
            scope=scope,
            unmapped=spec.unmapped,
        )

    enabled = True
    if cfg.get("disabled") is True or cfg.get("enabled") is False:
        enabled = False

    enabled_tools = _as_str_list(
        cfg.get("includeTools") or cfg.get("enabled_tools")
    )
    disabled_tools = _as_str_list(
        cfg.get("excludeTools") or cfg.get("disabled_tools")
    )

    return McpServerSpec(
        name=name,
        transport=transport,
        command=command,
        args=args,
        url=url,
        cwd=cwd,
        env_vars=env_vars,
        env_http_headers=env_http_headers,
        bearer_token_env_var=bearer_token_env_var,
        enabled_tools=enabled_tools,
        disabled_tools=disabled_tools,
        enabled=enabled,
        source=source,
        scope=scope,
    )


def _extract_mcp_servers_map(
    servers_obj: Any,
    *,
    scope: str,
    source: str,
    spec: HarnessSpec,
    extension_path: Path | None = None,
    plugin_path: Path | None = None,
    project_dir: Path | None = None,
) -> None:
    if not isinstance(servers_obj, dict):
        return
    if "mcpServers" in servers_obj and isinstance(
        servers_obj["mcpServers"], dict
    ):
        servers_obj = servers_obj["mcpServers"]
    for name, cfg in servers_obj.items():
        if not isinstance(name, str) or not name.strip():
            continue
        srv = _parse_mcp_server_entry(
            name.strip(),
            cfg,
            scope=scope,
            source=source,
            spec=spec,
            extension_path=extension_path,
            plugin_path=plugin_path,
            project_dir=project_dir,
        )
        if srv is not None:
            spec.mcp_servers.append(srv)


def _extract_user_mcp(
    gemini_home: Path,
    user_settings: dict[str, Any] | None,
    enabled_extensions: list[tuple[str, Path]],
    spec: HarnessSpec,
) -> None:
    # 1. Enabled extensions: <ext>/gemini-extension.json and optional <ext>/.mcp.json
    for _, ext_dir in enabled_extensions:
        ext_manifest_path = ext_dir / "gemini-extension.json"
        ext_manifest = _safe_read_json(ext_manifest_path)
        if isinstance(ext_manifest, dict) and isinstance(
            ext_manifest.get("mcpServers"), dict
        ):
            _extract_mcp_servers_map(
                ext_manifest["mcpServers"],
                scope="user",
                source=str(ext_manifest_path),
                spec=spec,
                extension_path=ext_dir,
            )
        ext_mcp_path = ext_dir / ".mcp.json"
        ext_mcp = _safe_read_json(ext_mcp_path)
        if isinstance(ext_mcp, dict):
            _extract_mcp_servers_map(
                ext_mcp,
                scope="user",
                source=str(ext_mcp_path),
                spec=spec,
                extension_path=ext_dir,
            )

    # 2. AGY plugins: <gemini_home>/config/plugins/*/{plugin.json, .mcp.json}
    for _, plugin_dir in _discover_plugins(gemini_home):
        loaded_mcp_paths: set[Path] = set()
        plugin_json_path = plugin_dir / "plugin.json"
        plugin_json = _safe_read_json(plugin_json_path)
        if isinstance(plugin_json, dict):
            mcp_field = plugin_json.get("mcpServers")
            if isinstance(mcp_field, dict):
                _extract_mcp_servers_map(
                    mcp_field,
                    scope="user",
                    source=str(plugin_json_path),
                    spec=spec,
                    plugin_path=plugin_dir,
                )
            elif isinstance(mcp_field, str) and mcp_field.strip():
                ref_path = (plugin_dir / mcp_field).resolve()
                ref_data = _safe_read_json(ref_path)
                if isinstance(ref_data, dict):
                    loaded_mcp_paths.add(ref_path)
                    _extract_mcp_servers_map(
                        ref_data,
                        scope="user",
                        source=str(ref_path),
                        spec=spec,
                        plugin_path=plugin_dir,
                    )

        dot_mcp_path = plugin_dir / ".mcp.json"
        try:
            resolved_dot_mcp = dot_mcp_path.resolve()
        except OSError:
            resolved_dot_mcp = dot_mcp_path
        if resolved_dot_mcp not in loaded_mcp_paths:
            dot_mcp = _safe_read_json(dot_mcp_path)
            if isinstance(dot_mcp, dict):
                _extract_mcp_servers_map(
                    dot_mcp,
                    scope="user",
                    source=str(dot_mcp_path),
                    spec=spec,
                    plugin_path=plugin_dir,
                )

    # 3. User settings.json mcpServers (if present)
    if isinstance(user_settings, dict) and isinstance(
        user_settings.get("mcpServers"), dict
    ):
        _extract_mcp_servers_map(
            user_settings["mcpServers"],
            scope="user",
            source=str(gemini_home / "settings.json"),
            spec=spec,
        )


def _extract_project_mcp(
    project_dir: Path,
    project_settings: dict[str, Any] | None,
    spec: HarnessSpec,
) -> None:
    if isinstance(project_settings, dict) and isinstance(
        project_settings.get("mcpServers"), dict
    ):
        _extract_mcp_servers_map(
            project_settings["mcpServers"],
            scope="project",
            source=str(project_dir / ".gemini" / "settings.json"),
            spec=spec,
            project_dir=project_dir,
        )

    mcp_cfg_path = project_dir / ".gemini" / "mcp_config.json"
    mcp_cfg = _safe_read_json(mcp_cfg_path)
    if isinstance(mcp_cfg, dict):
        _extract_mcp_servers_map(
            mcp_cfg,
            scope="project",
            source=str(mcp_cfg_path),
            spec=spec,
            project_dir=project_dir,
        )


# ---------------------------------------------------------------------------
# 7. Statusline / UI
# ---------------------------------------------------------------------------


def _extract_statusline(
    settings: dict[str, Any] | None, scope: str, spec: HarnessSpec
) -> None:
    if not isinstance(settings, dict):
        return
    ui = settings.get("ui")
    if not isinstance(ui, dict):
        return

    raw_theme = ui.get("theme")
    theme: str | None = None
    if isinstance(raw_theme, str) and raw_theme.strip():
        t_low = raw_theme.strip().lower()
        if t_low == "ansi":
            theme = "ansi"
        elif t_low in ("dark", "light"):
            theme = t_low
        else:
            theme = "ansi"
            spec.unmapped.append(
                UnmappedItem(
                    vendor=VENDOR,
                    scope=scope,
                    category="statusline",
                    item=f"ui.theme={raw_theme}",
                    reason=(
                        f"Gemini CLI theme '{raw_theme}' has no exact Codex "
                        "theme equivalent; defaulted to 'ansi'"
                    ),
                )
            )

    status_line: list[str] = []
    footer = ui.get("footer")
    if isinstance(footer, dict) and isinstance(footer.get("items"), list):
        for raw_item in footer["items"]:
            if not isinstance(raw_item, str) or not raw_item.strip():
                continue
            key = raw_item.strip().lower()
            mapped = FOOTER_ITEM_MAP.get(key)
            if mapped:
                for entry in mapped:
                    if entry not in status_line:
                        status_line.append(entry)
            else:
                spec.unmapped.append(
                    UnmappedItem(
                        vendor=VENDOR,
                        scope=scope,
                        category="statusline",
                        item=raw_item.strip(),
                        reason=(
                            f"Gemini CLI footer item '{raw_item.strip()}' has "
                            "no direct Codex status_line equivalent"
                        ),
                    )
                )

    spec.tui = TuiSpec(
        theme=theme,
        status_line=status_line,
        use_custom_statusline=False,
    )


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def extract_agy(req: ExtractRequest) -> HarnessSpec:
    """Extract Antigravity (AGY / Gemini CLI) user and/or project harness."""
    gemini_home = req.gemini_home
    agents_home = req.agents_home
    project_dir = req.project_dir

    user_spec = HarnessSpec()
    project_spec = HarnessSpec()
    mcp_tool_policies: dict[str, dict[str, Any]] = {}

    needs_user = any(
        req.wants_user_part(p)
        for p in (
            "instructions",
            "skills",
            "agents",
            "permissions",
            "hooks",
            "mcp",
            "statusline",
        )
    )

    user_settings: dict[str, Any] | None = None
    enabled_extensions: list[tuple[str, Path]] = []

    if needs_user:
        raw_user_settings = _safe_read_json(gemini_home / "settings.json")
        user_settings = (
            raw_user_settings if isinstance(raw_user_settings, dict) else None
        )
        if any(
            req.wants_user_part(p) for p in ("skills", "agents", "hooks", "mcp")
        ):
            enabled_extensions = _discover_enabled_extensions(
                gemini_home, project_dir
            )

        if req.wants_user_part("instructions"):
            _extract_user_instructions(gemini_home, user_spec)
        if req.wants_user_part("skills"):
            _extract_user_skills(
                gemini_home, agents_home, enabled_extensions, user_spec
            )
        if req.wants_user_part("agents"):
            _extract_user_agents(gemini_home, enabled_extensions, user_spec)
        if req.wants_user_part("permissions"):
            _extract_policies_dir(
                gemini_home / "policies", "user", user_spec, mcp_tool_policies
            )
        if req.wants_user_part("hooks"):
            _extract_user_hooks(
                gemini_home, user_settings, enabled_extensions, user_spec
            )
        if req.wants_user_part("mcp"):
            _extract_user_mcp(
                gemini_home, user_settings, enabled_extensions, user_spec
            )
        if req.wants_user_part("statusline"):
            _extract_statusline(user_settings, "user", user_spec)

    if project_dir is not None:
        raw_proj_settings = _safe_read_json(
            project_dir / ".gemini" / "settings.json"
        )
        project_settings = (
            raw_proj_settings if isinstance(raw_proj_settings, dict) else None
        )

        if req.wants_project_part("instructions"):
            _extract_project_instructions(project_dir, project_spec)
        if req.wants_project_part("skills"):
            _extract_project_skills(project_dir, project_spec)
        if req.wants_project_part("agents"):
            _extract_project_agents(project_dir, project_spec)
        if req.wants_project_part("permissions"):
            _extract_policies_dir(
                project_dir / ".gemini" / "policies",
                "project",
                project_spec,
                mcp_tool_policies,
            )
        if req.wants_project_part("hooks"):
            _extract_project_hooks(
                gemini_home, project_dir, project_settings, project_spec
            )
        if req.wants_project_part("mcp"):
            _extract_project_mcp(project_dir, project_settings, project_spec)
        if req.wants_project_part("statusline"):
            _extract_statusline(project_settings, "project", project_spec)

    merged = user_spec.merge(project_spec)
    _apply_mcp_tool_policies(merged, mcp_tool_policies)
    return merged.normalized()


__all__ = ["extract_agy"]
