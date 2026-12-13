"""MCP server compiler (<=14c shortening, ps/pv/pu partition, /bin/sh & mcp-remote bridges),
5-tier permission/sandbox lattice, Starlark .rules, and model/effort mapper (SPEC-02 §§6-7, ARCH-01 §6).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

import tomlkit

from agentic_venv.models import (
    DiagnosticWarning,
    EnvironmentBundle,
    EnvWriteResult,
    GitRoots,
    HookItem,
    ManifestEnvItem,
    MCPServerItem,
    PermissionRule,
    PortIds,
    PortOptions,
    SecurityTier,
    VendorId,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.translators.rules_memory import (
    _apply_codex_4layer_patch,
    _ensure_agy_plugin_json,
    _is_within,
    _register_exclude_paths,
    _resolve_codex_trust,
)
from agentic_venv.utils.paths import canonical_path, ensure_dir_0700
from agentic_venv.utils.redact import scrub_text, shannon_entropy

_ENV_EXPR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:([:?+-])([^}]*))?\}")
_PURE_VAR_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_BEARER_VAR_RE = re.compile(r"(?i)^Bearer\s+\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_SECRET_KEY_NAME_RE = re.compile(r"(?i)(?:SECRET|TOKEN|PASSWORD|PASSWD|API[-_]?KEY|PRIVATE[-_]?KEY|ACCESS[-_]?KEY|AUTH)")
_LITERAL_SECRET_TOKEN_RE = re.compile(
    r"\bsk-[A-Za-z0-9_-]{8,}\b|\bxox[baprs]-[A-Za-z0-9-]{8,}\b|(?i:\b(?:Bearer|Basic))\s+(?!\$\{?)[A-Za-z0-9._~+/=-]{8,}"
)


def _shorten_mcp_name(name: str) -> tuple[str, bool]:
    if len(name) <= 14:
        return name, False
    digest4 = hashlib.sha256(name.encode("utf-8")).hexdigest()[:4]
    return f"{name[:8]}-{digest4}", True


def _extract_env_vars(s: str, ignore_names: set[str] | None = None) -> list[str]:
    ig = ignore_names or set()
    out: list[str] = []
    for m in _ENV_EXPR_RE.finditer(s):
        vname = m.group(1)
        if vname not in ig and vname not in out:
            out.append(vname)
    return out


def _has_defaulted_env(s: str, ignore_names: set[str] | None = None) -> bool:
    ig = ignore_names or set()
    for m in _ENV_EXPR_RE.finditer(s):
        if m.group(1) not in ig and m.group(2) is not None:
            return True
    return False


def _sh_dq_preserve_env(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`")
    return f'"{escaped}"'


def _build_sh_stdio_command(
    cmd: str,
    args: list[str],
    composite_env: dict[str, str],
) -> tuple[str, list[str]]:
    parts: list[str] = []
    for k, v in composite_env.items():
        parts.append(f"export {k}={_sh_dq_preserve_env(v)}")
    cmd_tokens = [_sh_dq_preserve_env(t) if (_ENV_EXPR_RE.search(t) or any(c.isspace() for c in t)) else shlex.quote(t) for t in [cmd, *args]]
    parts.append("exec " + " ".join(cmd_tokens))
    return "/bin/sh", ["-c", "; ".join(parts)]


def _build_mcp_remote_bridge(url: str, headers: dict[str, str]) -> tuple[str, list[str], bool]:
    """Build stdio npx mcp-remote bridge; returns (command, args, used_sh_wrapper)."""
    if not headers and not _ENV_EXPR_RE.search(url):
        return "npx", ["-y", "mcp-remote", url], False

    if _ENV_EXPR_RE.search(url):
        hdr_parts: list[str] = []
        for hk, hv in headers.items():
            hdr_parts.extend(["--header", _sh_dq_preserve_env(f"{hk}: {hv}")])
        script = f"exec npx -y mcp-remote {_sh_dq_preserve_env(url)}" + (" " + " ".join(hdr_parts) if hdr_parts else "")
        return "/bin/sh", ["-c", script], True

    # Pass static URL as $0 so URL characters are never shell-interpreted
    hdr_parts = []
    for hk, hv in headers.items():
        hdr_parts.extend(["--header", _sh_dq_preserve_env(f"{hk}: {hv}")])
    script = 'exec npx -y mcp-remote "$0"' + (" " + " ".join(hdr_parts) if hdr_parts else "")
    return "/bin/sh", ["-c", script, url], True


def _has_plaintext_mcp_secret(srv: MCPServerItem) -> bool:
    for mapping in (srv.env, srv.headers):
        for k, v in mapping.items():
            val = v.strip()
            if not val or "${" in val or val.startswith("$"):
                continue
            if _LITERAL_SECRET_TOKEN_RE.search(val) or scrub_text(val)[1] > 0:
                return True
            if _SECRET_KEY_NAME_RE.search(k) and len(val) >= 8 and val.lower() not in ("true", "false", "none", "null") and not val.isdigit():
                return True
            if len(val) > 20 and not val.startswith(("http://", "https://", "/", "./", "../")) and shannon_entropy(val) > 4.2:
                return True

    for tok in [*(srv.args or []), srv.url or ""]:
        if not tok or "${" in tok:
            continue
        if _LITERAL_SECRET_TOKEN_RE.search(tok) or scrub_text(tok)[1] > 0:
            return True
    return False


def _rewrite_plugin_root(val: str, dst: VendorId, plugin_root_dir: str | None) -> str:
    if dst == "agy":
        return val.replace("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}")
    if dst == "claude":
        if plugin_root_dir and "${PLUGIN_ROOT}" in val:
            return val.replace("${PLUGIN_ROOT}", "${CLAUDE_PLUGIN_ROOT}")
        return val
    if plugin_root_dir:
        real_pr = canonical_path(plugin_root_dir)
        return val.replace("${CLAUDE_PLUGIN_ROOT}", real_pr).replace("${PLUGIN_ROOT}", real_pr)
    return val


def map_model_and_effort(
    src: VendorId,
    dst: VendorId,
    source_model: str | None,
    source_effort: str | None,
    opts: PortOptions,
) -> tuple[list[str], list[DiagnosticWarning]]:
    """Map source model capability tier and reasoning effort onto target CLI flags (SPEC-02 §7.4)."""
    flags: list[str] = []
    warnings: list[DiagnosticWarning] = []
    implied_effort: str | None = None

    has_explicit_eff = bool(opts.target_effort and opts.target_effort.strip())
    clean_src_eff: str | None = None
    if source_effort and source_effort.strip() and source_effort.strip().lower() != "auto":
        clean_src_eff = source_effort.strip()

    if opts.target_model:
        flags.extend(["-m", opts.target_model] if dst == "codex" else ["--model", opts.target_model])
    elif source_model and source_model.strip():
        m_low = source_model.strip().lower()
        if src == dst:
            flags.extend(["-m", source_model.strip()] if dst == "codex" else ["--model", source_model.strip()])
        else:
            is_frontier = "opus" in m_low or m_low in ("o3", "pro") or ("gemini" in m_low and "pro" in m_low)
            is_fast = "haiku" in m_low or "mini" in m_low or "flash_lite" in m_low or "flash-lite" in m_low or m_low == "flash"
            if is_frontier:
                if dst == "claude":
                    flags.extend(["--model", "opus"])
                elif clean_src_eff is None and not has_explicit_eff:
                    implied_effort = "high"
            elif is_fast:
                if dst == "claude":
                    flags.extend(["--model", "haiku"])
                elif clean_src_eff is None and not has_explicit_eff:
                    implied_effort = "low"
            warnings.append(
                DiagnosticWarning(
                    code="INFO_MODEL_TIER_MAPPED",
                    severity="info",
                    message=f"Mapped source model '{source_model}' ({src}) to {dst} capability tier.",
                    item_ref=source_model,
                )
            )

    eff_raw = (opts.target_effort.strip() if has_explicit_eff and opts.target_effort else None) or clean_src_eff or implied_effort
    if eff_raw:
        eff = eff_raw.lower()
        mapped_eff: str | None = None
        if has_explicit_eff and opts.target_effort:
            mapped_eff = opts.target_effort.strip()
        elif eff in ("none", "minimal"):
            if dst in ("claude", "agy"):
                mapped_eff = "low"
                warnings.append(
                    DiagnosticWarning(
                        code="WARN_EFFORT_ROUNDED_UP",
                        severity="warning",
                        message=f"Source effort '{eff}' rounded up to 'low' (lowest universally supported in {dst}).",
                        item_ref=eff_raw,
                    )
                )
            else:
                mapped_eff = "minimal"
        elif eff in ("low", "medium", "high"):
            mapped_eff = eff
        elif eff == "xhigh":
            mapped_eff = "max" if dst == "claude" else "xhigh"
        elif eff in ("max", "ultra", "persistent"):
            if src == dst and dst == "codex" and eff in ("ultra", "persistent"):
                mapped_eff = eff
            elif dst == "codex":
                mapped_eff = "xhigh"
            else:
                mapped_eff = "max"
        elif src == dst:
            mapped_eff = eff

        if mapped_eff:
            if dst == "codex":
                flags.extend(["-c", f'model_reasoning_effort="{mapped_eff}"'])
            else:
                flags.extend(["--effort", mapped_eff])

    return flags, warnings


def _canonicalize_prefix_preserving_glob(path_str: str) -> str:
    """Resolve realpath on the longest existing non-glob prefix while keeping trailing glob/missing segments."""
    norm = os.path.normpath(path_str)
    if norm == "/":
        return "/"
    is_abs = norm.startswith("/")
    parts = [p for p in norm.split("/") if p]
    glob_idx = len(parts)
    for idx, seg in enumerate(parts):
        if any(ch in seg for ch in ("*", "?", "[")):
            glob_idx = idx
            break

    for split_i in range(glob_idx, 0, -1):
        cand_prefix = ("/" if is_abs else "") + "/".join(parts[:split_i])
        if os.path.exists(cand_prefix) or os.path.islink(cand_prefix):
            real_pref = os.path.realpath(cand_prefix)
            rem = parts[split_i:]
            return os.path.join(real_pref, *rem) if rem else real_pref
    return norm


def _anchor_claude_paths(expr: str, src: VendorId, wt_real: str) -> list[str]:
    raw = expr.strip()
    trailing_slash = raw.endswith("/") and raw not in ("/", "//")
    if raw.startswith("//"):
        orig_abs = os.path.normpath("/" + raw.lstrip("/"))
        resolved = _canonicalize_prefix_preserving_glob(orig_abs)
    elif raw.startswith("~/"):
        orig_abs = os.path.normpath(os.path.expanduser(raw))
        resolved = _canonicalize_prefix_preserving_glob(orig_abs)
    elif raw.startswith("./"):
        rel_in = raw[2:].strip("/")
        if not rel_in:
            return ["./*"]
        orig_abs = os.path.normpath(os.path.join(wt_real, rel_in))
        resolved = _canonicalize_prefix_preserving_glob(orig_abs)
    elif raw.startswith("/"):
        direct_resolved = _canonicalize_prefix_preserving_glob(raw)
        if _is_within(direct_resolved, wt_real):
            orig_abs = direct_resolved
            resolved = direct_resolved
        elif src == "claude":
            orig_abs = os.path.normpath(os.path.join(wt_real, raw.lstrip("/")))
            resolved = _canonicalize_prefix_preserving_glob(orig_abs)
        else:
            orig_abs = os.path.normpath(raw)
            resolved = direct_resolved
    else:
        orig_abs = os.path.normpath(os.path.join(wt_real, raw))
        resolved = _canonicalize_prefix_preserving_glob(orig_abs)

    if _is_within(resolved, wt_real):
        rel = os.path.relpath(resolved, wt_real).replace("\\", "/")
        if rel == ".":
            return ["./**"]
        base_rel = f"./{rel}"
        if not base_rel.endswith("*") and (trailing_slash or os.path.isdir(resolved)):
            return [base_rel, f"{base_rel.rstrip('/')}/**"]
        return [base_rel]

    clean_tail = orig_abs.lstrip("/")
    anchored = f"//{clean_tail}"
    if anchored.endswith("*"):
        return [anchored]
    return [anchored, f"{anchored.rstrip('/')}/**"]


def _resolve_agy_perm_path(expr: str, src: VendorId, wt_real: str) -> str:
    raw = expr.strip()
    if raw.startswith("//"):
        return "/" + raw.lstrip("/")
    if raw.startswith("~/"):
        return os.path.expanduser(raw)
    if raw.startswith("./"):
        return os.path.normpath(os.path.join(wt_real, raw[2:]))
    if raw.startswith("/"):
        if src == "claude" and (Path(wt_real) / raw.lstrip("/")).exists():
            return os.path.normpath(os.path.join(wt_real, raw.lstrip("/")))
        return raw
    return os.path.normpath(os.path.join(wt_real, raw))


def _parse_mcp_perm_expr(expr: str) -> tuple[str, str]:
    raw = expr.strip()
    if raw.startswith("mcp__"):
        rest = raw[len("mcp__") :]
        if "__" in rest:
            srv, tool = rest.split("__", 1)
            return srv, tool or "*"
        return rest, "*"
    if raw.startswith("mcp(") and raw.endswith(")"):
        inner = raw[4:-1]
        if "/" in inner:
            srv, tool = inner.split("/", 1)
            return srv, tool or "*"
        return inner, "*"
    if "/" in raw:
        srv, tool = raw.split("/", 1)
        return srv, tool or "*"
    return raw, "*"


def _try_parse_prefix_tokens(expr: str, is_regex: bool) -> list[str] | None:
    if is_regex:
        return None
    raw = expr.strip()
    if raw.endswith(" *"):
        raw = raw[:-2].strip()
    elif raw.endswith("*"):
        return None
    if any(ch in raw for ch in ("*", "?", "[", "]", "|", ";", "&", "$", "`", "(", ")", "<", ">", "\n")):
        return None
    try:
        tokens = shlex.split(raw)
    except ValueError:
        return None
    return tokens if tokens else None


def _build_codex_guard_hook(
    dst_wt: Path,
    ids: PortIds,
    idx: int,
    script_body: str,
    tx: TransactionManager,
    dry_run: bool,
) -> HookItem:
    rel_script = f".port_session/{ids.port_id}/hooks/perm-guard-{idx}.py"
    abs_script = dst_wt / rel_script
    if not dry_run:
        tx.write_created_file(abs_script, script_body, mode=0o700)
    cmd_str = f"{shlex.quote(sys.executable)} {shlex.quote(str(abs_script))}"
    return HookItem(
        event="PreToolUse",
        handler_type="command",
        matcher="^(shell_command|exec_command|local_shell)$",
        command=cmd_str,
        timeout_sec=15,
        on_failure="block",
        sha256=hashlib.sha256(script_body.encode("utf-8")).hexdigest(),
    )


def _compile_single_mcp_for_claude(srv: MCPServerItem, dst: VendorId) -> dict[str, Any]:
    out: dict[str, Any] = {"type": srv.transport}
    if srv.transport == "stdio":
        cmd = _rewrite_plugin_root(srv.command or "", dst, srv.plugin_root_dir)
        args = [_rewrite_plugin_root(a, dst, srv.plugin_root_dir) for a in srv.args]
        out["command"] = cmd
        if args:
            out["args"] = args
        env_map = dict(srv.env)
        for pv in srv.env_vars_passthrough:
            env_map.setdefault(pv, f"${{{pv}}}")
        if env_map:
            out["env"] = env_map
        if srv.cwd:
            out["cwd"] = srv.cwd
    else:
        out["url"] = srv.url or ""
        hdrs = dict(srv.headers)
        if srv.bearer_token_env_var and "Authorization" not in hdrs:
            hdrs["Authorization"] = f"Bearer ${{{srv.bearer_token_env_var}}}"
        if hdrs:
            out["headers"] = hdrs
    return out


def _compile_single_mcp_for_codex(
    srv: MCPServerItem,
    res: EnvWriteResult,
    w_codes: list[str],
) -> dict[str, Any]:
    passthrough_vars = list(srv.env_vars_passthrough)
    static_env: dict[str, str] = {}
    composite_env: dict[str, str] = {}
    for ek, ev in srv.env.items():
        if ev.strip() == f"${{{ek}}}":
            if ek not in passthrough_vars:
                passthrough_vars.append(ek)
        elif _ENV_EXPR_RE.search(ev):
            composite_env[ek] = ev
            for ref_v in _extract_env_vars(ev):
                if ref_v not in passthrough_vars:
                    passthrough_vars.append(ref_v)
        else:
            static_env[ek] = ev

    if srv.transport in ("stdio", "sse"):
        if srv.transport == "sse":
            cmd = "npx"
            args = ["-y", "mcp-remote", srv.url or ""]
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE",
                    severity="warning",
                    message=f"Bridged legacy SSE MCP server '{srv.name}' via npx mcp-remote.",
                    item_ref=srv.name,
                )
            )
            w_codes.append("WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE")
        else:
            cmd = _rewrite_plugin_root(srv.command or "", "codex", srv.plugin_root_dir)
            args = [_rewrite_plugin_root(a, "codex", srv.plugin_root_dir) for a in srv.args]

        needs_sh = bool(composite_env) or bool(_ENV_EXPR_RE.search(cmd)) or any(bool(_ENV_EXPR_RE.search(a)) for a in args)
        for tok in [cmd, *args]:
            for ref_v in _extract_env_vars(tok):
                if ref_v not in passthrough_vars:
                    passthrough_vars.append(ref_v)

        if needs_sh:
            cmd, args = _build_sh_stdio_command(cmd, args, composite_env)
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED",
                    severity="warning",
                    message=f"Wrapped MCP server '{srv.name}' in /bin/sh -c for runtime env expansion.",
                    item_ref=srv.name,
                )
            )
            w_codes.append("WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED")

        cfg: dict[str, Any] = {"command": cmd, "args": args}
        if static_env:
            cfg["env"] = static_env
        if passthrough_vars:
            cfg["env_vars"] = passthrough_vars
        if srv.cwd:
            cfg["cwd"] = canonical_path(srv.cwd) if os.path.exists(srv.cwd) else srv.cwd
        return cfg

    # HTTP transport for Codex
    url = srv.url or ""
    hdrs = dict(srv.headers)
    if srv.bearer_token_env_var and "Authorization" not in hdrs:
        hdrs["Authorization"] = f"Bearer ${{{srv.bearer_token_env_var}}}"

    needs_url_bridge = bool(_ENV_EXPR_RE.search(url)) or any(_has_defaulted_env(hv) for hv in hdrs.values())
    if not needs_url_bridge:
        for hk, hv in hdrs.items():
            if hk.lower() == "authorization" and _BEARER_VAR_RE.match(hv.strip()):
                continue
            if _PURE_VAR_RE.match(hv.strip()):
                continue
            if _ENV_EXPR_RE.search(hv):
                needs_url_bridge = True
                break

    if needs_url_bridge:
        cmd_b, args_b, _ = _build_mcp_remote_bridge(url, hdrs)
        for s_piece in [url, *hdrs.values()]:
            for rv in _extract_env_vars(s_piece):
                if rv not in passthrough_vars:
                    passthrough_vars.append(rv)
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED",
                severity="warning",
                message=f"Wrapped parameterized HTTP MCP server '{srv.name}' in /bin/sh + mcp-remote.",
                item_ref=srv.name,
            )
        )
        w_codes.append("WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED")
        out_b: dict[str, Any] = {"command": cmd_b, "args": args_b}
        if passthrough_vars:
            out_b["env_vars"] = passthrough_vars
        return out_b

    cfg_http: dict[str, Any] = {"url": url}
    env_hdrs: dict[str, str] = {}
    lit_hdrs: dict[str, str] = {}
    bearer_var = srv.bearer_token_env_var
    for hk, hv in hdrs.items():
        m_b = _BEARER_VAR_RE.match(hv.strip())
        if hk.lower() == "authorization" and m_b:
            bearer_var = m_b.group(1)
            continue
        m_p = _PURE_VAR_RE.match(hv.strip())
        if m_p:
            env_hdrs[hk] = m_p.group(1)
        else:
            lit_hdrs[hk] = hv
    if bearer_var:
        cfg_http["bearer_token_env_var"] = bearer_var
    if env_hdrs:
        cfg_http["env_http_headers"] = env_hdrs
    if lit_hdrs:
        cfg_http["http_headers"] = lit_hdrs
    return cfg_http


def _compile_single_mcp_for_agy(
    srv: MCPServerItem,
    eff_scope: str,
    target_cwd_real: str,
    ids: PortIds,
    opts: PortOptions,
    res: EnvWriteResult,
    w_codes: list[str],
) -> tuple[str, dict[str, Any]]:
    """Return (plugin_id, agy_mcp_entry_dict) enforcing zero 'variables' in ps-<hex> & pu-<hex>."""
    agy_ignore = {"PLUGIN_ROOT", "PLUGIN_DATA"}
    resolved_cwd: str | None = None
    if srv.cwd:
        raw_c = srv.cwd.replace("${workspaceFolder}", target_cwd_real)
        if raw_c.startswith("~/"):
            resolved_cwd = canonical_path(os.path.expanduser(raw_c))
        elif os.path.isabs(raw_c):
            resolved_cwd = canonical_path(raw_c) if os.path.exists(raw_c) else raw_c
        else:
            resolved_cwd = canonical_path(os.path.join(target_cwd_real, raw_c))

    if srv.transport in ("stdio", "sse"):
        if srv.transport == "sse":
            cmd = "npx"
            args = ["-y", "mcp-remote", srv.url or ""]
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE",
                    severity="warning",
                    message=f"Bridged legacy SSE MCP server '{srv.name}' via npx mcp-remote.",
                    item_ref=srv.name,
                )
            )
            w_codes.append("WARN_MCP_SSE_BRIDGED_VIA_MCP_REMOTE")
        else:
            cmd = _rewrite_plugin_root(srv.command or "", "agy", srv.plugin_root_dir)
            args = [_rewrite_plugin_root(a, "agy", srv.plugin_root_dir) for a in srv.args]

        static_env: dict[str, str] = {}
        composite_env: dict[str, str] = {}
        for ek, ev in srv.env.items():
            # Omit pure passthrough FOO=${FOO} completely so stdio inherits host env with zero variables!
            if ev.strip() == f"${{{ek}}}":
                continue
            if _extract_env_vars(ev, agy_ignore):
                composite_env[ek] = ev
            else:
                static_env[ek] = ev

        needs_sh = (
            bool(composite_env)
            or bool(_extract_env_vars(cmd, agy_ignore))
            or any(bool(_extract_env_vars(a, agy_ignore)) for a in args)
        )
        if needs_sh:
            cmd, args = _build_sh_stdio_command(cmd, args, composite_env)
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED",
                    severity="warning",
                    message=f"Wrapped MCP server '{srv.name}' in /bin/sh -c for runtime env expansion on Antigravity.",
                    item_ref=srv.name,
                )
            )
            w_codes.append("WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED")

        entry: dict[str, Any] = {"command": cmd, "args": args}
        if static_env:
            entry["env"] = static_env
        if resolved_cwd:
            entry["cwd"] = resolved_cwd
        plugin_id = ids.agy_pu_id if eff_scope in ("local_project", "global_user") else ids.port_id
        return plugin_id, entry

    # HTTP transport on Antigravity
    url = srv.url or ""
    hdrs = dict(srv.headers)
    if srv.bearer_token_env_var and "Authorization" not in hdrs:
        hdrs["Authorization"] = f"Bearer ${{{srv.bearer_token_env_var}}}"

    url_vars = _extract_env_vars(url, agy_ignore)
    hdr_vars: list[str] = []
    has_hdr_defaults = False
    for hv in hdrs.values():
        if _has_defaulted_env(hv, agy_ignore):
            has_hdr_defaults = True
        for rv in _extract_env_vars(hv, agy_ignore):
            if rv not in hdr_vars:
                hdr_vars.append(rv)

    if eff_scope in ("local_project", "global_user"):
        if url_vars or hdr_vars:
            cmd_b, args_b, _ = _build_mcp_remote_bridge(url, hdrs)
            return ids.agy_pu_id, {"command": cmd_b, "args": args_b}
        out_pu: dict[str, Any] = {"url": url}
        if hdrs:
            out_pu["headers"] = hdrs
        return ids.agy_pu_id, out_pu

    # Workspace HTTP MCP server
    if url_vars or has_hdr_defaults or (hdr_vars and opts.mcp_http_bridge):
        cmd_b, args_b, _ = _build_mcp_remote_bridge(url, hdrs)
        if url_vars or has_hdr_defaults:
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED",
                    severity="warning",
                    message=f"Wrapped parameterized HTTP MCP server '{srv.name}' in /bin/sh + mcp-remote.",
                    item_ref=srv.name,
                )
            )
            w_codes.append("WARN_MCP_SHELL_ENV_EXPANSION_WRAPPED")
        return ids.port_id, {"command": cmd_b, "args": args_b}

    if hdr_vars:
        # Isolate into pv-<hex> so ps-<hex> (hooks + stdio MCPs) stays 100% enabled!
        variables = [{"name": vn, "title": vn, "description": f"Environment variable {vn}"} for vn in hdr_vars]
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_AGY_MCP_VAR_SETUP_REQUIRED",
                severity="action_required",
                message=f"Isolated HTTP MCP server '{srv.name}' into {ids.agy_pv_id} (configure customization://{ids.agy_pv_id}).",
                item_ref=srv.name,
            )
        )
        w_codes.append("WARN_AGY_MCP_VAR_SETUP_REQUIRED")
        return ids.agy_pv_id, {"url": url, "headers": hdrs, "variables": variables}

    out_ps: dict[str, Any] = {"url": url}
    if hdrs:
        out_ps["headers"] = hdrs
    return ids.port_id, out_ps


def translate_mcp_and_permissions(
    bundle: EnvironmentBundle,
    dst: VendorId,
    dst_roots: GitRoots,
    target_cwd: str,
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
) -> EnvWriteResult:
    """Sole owner of <=14c MCP shortening, ps/pv/pu partition, permissions, .rules, & model/effort (SPEC-02 §§6-7)."""
    res = EnvWriteResult()
    src = bundle.source_vendor
    dst_wt = Path(canonical_path(dst_roots.worktree_root))
    wt_real = str(dst_wt)
    target_cwd_real = canonical_path(target_cwd)
    exclude_rels: list[str] = []

    # 1. 5-Tier Security Lattice & Tier-4 Non-Escalation Clamp (runs even when opts.no_env is True!)
    src_tier: SecurityTier = bundle.permissions.tier
    if src_tier == 4 and not opts.allow_dangerous_permissions:
        eff_tier: SecurityTier = 3
        res.warnings.append(
            DiagnosticWarning(
                code="WARN_DANGEROUS_PERMISSIONS_CLAMPED",
                severity="security",
                message="Clamped source Tier-4 unrestricted mode down to Tier-3 OS-sandboxed autonomous mode.",
            )
        )
    else:
        eff_tier = src_tier

    agy_settings_obj: dict[str, Any] = {}
    claude_ephemeral_settings: dict[str, Any] = {}

    if dst == "claude":
        if eff_tier == 0:
            res.cli_flags.extend(["--permission-mode", "plan"])
        elif eff_tier == 1:
            res.cli_flags.extend(["--permission-mode", "default"])
        elif eff_tier == 2:
            res.cli_flags.extend(["--permission-mode", "acceptEdits"])
        elif eff_tier == 3:
            res.cli_flags.extend(["--permission-mode", "auto"])
            claude_ephemeral_settings["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": True}
        else:
            res.cli_flags.append("--dangerously-skip-permissions")
    elif dst == "codex":
        if eff_tier == 0:
            res.cli_flags.extend(["-s", "read-only", "-a", "on-request"])
        elif eff_tier == 1:
            res.cli_flags.extend(["-s", "workspace-write", "-a", "on-request"])
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_CODEX_WORKSPACE_WRITE_ALLOWS_EDITS",
                    severity="security",
                    message="Tier-1 mapped to Codex '-s workspace-write -a on-request' (workspace file edits do not prompt per edit).",
                )
            )
        elif eff_tier == 2:
            res.cli_flags.extend(["-s", "workspace-write", "-a", "on-request"])
        elif eff_tier == 3:
            res.cli_flags.extend(["-s", "workspace-write", "-a", "never"])
        else:
            res.cli_flags.append("--dangerously-bypass-approvals-and-sandbox")
    else:  # dst == "agy"
        if eff_tier == 0:
            res.cli_flags.extend(["--mode", "plan", "--sandbox"])
        elif eff_tier == 1:
            agy_settings_obj["agentMode"] = ""
            res.cli_flags.append("--sandbox")
        elif eff_tier == 2:
            res.cli_flags.extend(["--mode", "accept-edits", "--sandbox"])
        elif eff_tier == 3:
            res.cli_flags.extend(["--mode", "auto", "--sandbox"])
        else:
            res.cli_flags.append("--dangerously-skip-permissions")

    # Additional workspace directories (--add-dir)
    valid_add_dirs: list[str] = []
    for raw_d in bundle.permissions.additional_dirs:
        exp_d = os.path.expanduser(raw_d)
        if not os.path.isdir(exp_d):
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_ADD_DIR_MISSING",
                    severity="warning",
                    message=f"Additional directory '{raw_d}' does not exist and was skipped.",
                    item_ref=raw_d,
                )
            )
            continue
        rd = canonical_path(exp_d)
        if rd not in valid_add_dirs:
            valid_add_dirs.append(rd)
            res.cli_flags.extend(["--add-dir", rd])

    if opts.no_env:
        if dst == "claude" and claude_ephemeral_settings:
            cl_s_path = tx.archive_root / "claude-settings.json"
            if not opts.dry_run:
                tx.write_created_file(cl_s_path, json.dumps(claude_ephemeral_settings, indent=2) + "\n", mode=0o600)
            res.cli_flags.extend(["--settings", str(cl_s_path)])
            res.ephemeral_paths.append(str(cl_s_path))
        if dst == "agy" and agy_settings_obj:
            ag_s_path = tx.archive_root / "agy-settings.json"
            if not opts.dry_run:
                tx.write_created_file(ag_s_path, json.dumps(agy_settings_obj, indent=2) + "\n", mode=0o600)
            res.cli_flags.extend(["--settings", str(ag_s_path)])
            res.ephemeral_paths.append(str(ag_s_path))
        m_flags, m_warns = map_model_and_effort(src, dst, bundle.source_model, bundle.source_effort, opts)
        res.cli_flags.extend(m_flags)
        res.warnings.extend(m_warns)
        return res

    # 2. MCP Servers Compilation & Routing
    all_servers: list[MCPServerItem] = list(bundle.mcp_servers)
    seen_srv_keys = {(s.name, s.scope) for s in all_servers}
    for plug in bundle.plugins:
        if plug.scope == "global" and not opts.import_user_plugins:
            continue
        for psrv in plug.mcp_servers:
            if (psrv.name, psrv.scope) not in seen_srv_keys:
                all_servers.append(psrv.model_copy(update={"plugin_root_dir": psrv.plugin_root_dir or plug.source_dir}))
                seen_srv_keys.add((psrv.name, psrv.scope))

    claude_ws_mcps: dict[str, dict[str, Any]] = {}
    claude_eph_mcps: dict[str, dict[str, Any]] = {}
    claude_persist_user_mcps: dict[str, dict[str, Any]] = {}
    claude_persist_local_mcps: dict[str, dict[str, Any]] = {}

    codex_repo_mcps: dict[str, dict[str, Any]] = {}
    codex_priv_mcps: dict[str, dict[str, Any]] = {}
    codex_user_persist_mcps: dict[str, dict[str, Any]] = {}

    agy_buckets: dict[str, dict[str, dict[str, Any]]] = {ids.port_id: {}, ids.agy_pv_id: {}, ids.agy_pu_id: {}}

    for srv in all_servers:
        if srv.scope == "global_user" and not opts.include_user_mcp:
            continue

        w_codes: list[str] = []
        eff_scope = srv.scope
        demoted = False
        if srv.scope == "workspace" and _has_plaintext_mcp_secret(srv):
            eff_scope = "local_project"
            demoted = True
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE",
                    severity="security",
                    message=f"Demoted workspace MCP server '{srv.name}' with literal secret to outside-repo 0600 local scope.",
                    item_ref=srv.name,
                )
            )
            w_codes.append("WARN_MCP_SECRET_DEMOTED_TO_LOCAL_SCOPE")

        if dst in ("codex", "agy") and (srv.transport == "ws" or (srv.url or "").startswith(("ws://", "wss://"))):
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_MCP_WS_UNSUPPORTED",
                    severity="warning",
                    message=f"Skipped WebSocket MCP server '{srv.name}' (unsupported on {dst}).",
                    item_ref=srv.name,
                )
            )
            res.manifest_items.append(
                ManifestEnvItem(
                    category="mcp_server", logical_name=srv.name, source_scope=srv.scope, target_scope="none",
                    source_digest_sha256=srv.sha256, target_rel_path="", status="skipped",
                    warning_codes=[*w_codes, "WARN_MCP_WS_UNSUPPORTED"],
                )
            )
            continue

        if dst == "claude":
            cl_entry = _compile_single_mcp_for_claude(srv, dst)
            if eff_scope == "workspace":
                claude_ws_mcps[srv.name] = cl_entry
                t_rel = ".mcp.json"
            elif eff_scope == "global_user" and opts.persist_user_mcp:
                claude_persist_user_mcps[srv.name] = cl_entry
                t_rel = "~/.claude.json"
            elif eff_scope == "local_project" and opts.persist_user_mcp and not demoted:
                claude_persist_local_mcps[srv.name] = cl_entry
                t_rel = "~/.claude.json"
            else:
                claude_eph_mcps[srv.name] = cl_entry
                t_rel = "ephemeral-mcp.json"

            res.manifest_items.append(
                ManifestEnvItem(
                    category="mcp_server", logical_name=srv.name, source_scope=srv.scope, target_scope=eff_scope,
                    source_digest_sha256=srv.sha256, target_rel_path=t_rel,
                    status="demoted" if demoted else "ported", warning_codes=w_codes,
                )
            )

        elif dst == "codex":
            cx_entry = _compile_single_mcp_for_codex(srv, res, w_codes)
            if eff_scope == "workspace":
                codex_repo_mcps[srv.name] = cx_entry
                t_rel = ".codex/config.toml"
            elif eff_scope == "global_user" and opts.persist_user_mcp:
                codex_user_persist_mcps[srv.name] = cx_entry
                t_rel = "~/.codex/config.toml"
            else:
                codex_priv_mcps[srv.name] = cx_entry
                t_rel = f"{ids.port_id}.config.toml"

            res.manifest_items.append(
                ManifestEnvItem(
                    category="mcp_server", logical_name=srv.name, source_scope=srv.scope, target_scope=eff_scope,
                    source_digest_sha256=srv.sha256, target_rel_path=t_rel,
                    status="demoted" if demoted else ("shimmed" if w_codes else "ported"), warning_codes=w_codes,
                )
            )

        else:  # dst == "agy"
            short_srv, was_shortened = _shorten_mcp_name(srv.name)
            if was_shortened:
                res.warnings.append(
                    DiagnosticWarning(
                        code="WARN_AGY_MCP_SERVER_SHORTENED",
                        severity="warning",
                        message=f"Shortened MCP server '{srv.name}' to '{short_srv}' (<=14 chars) for Antigravity 64-char limit.",
                        item_ref=srv.name,
                    )
                )
                w_codes.append("WARN_AGY_MCP_SERVER_SHORTENED")

            plug_id, agy_entry = _compile_single_mcp_for_agy(srv, eff_scope, target_cwd_real, ids, opts, res, w_codes)
            agy_buckets[plug_id][short_srv] = agy_entry
            res.mcp_server_map[srv.name] = (plug_id, short_srv)
            t_rel = (
                f"~/.gemini/config/plugins/{plug_id}/mcp_config.json"
                if plug_id == ids.agy_pu_id
                else f".agents/plugins/{plug_id}/mcp_config.json"
            )
            res.manifest_items.append(
                ManifestEnvItem(
                    category="mcp_server", logical_name=srv.name, source_scope=srv.scope, target_scope=plug_id,
                    source_digest_sha256=srv.sha256, target_rel_path=t_rel,
                    status="demoted" if demoted else ("shimmed" if w_codes else "ported"), warning_codes=w_codes,
                )
            )

    # Flush MCP files per target
    if dst == "claude":
        if claude_ws_mcps and not opts.dry_run:
            tracked_ws = [["mcpServers", k] for k in claude_ws_mcps]
            tx.apply_json_merge(
                dst_wt / ".mcp.json",
                tracked_ws,
                lambda doc: {**doc, "mcpServers": {**(doc.get("mcpServers") or {}), **claude_ws_mcps}},
                mode=0o644,
            )
            exclude_rels.append("/.mcp.json")
        if claude_eph_mcps:
            eph_mcp_p = tx.archive_root / "ephemeral-mcp.json"
            if not opts.dry_run:
                tx.write_created_file(eph_mcp_p, json.dumps({"mcpServers": claude_eph_mcps}, indent=2) + "\n", mode=0o600)
            res.cli_flags.extend(["--mcp-config", str(eph_mcp_p)])
            res.ephemeral_paths.append(str(eph_mcp_p))
        if (claude_persist_user_mcps or claude_persist_local_mcps) and not opts.dry_run:
            cl_json = Path.home() / ".claude.json"
            t_paths: list[list[str]] = [["mcpServers", k] for k in claude_persist_user_mcps] + [
                ["projects", target_cwd_real, "mcpServers", k] for k in claude_persist_local_mcps
            ]

            def _mut_cl_json(doc: dict[str, Any]) -> dict[str, Any]:
                if claude_persist_user_mcps:
                    doc.setdefault("mcpServers", {}).update(claude_persist_user_mcps)
                if claude_persist_local_mcps:
                    proj_d = doc.setdefault("projects", {}).setdefault(target_cwd_real, {})
                    proj_d.setdefault("mcpServers", {}).update(claude_persist_local_mcps)
                return doc

            tx.apply_json_merge(cl_json, t_paths, _mut_cl_json, mode=0o600)

    elif dst == "agy":
        for plug_id in (ids.port_id, ids.agy_pv_id):
            servers_map = agy_buckets[plug_id]
            if not servers_map:
                continue
            p_dir = dst_wt / ".agents" / "plugins" / plug_id
            if not opts.dry_run:
                _ensure_agy_plugin_json(p_dir, plug_id, f"Ported MCP plugin ({plug_id})", tx, mode=0o644)
                tx.write_created_file(p_dir / "mcp_config.json", json.dumps({"mcpServers": servers_map}, indent=2) + "\n", mode=0o644)
            exclude_rels.append(f"/.agents/plugins/{plug_id}/")
            if plug_id not in res.agy_plugin_ids:
                res.agy_plugin_ids.append(plug_id)

        if agy_buckets[ids.agy_pu_id]:
            pu_dir = Path.home() / ".gemini" / "config" / "plugins" / ids.agy_pu_id
            if not opts.dry_run:
                tx.record_created_dir(pu_dir)
                ensure_dir_0700(pu_dir)
                _ensure_agy_plugin_json(pu_dir, ids.agy_pu_id, f"Local/user MCP plugin ({ids.agy_pu_id})", tx, mode=0o600)
                tx.write_created_file(
                    pu_dir / "mcp_config.json",
                    json.dumps({"mcpServers": agy_buckets[ids.agy_pu_id]}, indent=2) + "\n",
                    mode=0o600,
                )
            if ids.agy_pu_id not in res.agy_plugin_ids:
                res.agy_plugin_ids.append(ids.agy_pu_id)
            if not opts.persist_user_mcp and str(pu_dir) not in res.ephemeral_paths:
                res.ephemeral_paths.append(str(pu_dir))

    # 3. Granular allow / ask / deny rules (preserving deny > ask > allow)
    ordered_rules: list[PermissionRule] = [
        *[r for r in bundle.permissions.rules if r.decision == "deny"],
        *[r for r in bundle.permissions.rules if r.decision == "ask"],
        *[r for r in bundle.permissions.rules if r.decision == "allow"],
    ]

    if dst == "claude":
        cl_buckets: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
        for pr in ordered_rules:
            b_list = cl_buckets[pr.decision]
            if pr.kind == "command":
                expr = pr.target_expr.strip()
                cl_str = f"Bash({expr})"
                if cl_str not in b_list:
                    b_list.append(cl_str)
            elif pr.kind == "file_read":
                for anc in _anchor_claude_paths(pr.target_expr, src, wt_real):
                    s_r = f"Read({anc})"
                    if s_r not in b_list:
                        b_list.append(s_r)
            elif pr.kind == "file_write":
                for anc in _anchor_claude_paths(pr.target_expr, src, wt_real):
                    tools_w = ["Edit", "Write", "NotebookEdit"] if pr.decision == "deny" else ["Edit", "Write"]
                    for tw in tools_w:
                        s_w = f"{tw}({anc})"
                        if s_w not in b_list:
                            b_list.append(s_w)
            elif pr.kind == "web_domain":
                dom = pr.target_expr.strip().removeprefix("domain:")
                s_d = f"WebFetch(domain:{dom})"
                if s_d not in b_list:
                    b_list.append(s_d)
            elif pr.kind == "mcp_tool":
                srv_n, tool_n = _parse_mcp_perm_expr(pr.target_expr)
                s_m = f"mcp__{srv_n}" if tool_n == "*" else f"mcp__{srv_n}__{tool_n}"
                if s_m not in b_list:
                    b_list.append(s_m)

        has_local_perms = any(cl_buckets.values()) or bool(valid_add_dirs)
        if has_local_perms and not opts.dry_run:
            tracked_p: list[list[str]] = []
            for dk, dv in cl_buckets.items():
                if dv:
                    tracked_p.append(["permissions", dk])
            if valid_add_dirs:
                tracked_p.append(["permissions", "additionalDirectories"])

            def _mut_settings_local(doc: dict[str, Any]) -> dict[str, Any]:
                p_obj = doc.setdefault("permissions", {})
                for dk, dv in cl_buckets.items():
                    if dv:
                        cur_l = list(p_obj.get(dk) or [])
                        for item in dv:
                            if item not in cur_l:
                                cur_l.append(item)
                        p_obj[dk] = cur_l
                if valid_add_dirs:
                    cur_d = list(p_obj.get("additionalDirectories") or [])
                    for ad in valid_add_dirs:
                        if ad not in cur_d:
                            cur_d.append(ad)
                    p_obj["additionalDirectories"] = cur_d
                return doc

            tx.apply_json_merge(dst_wt / ".claude" / "settings.local.json", tracked_p, _mut_settings_local, mode=0o600)
            exclude_rels.append("/.claude/settings.local.json")

        if claude_ephemeral_settings:
            cl_s_path = tx.archive_root / "claude-settings.json"
            if not opts.dry_run:
                tx.write_created_file(cl_s_path, json.dumps(claude_ephemeral_settings, indent=2) + "\n", mode=0o600)
            res.cli_flags.extend(["--settings", str(cl_s_path)])
            res.ephemeral_paths.append(str(cl_s_path))

    elif dst == "agy":
        ag_buckets: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
        for pr in ordered_rules:
            b_list = ag_buckets[pr.decision]
            if pr.kind == "command":
                raw_c = pr.target_expr.strip()
                if pr.is_regex:
                    ag_s = f"command(regex:{raw_c})"
                elif raw_c.endswith(" *") and "*" not in raw_c[:-2]:
                    ag_s = f"command({raw_c[:-2].strip()})"
                elif "*" in raw_c:
                    rx = "^" + ".*".join(re.escape(seg) for seg in raw_c.split("*")) + "$"
                    ag_s = f"command(regex:{rx})"
                else:
                    ag_s = f"command({raw_c})"
                if ag_s not in b_list:
                    b_list.append(ag_s)
            elif pr.kind in ("file_read", "file_write"):
                rp = _resolve_agy_perm_path(pr.target_expr, src, wt_real)
                verb = "read_file" if pr.kind == "file_read" else "write_file"
                ag_s = f"{verb}({rp})"
                if ag_s not in b_list:
                    b_list.append(ag_s)
            elif pr.kind == "web_domain":
                dom = pr.target_expr.strip().removeprefix("domain:")
                ag_s = f"read_url({dom})"
                if ag_s not in b_list:
                    b_list.append(ag_s)
            elif pr.kind == "mcp_tool":
                orig_s, tool_n = _parse_mcp_perm_expr(pr.target_expr)
                plug_id, short_s = res.mcp_server_map.get(orig_s, ("", _shorten_mcp_name(orig_s)[0]))
                for cand_m in [f"mcp({short_s}/{tool_n})", *([f"mcp({plug_id}_{short_s}/{tool_n})"] if plug_id else [])]:
                    if cand_m not in b_list:
                        b_list.append(cand_m)

        non_empty_ag = {k: v for k, v in ag_buckets.items() if v}
        if non_empty_ag:
            agy_settings_obj["permissions"] = non_empty_ag

        if agy_settings_obj:
            ag_s_path = tx.archive_root / "agy-settings.json"
            if not opts.dry_run:
                tx.write_created_file(ag_s_path, json.dumps(agy_settings_obj, indent=2) + "\n", mode=0o600)
            res.cli_flags.extend(["--settings", str(ag_s_path)])
            res.ephemeral_paths.append(str(ag_s_path))

    else:  # dst == "codex"
        codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        trusted = _resolve_codex_trust(codex_home, dst_roots, tx, opts)

        if codex_user_persist_mcps and not opts.dry_run:
            u_cfg_p = codex_home / "config.toml"
            u_doc = tomlkit.parse(u_cfg_p.read_text(encoding="utf-8")) if u_cfg_p.is_file() else tomlkit.document()
            if "mcp_servers" not in u_doc:
                u_doc["mcp_servers"] = tomlkit.table(is_super_table=True)
            for sn, sc in codex_user_persist_mcps.items():
                u_doc["mcp_servers"][sn] = sc
            tx.apply_toml_merge(u_cfg_p, [["mcp_servers", k] for k in codex_user_persist_mcps], tomlkit.dumps(u_doc), mode=0o600)

        starlark_blocks: list[str] = []
        guard_idx = 0
        dec_map = {"deny": "forbidden", "ask": "prompt", "allow": "allow"}

        for pr in ordered_rules:
            if pr.kind == "command":
                if not trusted and pr.decision == "allow":
                    res.warnings.append(
                        DiagnosticWarning(
                            code="WARN_CODEX_UNTRUSTED_ALLOW_SKIPPED",
                            severity="security",
                            message=f"Skipped workspace allow rule '{pr.target_expr}' because target repo is untrusted.",
                            item_ref=pr.target_expr,
                        )
                    )
                    continue

                prefix_toks = _try_parse_prefix_tokens(pr.target_expr, pr.is_regex)
                if prefix_toks is not None and trusted:
                    pat_json = json.dumps(prefix_toks)
                    starlark_blocks.append(
                        f"prefix_rule(\n    pattern = {pat_json},\n    decision = \"{dec_map[pr.decision]}\",\n)"
                    )
                elif pr.decision == "deny":
                    rx_pat = pr.target_expr if pr.is_regex else ("^" + ".*".join(re.escape(s) for s in pr.target_expr.split("*")) + "$")
                    script = (
                        "#!/usr/bin/env python3\n"
                        "import json, re, sys\n"
                        f"PAT = re.compile({rx_pat!r})\n"
                        "d = json.loads(sys.stdin.read() or '{}')\n"
                        "ti = d.get('tool_input') or d.get('toolInput') or d.get('arguments') or d\n"
                        "cmd = (ti.get('command') or ti.get('cmd') or '') if isinstance(ti, dict) else ''\n"
                        "if isinstance(cmd, list): cmd = ' '.join(str(x) for x in cmd)\n"
                        "if PAT.search(str(cmd)):\n"
                        "    sys.stderr.write('Blocked by ported command deny rule\\n')\n"
                        "    sys.exit(2)\n"
                    )
                    res.generated_hooks.append(_build_codex_guard_hook(dst_wt, ids, guard_idx, script, tx, opts.dry_run))
                    guard_idx += 1
                    res.warnings.append(
                        DiagnosticWarning(
                            code="WARN_CODEX_DENY_ENFORCED_VIA_HOOK",
                            severity="warning",
                            message=f"Enforced complex command deny '{pr.target_expr}' via fail-closed PreToolUse hook.",
                            item_ref=pr.target_expr,
                        )
                    )
            elif pr.kind == "file_read" and pr.decision == "deny":
                clean_expr = pr.target_expr.strip().removeprefix("./").rstrip("/")
                base_leaf = Path(clean_expr).name or clean_expr

                def _glob_to_rx(pat: str) -> str:
                    out_p: list[str] = []
                    for ch in pat:
                        if ch == "*":
                            out_p.append(r"[^\s'\"]*")
                        elif ch == "?":
                            out_p.append(r"[^\s'\"]")
                        else:
                            out_p.append(re.escape(ch))
                    return "".join(out_p)

                rx_alts = [_glob_to_rx(clean_expr)]
                if base_leaf and base_leaf != clean_expr and base_leaf not in ("*", "**"):
                    rx_alts.append(_glob_to_rx(base_leaf))
                read_rx = "|".join(rx_alts)
                script = (
                    "#!/usr/bin/env python3\n"
                    "import json, re, sys\n"
                    f"READ_PAT = re.compile({read_rx!r})\n"
                    "d = json.loads(sys.stdin.read() or '{}')\n"
                    "ti = d.get('tool_input') or d.get('toolInput') or d.get('arguments') or d\n"
                    "cmd = (ti.get('command') or ti.get('cmd') or '') if isinstance(ti, dict) else ''\n"
                    "if isinstance(cmd, list): cmd = ' '.join(str(x) for x in cmd)\n"
                    "if READ_PAT.search(str(cmd)):\n"
                    f"    sys.stderr.write('Blocked shell read of denied path {clean_expr}\\n')\n"
                    "    sys.exit(2)\n"
                )
                res.generated_hooks.append(_build_codex_guard_hook(dst_wt, ids, guard_idx, script, tx, opts.dry_run))
                guard_idx += 1
                res.warnings.append(
                    DiagnosticWarning(
                        code="WARN_CODEX_FILE_READ_DENY_GAP",
                        severity="security",
                        message=f"Codex OS sandbox permits reading in-workspace '{pr.target_expr}'; attached PreToolUse shell guard.",
                        item_ref=pr.target_expr,
                    )
                )

        if starlark_blocks and trusted:
            rel_rules = f".codex/rules/{ids.port_id}.rules"
            starlark_txt = f"# Auto-generated by port-session ({ids.port_id}) — Codex Starlark execpolicy\n" + "\n".join(starlark_blocks) + "\n"
            if not opts.dry_run:
                tx.write_created_file(dst_wt / rel_rules, starlark_txt, mode=0o644)
            exclude_rels.append(f"/{rel_rules}")

        repo_patch: dict[str, Any] = {}
        priv_patch: dict[str, Any] = {}
        l2_keys: list[list[str]] = []
        if codex_repo_mcps:
            repo_patch["mcp_servers"] = codex_repo_mcps
            l2_keys.extend([["mcp_servers", k] for k in codex_repo_mcps])
        if codex_priv_mcps:
            priv_patch["mcp_servers"] = codex_priv_mcps

        sww_repo: dict[str, Any] = {}
        if valid_add_dirs:
            sww_repo["writable_roots"] = valid_add_dirs
            l2_keys.append(["sandbox_workspace_write", "writable_roots"])
        if bundle.permissions.network_restricted:
            sww_repo["network_access"] = False
            l2_keys.append(["sandbox_workspace_write", "network_access"])
        if sww_repo:
            repo_patch["sandbox_workspace_write"] = sww_repo

        if repo_patch or priv_patch:
            c_flags = _apply_codex_4layer_patch(
                codex_home, dst_wt, repo_patch, priv_patch, l2_keys, ids, tx, trusted, opts.dry_run
            )
            for idx_f, fl in enumerate(c_flags):
                if fl == "-p" and "-p" in res.cli_flags:
                    continue
                if idx_f > 0 and c_flags[idx_f - 1] == "-p" and ids.port_id in res.cli_flags:
                    continue
                res.cli_flags.append(fl)
            if trusted and repo_patch:
                exclude_rels.append("/.codex/config.toml")

    # 4. Model & Reasoning Effort CLI Flags
    m_flags, m_warns = map_model_and_effort(src, dst, bundle.source_model, bundle.source_effort, opts)
    res.cli_flags.extend(m_flags)
    res.warnings.extend(m_warns)

    if exclude_rels:
        _register_exclude_paths(str(dst_wt), target_cwd, ids.port_id, exclude_rels, opts.commit_env, tx, opts.dry_run)

    return res
