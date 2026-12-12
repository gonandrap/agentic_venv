"""15-event lifecycle hook compiler, shortened-MCP matcher rewriter, Shim A, Reverse Shim B,
HTTP-to-command shim, and Codex linked-worktree gate (SPEC-02 §5, ARCH-01 §6).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

from agentic_venv.models import (
    DiagnosticWarning,
    EnvWriteResult,
    ExitCode,
    GitRoots,
    HookItem,
    ManifestEnvItem,
    PortIds,
    PortOptions,
    PortSessionError,
    VendorId,
)
from agentic_venv.transactions import TransactionManager
from agentic_venv.translators.mcp_permissions import _shorten_mcp_name
from agentic_venv.translators.rules_memory import (
    _ensure_agy_plugin_json,
    _register_exclude_paths,
    _resolve_codex_trust,
)
from agentic_venv.utils.paths import canonical_path

_CLAUDE_TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PermissionRequest", "PostToolUseFailure"}
_CODEX_TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PermissionRequest"}
_AGY_TOOL_EVENTS = {"PreToolUse", "PostToolUse"}
_SENSITIVE_GUARD_RE = re.compile(r"(?i)(?:bash|write|edit|shell_command|exec_command|apply_patch|run_command|\*)")


def _split_top_level_alternation(expr: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_char_class = False
    cur: list[str] = []
    escaped = False
    for ch in expr:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\":
            cur.append(ch)
            escaped = True
            continue
        if ch == "[" and not in_char_class:
            in_char_class = True
            cur.append(ch)
        elif ch == "]" and in_char_class:
            in_char_class = False
            cur.append(ch)
        elif not in_char_class and ch == "(":
            depth += 1
            cur.append(ch)
        elif not in_char_class and ch == ")" and depth > 0:
            depth -= 1
            cur.append(ch)
        elif not in_char_class and depth == 0 and ch == "|":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _map_matcher_token(
    tok: str,
    src: VendorId,
    dst: VendorId,
    mcp_server_map: dict[str, tuple[str, str]],
) -> list[str]:
    if src == dst:
        return [tok]

    # Catch-all tokens
    if tok in ("*", ".*"):
        return ["*"] if dst == "agy" else [".*"]

    # MCP wildcard & concrete MCP tool matchers
    if tok in ("mcp__.*", "mcp__", "mcp_.*", "mcp_"):
        return ["mcp_.*"] if dst == "agy" else ["mcp__.*"]

    if tok.startswith("mcp__"):
        rest = tok[len("mcp__") :]
        orig_srv, tool_pat = rest.split("__", 1) if "__" in rest else (rest, ".*")
        if dst == "agy":
            short_srv = mcp_server_map[orig_srv][1] if orig_srv in mcp_server_map else _shorten_mcp_name(orig_srv)[0]
            safe_srv = re.escape(short_srv).replace(r"\-", "-")
            return [f"mcp_(?:(?:ps|pv|pu)-[0-9a-f]+_)?{safe_srv}_{tool_pat}"]
        return [f"mcp__{orig_srv}__{tool_pat}"]

    if tok.startswith("mcp_"):
        if dst == "agy":
            return [tok]
        rev_map = {short_s: orig_s for orig_s, (_, short_s) in mcp_server_map.items()}
        rest = re.sub(r"^mcp_(?:\(\?:\(\?:ps\|pv\|pu\)-\[0-9a-f\]\+_\)?|(?:ps|pv|pu)-[0-9a-f]+_)?", "", tok)
        for short_s in sorted(rev_map, key=len, reverse=True):
            pref = short_s + "_"
            if rest.startswith(pref) and len(rest) > len(pref):
                return [f"mcp__{rev_map[short_s]}__{rest[len(pref):]}"]
        if "_" in rest:
            s_part, t_part = rest.split("_", 1)
            return [f"mcp__{rev_map.get(s_part, s_part)}__{t_part}"]
        return ["mcp__.*"]

    # Canonical capability classification
    to_sem: dict[str, str] = {
        "Bash": "shell",
        "shell_command": "shell",
        "exec_command": "shell",
        "local_shell": "shell",
        "run_command": "shell",
        "Edit": "edit",
        "MultiEdit": "edit",
        "NotebookEdit": "edit",
        "edit_file": "edit",
        "Write": "write",
        "write_file": "write",
        "apply_patch": "edit_or_write",
        "Read": "read",
        "Glob": "read",
        "Grep": "read",
        "read_file": "read",
        "view_file": "read",
        "grep_search": "read",
        "find_by_name": "read",
        "WebFetch": "web",
        "WebSearch": "web",
        "web_search": "web",
        "search_web": "web",
    }
    sem = to_sem.get(tok)
    if sem is None:
        return [tok]

    if dst == "claude":
        sem_map = {
            "shell": ["Bash"],
            "edit": ["Edit", "MultiEdit", "NotebookEdit"],
            "write": ["Write"],
            "edit_or_write": ["Edit", "MultiEdit", "NotebookEdit", "Write"],
            "read": ["Read", "Glob", "Grep"],
            "web": ["WebFetch", "WebSearch"],
        }
    elif dst == "codex":
        sem_map = {
            "shell": ["shell_command", "exec_command", "local_shell"],
            "edit": ["apply_patch"],
            "write": ["apply_patch"],
            "edit_or_write": ["apply_patch"],
            "read": ["shell_command", "exec_command"],
            "web": ["web_search"],
        }
    else:  # dst == "agy"
        sem_map = {
            "shell": ["run_command"],
            "edit": ["edit_file"],
            "write": ["write_file"],
            "edit_or_write": ["edit_file", "write_file"],
            "read": ["read_file", "view_file", "grep_search", "find_by_name"],
            "web": ["search_web"],
        }
    return sem_map[sem]


def _compile_matcher(
    raw_matcher: str,
    src: VendorId,
    dst: VendorId,
    mcp_server_map: dict[str, tuple[str, str]],
) -> str:
    s = raw_matcher.strip()
    if not s or s in ("*", ".*"):
        if dst == "agy":
            return "*"
        if dst == "codex":
            return ".*"
        return ""

    anchored = False
    inner = s
    if inner.startswith("^(") and inner.endswith(")$"):
        anchored = True
        inner = inner[2:-2]
    elif inner.startswith("^") and inner.endswith("$") and len(inner) > 2:
        anchored = True
        inner = inner[1:-1]

    branches = _split_top_level_alternation(inner)
    mapped_branches: list[str] = []
    for br in branches:
        for mb in _map_matcher_token(br, src, dst, mcp_server_map):
            if mb not in mapped_branches:
                mapped_branches.append(mb)

    if "*" in mapped_branches and dst == "agy":
        return "*"
    joined = "|".join(mapped_branches)
    if anchored and dst in ("claude", "codex") and len(mapped_branches) > 1:
        return f"^({joined})$"
    if anchored and dst in ("claude", "codex"):
        return f"^{joined}$"
    return joined


def _render_http_hook_shim(hook: HookItem, port_id: str) -> str:
    return (
        "#!/usr/bin/env python3\n"
        f"# Auto-generated by port-session ({port_id}): HTTP-to-command hook shim\n"
        "import json, os, re, sys, urllib.error, urllib.request\n\n"
        f"URL = {hook.url!r}\n"
        f"RAW_HEADERS = {dict(hook.headers)!r}\n"
        f"ALLOWED_ENV = {set(hook.allowed_env_vars)!r}\n"
        f"TIMEOUT_SEC = {max(1, hook.timeout_sec)!r}\n\n"
        "def _expand_hdr(v: str) -> str:\n"
        "    return re.sub(r'\\$\\{([A-Za-z_][A-Za-z0-9_]*)\\}', lambda m: os.environ.get(m.group(1), '') if m.group(1) in ALLOWED_ENV else '', v)\n\n"
        "raw_in = sys.stdin.read()\n"
        "hdrs = {'Content-Type': 'application/json'}\n"
        "for hk, hv in RAW_HEADERS.items():\n"
        "    hdrs[hk] = _expand_hdr(str(hv))\n"
        "req = urllib.request.Request(URL, data=raw_in.encode('utf-8'), headers=hdrs, method='POST')\n"
        "try:\n"
        "    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:\n"
        "        body = resp.read().decode('utf-8', errors='replace').strip()\n"
        "        if body:\n"
        "            sys.stdout.write(body + '\\n')\n"
        "        sys.exit(0)\n"
        "except urllib.error.HTTPError as e:\n"
        "    err_b = e.read().decode('utf-8', errors='replace').strip()\n"
        "    sys.stderr.write((err_b or str(e)) + '\\n')\n"
        "    sys.exit(2 if e.code in (400, 401, 403, 422) else 1)\n"
        "except Exception as e:\n"
        "    sys.stderr.write(str(e) + '\\n')\n"
        "    sys.exit(1)\n"
    )


def _render_shim_a(
    target_event: str,
    orig_event: str,
    raw_cmd: str,
    timeout_sec: int,
    on_failure: str,
    mcp_rev: dict[str, str],
    plugin_root_dir: str | None,
    port_id: str,
) -> str:
    """Render SPEC-02 §5.3 Shim A with M-R2-1 longest-first MCP_SERVER_REV un-prefixing."""
    return f"""#!/usr/bin/env python3
# Auto-generated by port-session ({port_id}): deterministic claude/codex -> agy hook shim
import json, os, re, subprocess, sys

EVENT = {target_event!r}
ORIG_EVENT = {orig_event!r}
TARGET_CMD = {raw_cmd!r}
TIMEOUT_SEC = {max(1, timeout_sec)!r}
ON_FAILURE = {on_failure!r}
MCP_SERVER_REV = {mcp_rev!r}
PLUGIN_ROOT_DIR = {plugin_root_dir!r}

raw_in = sys.stdin.read()
try:
    payload = json.loads(raw_in) if raw_in.strip() else {{}}
except Exception:
    payload = {{}}

# 1. Event-specific firing guards (debounce & conditional sub-events)
if EVENT == "PreInvocation" and ORIG_EVENT == "UserPromptSubmit":
    if payload.get("invocationNum", 0) != 0:
        sys.stdout.write("{{}}\\n")
        sys.exit(0)

if EVENT == "PostToolUse" and ORIG_EVENT == "PostToolUseFailure":
    if not payload.get("error"):
        sys.stdout.write("{{}}\\n")
        sys.exit(0)

if EVENT == "Stop":
    if ORIG_EVENT == "Interrupt" and payload.get("terminationReason") != "USER_CANCELED":
        sys.stdout.write(json.dumps({{"decision": "allow"}}) + "\\n")
        sys.exit(0)
    if ORIG_EVENT != "Interrupt" and payload.get("continuationActive") is True:
        sys.stdout.write(json.dumps({{"decision": "allow"}}) + "\\n")
        sys.exit(0)

# 2. Synthesize dual-compatible stdin (complete tool names, longest-first MCP un-shortening, & Write/Edit/Bash args)
tc = payload.get("toolCall") or {{}}
agy_tool = tc.get("name") or ""
agy_args = tc.get("args") if isinstance(tc.get("args"), dict) else {{}}

TOOL_REV = {{
    "run_command": "Bash",
    "edit_file": "Edit",
    "write_file": "Write",
    "read_file": "Read",
    "view_file": "Read",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "search_web": "WebSearch",
}}
mapped_tool = TOOL_REV.get(agy_tool)
if not mapped_tool and agy_tool.startswith("mcp_"):
    rest = re.sub(r"^mcp_(?:(?:ps|pv|pu)-[0-9a-f]+_)?", "", agy_tool)
    for short_srv in sorted(MCP_SERVER_REV, key=len, reverse=True):
        pref = short_srv + "_"
        if rest.startswith(pref) and len(rest) > len(pref):
            orig_srv = MCP_SERVER_REV[short_srv]
            t_name = rest[len(pref):]
            mapped_tool = f"mcp__{{orig_srv}}__{{t_name}}"
            break
    if not mapped_tool and "_" in rest:
        short_srv, t_name = rest.split("_", 1)
        orig_srv = MCP_SERVER_REV.get(short_srv, short_srv)
        mapped_tool = f"mcp__{{orig_srv}}__{{t_name}}"
mapped_tool = mapped_tool or agy_tool

claude_input = dict(agy_args)
if "CommandLine" in agy_args:
    claude_input.setdefault("command", agy_args["CommandLine"])
if "Path" in agy_args:
    claude_input.setdefault("file_path", agy_args["Path"])
if "Content" in agy_args:
    claude_input.setdefault("content", agy_args["Content"])
if "Target" in agy_args:
    claude_input.setdefault("old_string", agy_args["Target"])
if "Replacement" in agy_args:
    claude_input.setdefault("new_string", agy_args["Replacement"])
if isinstance(agy_args.get("Edits"), list):
    edits_list = [
        {{"old_string": e.get("Target", ""), "new_string": e.get("Replacement", "")}}
        for e in agy_args["Edits"] if isinstance(e, dict)
    ]
    claude_input.setdefault("edits", edits_list)
    claude_input.setdefault("old_string", "\\n".join(e["old_string"] for e in edits_list))
    claude_input.setdefault("new_string", "\\n".join(e["new_string"] for e in edits_list))

compat_stdin = {{
    **payload,
    "session_id": payload.get("conversationId", ""),
    "transcript_path": payload.get("transcriptPath", ""),
    "hook_event_name": ORIG_EVENT,
    "tool_name": mapped_tool,
    "tool_input": claude_input,
    "tool_use_id": tc.get("id", ""),
    "prompt": payload.get("lastUserInput", ""),
}}

ws_cwd = payload.get("cwd") or os.getcwd()
run_cwd = ws_cwd if os.path.isdir(ws_cwd) else os.getcwd()
env = {{**os.environ, "CLAUDE_PROJECT_DIR": run_cwd}}
if PLUGIN_ROOT_DIR:
    env.setdefault("CLAUDE_PLUGIN_ROOT", PLUGIN_ROOT_DIR)
    env.setdefault("PLUGIN_ROOT", PLUGIN_ROOT_DIR)

try:
    proc = subprocess.run(
        ["/bin/sh", "-c", TARGET_CMD],
        input=json.dumps(compat_stdin),
        capture_output=True, text=True, cwd=run_cwd, env=env, timeout=TIMEOUT_SEC
    )
    rc, out, err = proc.returncode, proc.stdout.strip(), proc.stderr.strip()
except subprocess.TimeoutExpired:
    rc, out, err = 124, "", f"Hook timed out after {{TIMEOUT_SEC}}s"

# 3. Null-safe stdout parsing & strict protojson emission (ALWAYS exit 0!)
parsed = None
if out.startswith("{{"):
    try:
        obj = json.loads(out)
        if isinstance(obj, dict):
            parsed = obj
    except Exception:
        parsed = None

hso = (parsed.get("hookSpecificOutput") or {{}}) if isinstance(parsed, dict) else {{}}
if not isinstance(hso, dict):
    hso = {{}}

if EVENT == "PreToolUse":
    if rc == 2 or (rc != 0 and ON_FAILURE == "block"):
        sys.stdout.write(json.dumps({{"decision": "deny", "reason": err or out or f"Blocked by ported hook (exit {{rc}})"}}) + "\\n")
    elif rc == 0 and parsed is not None:
        dec = hso.get("permissionDecision") or parsed.get("decision") or "allow"
        if dec == "block":
            dec = "deny"
        if dec not in ("allow", "deny", "ask", "force_ask"):
            dec = "allow"
        res = {{"decision": dec}}
        reason = hso.get("permissionDecisionReason") or parsed.get("reason")
        if reason:
            res["reason"] = str(reason)
        upd = hso.get("updatedInput")
        if isinstance(upd, dict):
            ov = {{}}
            if "command" in upd and "CommandLine" in agy_args: ov["CommandLine"] = upd["command"]
            if "file_path" in upd and "Path" in agy_args: ov["Path"] = upd["file_path"]
            if "content" in upd and "Content" in agy_args: ov["Content"] = upd["content"]
            if "old_string" in upd and "Target" in agy_args: ov["Target"] = upd["old_string"]
            if "new_string" in upd and "Replacement" in agy_args: ov["Replacement"] = upd["new_string"]
            if ov:
                res["overwrite"] = ov
        sys.stdout.write(json.dumps(res) + "\\n")
    else:
        sys.stdout.write("{{}}\\n")
elif EVENT == "PostToolUse":
    if rc == 0 and parsed is not None and isinstance(parsed.get("overwriteResult"), str):
        sys.stdout.write(json.dumps({{"overwriteResult": parsed["overwriteResult"]}}) + "\\n")
    else:
        sys.stdout.write("{{}}\\n")
elif EVENT == "PreInvocation":
    if rc == 2 or (parsed is not None and parsed.get("decision") == "block") or (rc != 0 and ON_FAILURE == "block"):
        msg = (parsed.get("reason") if parsed else None) or err or out or "Prompt blocked by ported hook"
        sys.stdout.write(json.dumps({{"injectSteps": [{{"errorMessage": {{"userMessage": str(msg)}}}}], "terminationBehavior": "terminate"}}) + "\\n")
    elif rc == 0:
        if parsed is not None and isinstance(parsed.get("injectSteps"), list):
            tb = parsed.get("terminationBehavior", "")
            sys.stdout.write(json.dumps({{"injectSteps": parsed["injectSteps"], "terminationBehavior": tb if tb in ("", "terminate") else ""}}) + "\\n")
        else:
            ctx = hso.get("additionalContext") or (parsed.get("systemMessage") if parsed else None) or (out if (out and not out.startswith("{{")) else "")
            if ctx:
                sys.stdout.write(json.dumps({{"injectSteps": [{{"systemMessage": {{"systemMessage": str(ctx)}}}}], "terminationBehavior": ""}}) + "\\n")
            else:
                sys.stdout.write("{{}}\\n")
    else:
        sys.stdout.write("{{}}\\n")
elif EVENT == "PostInvocation":
    if rc == 0 and parsed is not None:
        steps = parsed.get("injectSteps") if isinstance(parsed.get("injectSteps"), list) else []
        tb = parsed.get("terminationBehavior", "")
        sys.stdout.write(json.dumps({{"injectSteps": steps, "terminationBehavior": tb if tb in ("", "force_continue", "terminate") else ""}}) + "\\n")
    else:
        sys.stdout.write("{{}}\\n")
elif EVENT == "SessionStart":
    if rc == 0:
        if parsed is not None and isinstance(parsed.get("injectSteps"), list):
            sys.stdout.write(json.dumps({{"injectSteps": parsed["injectSteps"]}}) + "\\n")
        else:
            ctx = hso.get("additionalContext") or (parsed.get("systemMessage") if parsed else None) or (out if (out and not out.startswith("{{")) else "")
            sys.stdout.write(json.dumps({{"injectSteps": [{{"systemMessage": {{"systemMessage": str(ctx)}}}}]}} if ctx else {{}}) + "\\n")
    else:
        sys.stdout.write("{{}}\\n")
elif EVENT == "Stop":
    if ORIG_EVENT == "Interrupt":
        sys.stdout.write(json.dumps({{"decision": "allow"}}) + "\\n")
    elif rc == 2 or (parsed is not None and parsed.get("decision") in ("block", "continue")):
        reason = (parsed.get("reason") if parsed else None) or err or out or "Continuing per ported Stop hook"
        sys.stdout.write(json.dumps({{"decision": "continue", "reason": str(reason)}}) + "\\n")
    else:
        sys.stdout.write(json.dumps({{"decision": "allow"}}) + "\\n")
else:
    sys.stdout.write("{{}}\\n")
sys.exit(0)
"""


def _render_reverse_shim_b(
    target_event: str,
    orig_agy_event: str,
    orig_hook_dir_rel: str,
    raw_cmd: str,
    timeout_sec: int,
    port_id: str,
) -> str:
    """Render SPEC-02 §5.3 Reverse Shim B (agy -> claude/codex) with safe ORIG_HOOK_DIR_REL fallback."""
    return f"""#!/usr/bin/env python3
# Auto-generated by port-session ({port_id}): deterministic agy -> claude/codex reverse hook shim
import json, os, subprocess, sys

TARGET_EVENT = {target_event!r}
ORIG_AGY_EVENT = {orig_agy_event!r}
ORIG_HOOK_DIR_REL = {orig_hook_dir_rel!r}
TARGET_CMD = {raw_cmd!r}
TIMEOUT_SEC = {max(1, timeout_sec)!r}

raw_in = sys.stdin.read()
try:
    payload = json.loads(raw_in) if raw_in.strip() else {{}}
except Exception:
    payload = {{}}

ws_cwd = payload.get("cwd") or os.getcwd()
cand_cwd = os.path.normpath(os.path.join(ws_cwd, ORIG_HOOK_DIR_REL)) if ORIG_HOOK_DIR_REL else ws_cwd
run_cwd = cand_cwd if os.path.isdir(cand_cwd) else (ws_cwd if os.path.isdir(ws_cwd) else os.getcwd())

t_name = payload.get("tool_name") or ""
t_in = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {{}}
TOOL_FWD = {{
    "Bash": "run_command", "shell_command": "run_command", "exec_command": "run_command", "local_shell": "run_command",
    "Edit": "edit_file", "MultiEdit": "edit_file", "apply_patch": "edit_file",
    "Write": "write_file", "Read": "read_file", "Grep": "grep_search", "Glob": "find_by_name",
    "WebSearch": "search_web", "WebFetch": "search_web",
}}
agy_tool = TOOL_FWD.get(t_name, t_name.replace("mcp__", "mcp_").replace("__", "_") if t_name.startswith("mcp__") else t_name)
agy_args = dict(t_in)
if "command" in t_in: agy_args.setdefault("CommandLine", t_in["command"])
if "file_path" in t_in: agy_args.setdefault("Path", t_in["file_path"])
if "content" in t_in: agy_args.setdefault("Content", t_in["content"])
if "old_string" in t_in: agy_args.setdefault("Target", t_in["old_string"])
if "new_string" in t_in: agy_args.setdefault("Replacement", t_in["new_string"])

agy_stdin = {{
    **payload,
    "conversationId": payload.get("session_id", ""),
    "workspacePaths": [ws_cwd],
    "transcriptPath": payload.get("transcript_path", ""),
    "hookEventName": ORIG_AGY_EVENT,
    "cwd": ws_cwd,
    "lastUserInput": payload.get("prompt", ""),
    "invocationNum": 0,
    "toolCall": {{"id": payload.get("tool_use_id", ""), "name": agy_tool, "args": agy_args}},
}}

try:
    proc = subprocess.run(
        ["/bin/sh", "-c", TARGET_CMD],
        input=json.dumps(agy_stdin),
        capture_output=True, text=True, cwd=run_cwd, timeout=TIMEOUT_SEC
    )
    rc, out = proc.returncode, proc.stdout.strip()
except subprocess.TimeoutExpired:
    sys.exit(0)

if rc != 0 or not out.startswith("{{"):
    sys.exit(0)
try:
    res = json.loads(out)
except Exception:
    sys.exit(0)
if not isinstance(res, dict):
    sys.exit(0)

if TARGET_EVENT == "PreToolUse":
    dec = res.get("decision", "allow")
    reason = str(res.get("reason") or "Blocked by ported Antigravity hook")
    if dec == "deny":
        sys.stderr.write(reason + "\\n")
        sys.exit(2)
    hso = {{"hookEventName": "PreToolUse", "permissionDecision": "ask" if dec in ("ask", "force_ask") else "allow"}}
    if res.get("reason"):
        hso["permissionDecisionReason"] = reason
    ov = res.get("overwrite")
    if isinstance(ov, dict):
        upd = dict(t_in)
        if "CommandLine" in ov: upd["command"] = ov["CommandLine"]
        if "Path" in ov: upd["file_path"] = ov["Path"]
        if "Content" in ov: upd["content"] = ov["Content"]
        if "Target" in ov: upd["old_string"] = ov["Target"]
        if "Replacement" in ov: upd["new_string"] = ov["Replacement"]
        hso["updatedInput"] = upd
    sys.stdout.write(json.dumps({{"hookSpecificOutput": hso}}) + "\\n")
elif TARGET_EVENT in ("UserPromptSubmit", "SessionStart", "PreModelRequest"):
    steps = res.get("injectSteps") if isinstance(res.get("injectSteps"), list) else []
    errs = [s["errorMessage"]["userMessage"] for s in steps if isinstance(s, dict) and isinstance(s.get("errorMessage"), dict) and s["errorMessage"].get("userMessage")]
    if res.get("terminationBehavior") == "terminate":
        sys.stderr.write(("\\n".join(errs) or "Terminated by ported Antigravity hook") + "\\n")
        sys.exit(2)
    msgs = [s["systemMessage"]["systemMessage"] for s in steps if isinstance(s, dict) and isinstance(s.get("systemMessage"), dict) and s["systemMessage"].get("systemMessage")]
    if msgs:
        sys.stdout.write(json.dumps({{"hookSpecificOutput": {{"hookEventName": TARGET_EVENT, "additionalContext": "\\n".join(msgs)}}}}) + "\\n")
elif TARGET_EVENT == "Stop":
    if res.get("decision") == "continue":
        sys.stderr.write(str(res.get("reason") or "Continue working per ported Stop hook") + "\\n")
        sys.exit(2)
sys.exit(0)
"""


def _render_codex_wt_gate(wt_real: str, inner_cmd: str, timeout_sec: int, port_id: str) -> str:
    """Render SPEC-02 §5.4 <2ms CWD-gated linked-worktree wrapper for $CODEX_HOME/hooks.json."""
    return (
        "#!/usr/bin/env python3\n"
        f"# Auto-generated by port-session ({port_id}): Codex linked-worktree CWD gate\n"
        "import json, os, subprocess, sys\n\n"
        f"WT_REAL = {wt_real!r}\n"
        f"INNER_CMD = {inner_cmd!r}\n"
        f"TIMEOUT_SEC = {max(1, timeout_sec)!r}\n\n"
        "raw_stdin = sys.stdin.read()\n"
        "try:\n"
        "    raw_cwd = json.loads(raw_stdin).get('cwd', '') if raw_stdin.strip() else ''\n"
        "except Exception:\n"
        "    raw_cwd = ''\n"
        "cwd = os.path.realpath(raw_cwd) if raw_cwd else os.path.realpath(os.getcwd())\n"
        "if cwd != WT_REAL and not cwd.startswith(WT_REAL + os.sep):\n"
        "    sys.exit(0)\n"
        "proc = subprocess.run(['/bin/sh', '-c', INNER_CMD], input=raw_stdin, capture_output=True, text=True, cwd=cwd, timeout=TIMEOUT_SEC)\n"
        "if proc.stdout:\n"
        "    sys.stdout.write(proc.stdout)\n"
        "if proc.stderr:\n"
        "    sys.stderr.write(proc.stderr)\n"
        "sys.exit(proc.returncode)\n"
    )


def _render_claude_codex_passthrough(
    src: VendorId,
    dst: VendorId,
    raw_cmd: str,
    timeout_sec: int,
    plugin_root_dir: str | None,
    port_id: str,
) -> str:
    return (
        "#!/usr/bin/env python3\n"
        f"# Auto-generated by port-session ({port_id}): {src} -> {dst} hook wrapper\n"
        "import json, os, subprocess, sys\n\n"
        f"SRC = {src!r}\n"
        f"DST = {dst!r}\n"
        f"TARGET_CMD = {raw_cmd!r}\n"
        f"TIMEOUT_SEC = {max(1, timeout_sec)!r}\n"
        f"PLUGIN_ROOT_DIR = {plugin_root_dir!r}\n\n"
        "raw_in = sys.stdin.read()\n"
        "try:\n"
        "    d = json.loads(raw_in) if raw_in.strip() else {}\n"
        "except Exception:\n"
        "    d = None\n"
        "if isinstance(d, dict) and SRC != DST:\n"
        "    tn = d.get('tool_name') or ''\n"
        "    if DST == 'codex' and SRC == 'claude':\n"
        "        m = {'shell_command': 'Bash', 'exec_command': 'Bash', 'local_shell': 'Bash', 'apply_patch': 'Edit', 'web_search': 'WebSearch'}\n"
        "        d['tool_name'] = m.get(tn, tn)\n"
        "    elif DST == 'claude' and SRC == 'codex':\n"
        "        m = {'Bash': 'shell_command', 'Edit': 'apply_patch', 'Write': 'apply_patch', 'WebSearch': 'web_search'}\n"
        "        d['tool_name'] = m.get(tn, tn)\n"
        "    raw_in = json.dumps(d)\n"
        "cwd = (d.get('cwd') if isinstance(d, dict) else None) or os.getcwd()\n"
        "run_cwd = cwd if os.path.isdir(cwd) else os.getcwd()\n"
        "env = {**os.environ, 'CLAUDE_PROJECT_DIR': run_cwd}\n"
        "if PLUGIN_ROOT_DIR:\n"
        "    env.setdefault('CLAUDE_PLUGIN_ROOT', PLUGIN_ROOT_DIR)\n"
        "    env.setdefault('PLUGIN_ROOT', PLUGIN_ROOT_DIR)\n"
        "proc = subprocess.run(['/bin/sh', '-c', TARGET_CMD], input=raw_in, capture_output=True, text=True, cwd=run_cwd, env=env, timeout=TIMEOUT_SEC)\n"
        "if proc.stdout: sys.stdout.write(proc.stdout)\n"
        "if proc.stderr: sys.stderr.write(proc.stderr)\n"
        "sys.exit(proc.returncode)\n"
    )


def _map_hook_event(
    ev: str,
    src: VendorId,
    dst: VendorId,
) -> tuple[str | None, str, str | None]:
    """Return (target_event_or_None, orig_event, warning_code_or_None)."""
    if ev in ("Notification", "notify"):
        return None, ev, "WARN_HOOK_NOTIFICATION_SKIPPED"
    if ev in ("WorktreeCreate", "WorktreeRemove"):
        return None, ev, "WARN_HOOK_WORKTREE_LIFECYCLE_SKIPPED"

    if dst == "agy":
        if ev == "SessionStart":
            return "SessionStart", ev, None
        if ev == "UserPromptSubmit":
            return "PreInvocation", "UserPromptSubmit", None
        if ev in ("PreInvocation", "PreModelRequest"):
            return "PreInvocation", ev, None
        if ev in ("PostInvocation", "PostModelRequest"):
            return "PostInvocation", ev, None
        if ev == "PreToolUse":
            return "PreToolUse", ev, None
        if ev == "PostToolUse":
            return "PostToolUse", ev, ("WARN_AGY_POST_TOOL_NO_STDOUT_PAYLOAD" if src != "agy" else None)
        if ev == "PostToolUseFailure":
            return "PostToolUse", "PostToolUseFailure", None
        if ev == "Stop":
            return "Stop", ev, None
        if ev == "Interrupt":
            return "Stop", "Interrupt", None
        return None, ev, "WARN_HOOK_EVENT_UNSUPPORTED"

    if dst == "claude":
        if ev in (
            "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
            "Stop", "PermissionRequest", "SubagentStart", "SubagentStop",
            "PreCompact", "SessionEnd", "PostToolUseFailure",
        ):
            return ev, ev, None
        if ev in ("PreInvocation", "PreModelRequest"):
            return "UserPromptSubmit", ev, "WARN_HOOK_PER_CALL_DEGRADED_TO_TURN"
        return None, ev, "WARN_HOOK_EVENT_UNSUPPORTED"

    # dst == "codex"
    if ev in (
        "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
        "Stop", "PermissionRequest", "SubagentStart", "SubagentStop",
        "PreCompact", "PostCompact", "SessionEnd", "Interrupt",
        "PreModelRequest", "PostModelRequest",
    ):
        return ev, ev, None
    if ev == "PreInvocation":
        return "PreModelRequest", ev, None
    if ev == "PostInvocation":
        return "PostModelRequest", ev, None
    return None, ev, "WARN_HOOK_EVENT_UNSUPPORTED"


def translate_hooks(
    hooks: list[HookItem],
    src: VendorId,
    dst: VendorId,
    dst_roots: GitRoots,
    mcp_server_map: dict[str, tuple[str, str]],
    ids: PortIds,
    tx: TransactionManager,
    opts: PortOptions,
) -> EnvWriteResult:
    """Compile 15 lifecycle hook events, matchers, Shim A / Reverse Shim B, and Codex wt gate (SPEC-02 §5)."""
    res = EnvWriteResult()
    if opts.no_env or not hooks:
        return res

    dst_wt = Path(canonical_path(dst_roots.worktree_root))
    wt_real = str(dst_wt)
    main_real = canonical_path(dst_roots.main_checkout_root)
    exclude_rels: list[str] = []
    mcp_rev = {short_s: orig_s for orig_s, (_, short_s) in mcp_server_map.items()}

    agy_group: dict[str, Any] = {"enabled": True}
    claude_hooks_by_ev: dict[str, list[dict[str, Any]]] = {}
    codex_hooks_by_ev: dict[str, list[dict[str, Any]]] = {}

    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    codex_trusted = _resolve_codex_trust(codex_home, dst_roots, tx, opts) if dst == "codex" else True
    use_codex_wt_gate = dst == "codex" and codex_trusted and dst_roots.is_git and wt_real != main_real

    ported_count = 0
    gate_idx = 0

    for idx, hook in enumerate(hooks):
        w_codes: list[str] = []
        target_ev, orig_ev, ev_warn = _map_hook_event(hook.event, src, dst)
        if target_ev is None:
            if ev_warn:
                res.warnings.append(
                    DiagnosticWarning(
                        code=ev_warn,
                        severity="warning",
                        message=f"Hook event '{hook.event}' skipped on {dst}.",
                        item_ref=hook.event,
                    )
                )
                w_codes.append(ev_warn)
            res.manifest_items.append(
                ManifestEnvItem(
                    category="hook", logical_name=f"{hook.event}[{idx}]", source_scope="workspace",
                    target_scope="none", source_digest_sha256=hook.sha256, target_rel_path="",
                    status="skipped", warning_codes=w_codes,
                )
            )
            continue

        if ev_warn:
            res.warnings.append(
                DiagnosticWarning(
                    code=ev_warn,
                    severity="warning",
                    message=f"Hook '{hook.event}' mapped to '{target_ev}' on {dst} ({ev_warn}).",
                    item_ref=hook.event,
                )
            )
            w_codes.append(ev_warn)

        eff_type = hook.handler_type
        eff_cmd = hook.command

        # Section 5.5 Non-portable handler degradation & safety blocks
        if eff_type == "http":
            if dst != "claude":
                http_script = _render_http_hook_shim(hook, ids.port_id)
                rel_http = f".port_session/{ids.port_id}/hooks/http-hook-{idx}.py"
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / rel_http, http_script, mode=0o700)
                eff_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(dst_wt / rel_http))}"
                eff_type = "command"
                res.warnings.append(
                    DiagnosticWarning(
                        code="WARN_HOOK_HTTP_SHIMMED_TO_COMMAND",
                        severity="warning",
                        message=f"Shimmed HTTP hook '{hook.url}' to local urllib command script.",
                        item_ref=hook.event,
                    )
                )
                w_codes.append("WARN_HOOK_HTTP_SHIMMED_TO_COMMAND")
        elif eff_type == "mcp_tool":
            if not (src == "codex" and dst == "codex"):
                if hook.event == "PreToolUse" and hook.on_failure == "block" and not opts.force_degraded_hooks and not opts.yes:
                    raise PortSessionError(
                        "ERR_DEGRADED_SECURITY_HOOK_BLOCKED",
                        "Blocking PreToolUse mcp_tool hook cannot be ported; pass --force-degraded-hooks to drop.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                res.warnings.append(
                    DiagnosticWarning(
                        code="WARN_HOOK_MCP_TOOL_UNSUPPORTED",
                        severity="security",
                        message=f"Dropped unsupported mcp_tool hook on '{hook.event}'.",
                        item_ref=hook.event,
                    )
                )
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="hook", logical_name=f"{hook.event}[{idx}]", source_scope="workspace",
                        target_scope="none", source_digest_sha256=hook.sha256, target_rel_path="",
                        status="skipped", warning_codes=[*w_codes, "WARN_HOOK_MCP_TOOL_UNSUPPORTED"],
                    )
                )
                continue
        elif eff_type in ("prompt", "agent"):
            if dst == "agy" or use_codex_wt_gate:
                guards_sensitive = hook.event == "PreToolUse" and (not hook.matcher.strip() or bool(_SENSITIVE_GUARD_RE.search(hook.matcher)))
                if guards_sensitive and not opts.force_degraded_hooks and not opts.yes:
                    raise PortSessionError(
                        "ERR_DEGRADED_SECURITY_HOOK_BLOCKED",
                        f"PreToolUse {eff_type} validator cannot be safely scoped on {dst}; pass --force-degraded-hooks to drop.",
                        ExitCode.PREFLIGHT_BLOCKED,
                    )
                res.warnings.append(
                    DiagnosticWarning(
                        code="WARN_HOOK_LLM_VALIDATOR_DROPPED",
                        severity="security",
                        message=f"Dropped non-portable '{eff_type}' validator hook on '{hook.event}'.",
                        item_ref=hook.event,
                    )
                )
                res.manifest_items.append(
                    ManifestEnvItem(
                        category="hook", logical_name=f"{hook.event}[{idx}]", source_scope="workspace",
                        target_scope="none", source_digest_sha256=hook.sha256, target_rel_path="",
                        status="skipped", warning_codes=[*w_codes, "WARN_HOOK_LLM_VALIDATOR_DROPPED"],
                    )
                )
                continue

        compiled_matcher = _compile_matcher(hook.matcher, src, dst, mcp_server_map)

        if dst == "agy":
            ps_dir = dst_wt / ".agents" / "plugins" / ids.port_id
            shim_name = f"shim-{target_ev.lower()}-{idx}.py"
            shim_rel_in_plug = f"./scripts/{shim_name}"
            shim_src = _render_shim_a(
                target_ev, orig_ev, eff_cmd, hook.timeout_sec, hook.on_failure,
                mcp_rev, hook.plugin_root_dir, ids.port_id,
            )
            if not opts.dry_run:
                tx.write_created_file(ps_dir / "scripts" / shim_name, shim_src, mode=0o700)

            h_obj = {"type": "command", "command": shim_rel_in_plug, "timeout": hook.timeout_sec}
            if target_ev in _AGY_TOOL_EVENTS:
                agy_group.setdefault(target_ev, []).append({"matcher": compiled_matcher or "*", "hooks": [h_obj]})
            else:
                agy_group.setdefault(target_ev, []).append(h_obj)

            ported_count += 1
            res.manifest_items.append(
                ManifestEnvItem(
                    category="hook", logical_name=f"{hook.event}[{idx}]", source_scope="workspace",
                    target_scope=ids.port_id, source_digest_sha256=hook.sha256,
                    target_rel_path=f".agents/plugins/{ids.port_id}/hooks.json",
                    status="shimmed", warning_codes=w_codes,
                )
            )

        elif dst == "claude":
            if eff_type in ("prompt", "agent"):
                h_entry: dict[str, Any] = {"type": eff_type, "prompt": hook.prompt, "timeout": hook.timeout_sec, "statusMessage": ids.port_id}
                if hook.model:
                    h_entry["model"] = hook.model
                st_val = "ported"
            elif eff_type == "http":
                h_entry = {
                    "type": "http",
                    "url": hook.url,
                    "headers": dict(hook.headers),
                    "allowedEnvVars": list(hook.allowed_env_vars),
                    "timeout": hook.timeout_sec,
                    "statusMessage": ids.port_id,
                }
                st_val = "ported"
            elif src == "agy":
                rev_rel = f".port_session/{ids.port_id}/hooks/rev-shim-{target_ev.lower()}-{idx}.py"
                rev_code = _render_reverse_shim_b(target_ev, orig_ev, hook.orig_hook_dir_rel, eff_cmd, hook.timeout_sec, ids.port_id)
                if not opts.dry_run:
                    tx.write_created_file(dst_wt / rev_rel, rev_code, mode=0o700)
                cmd_invoke = f"{shlex.quote(sys.executable)} {shlex.quote(str(dst_wt / rev_rel))}"
                h_entry = {"type": "command", "command": cmd_invoke, "timeout": hook.timeout_sec}
                st_val = "shimmed"
            else:
                if ids.port_id in eff_cmd and src == "claude":
                    cmd_invoke = eff_cmd
                else:
                    pass_rel = f".port_session/{ids.port_id}/hooks/pass-{target_ev.lower()}-{idx}.py"
                    pass_code = _render_claude_codex_passthrough(src, dst, eff_cmd, hook.timeout_sec, hook.plugin_root_dir, ids.port_id)
                    if not opts.dry_run:
                        tx.write_created_file(dst_wt / pass_rel, pass_code, mode=0o700)
                    cmd_invoke = f"{shlex.quote(sys.executable)} {shlex.quote(str(dst_wt / pass_rel))}"
                h_entry = {"type": "command", "command": cmd_invoke, "timeout": hook.timeout_sec}
                st_val = "ported" if src == "claude" else "shimmed"

            grp: dict[str, Any] = {"hooks": [h_entry]}
            if target_ev in _CLAUDE_TOOL_EVENTS and compiled_matcher:
                grp["matcher"] = compiled_matcher
            claude_hooks_by_ev.setdefault(target_ev, []).append(grp)
            ported_count += 1
            res.manifest_items.append(
                ManifestEnvItem(
                    category="hook", logical_name=f"{hook.event}[{idx}]", source_scope="workspace",
                    target_scope="workspace_local", source_digest_sha256=hook.sha256,
                    target_rel_path=".claude/settings.local.json", status=st_val, warning_codes=w_codes,
                )
            )

        else:  # dst == "codex"
            if eff_type in ("prompt", "agent"):
                tagged_prompt = hook.prompt if ids.port_id in hook.prompt else f"{hook.prompt.rstrip()}\n<!-- {ids.port_id} -->"
                inner_h: dict[str, Any] = {
                    "type": eff_type,
                    "prompt": tagged_prompt,
                    "timeoutSec": hook.timeout_sec,
                    "onFailure": hook.on_failure,
                }
                if hook.model:
                    inner_h["model"] = hook.model
                st_val = "ported"
            else:
                if src == "agy":
                    rev_rel = f".port_session/{ids.port_id}/hooks/rev-shim-{target_ev.lower()}-{idx}.py"
                    rev_code = _render_reverse_shim_b(target_ev, orig_ev, hook.orig_hook_dir_rel, eff_cmd, hook.timeout_sec, ids.port_id)
                    if not opts.dry_run:
                        tx.write_created_file(dst_wt / rev_rel, rev_code, mode=0o700)
                    inner_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(dst_wt / rev_rel))}"
                    st_val = "shimmed"
                elif ids.port_id in eff_cmd:
                    inner_cmd = eff_cmd
                    st_val = "ported" if src == "codex" else "shimmed"
                else:
                    pass_rel = f".port_session/{ids.port_id}/hooks/pass-{target_ev.lower()}-{idx}.py"
                    pass_code = _render_claude_codex_passthrough(src, dst, eff_cmd, hook.timeout_sec, hook.plugin_root_dir, ids.port_id)
                    if not opts.dry_run:
                        tx.write_created_file(dst_wt / pass_rel, pass_code, mode=0o700)
                    inner_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(dst_wt / pass_rel))}"
                    st_val = "ported" if src == "codex" else "shimmed"

                if use_codex_wt_gate:
                    gate_file = tx.archive_root / f"codex-wt-gate-{gate_idx}.py"
                    gate_idx += 1
                    gate_src = _render_codex_wt_gate(wt_real, inner_cmd, hook.timeout_sec, ids.port_id)
                    if not opts.dry_run:
                        tx.write_created_file(gate_file, gate_src, mode=0o700)
                    final_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(gate_file))}"
                    st_val = "shimmed"
                else:
                    final_cmd = inner_cmd

                inner_h = {
                    "type": "command",
                    "command": final_cmd,
                    "timeoutSec": hook.timeout_sec,
                    "onFailure": hook.on_failure,
                }

            cx_grp: dict[str, Any] = {"hooks": [inner_h]}
            if target_ev in _CODEX_TOOL_EVENTS and compiled_matcher:
                cx_grp["matcher"] = compiled_matcher
            codex_hooks_by_ev.setdefault(target_ev, []).append(cx_grp)
            ported_count += 1
            res.manifest_items.append(
                ManifestEnvItem(
                    category="hook", logical_name=f"{hook.event}[{idx}]", source_scope="workspace",
                    target_scope="codex_user_gated" if use_codex_wt_gate else "workspace",
                    source_digest_sha256=hook.sha256,
                    target_rel_path="~/.codex/hooks.json" if use_codex_wt_gate else ".codex/hooks.json",
                    status=st_val, warning_codes=w_codes,
                )
            )

    # Flush target hook configuration files
    if dst == "agy" and ported_count > 0:
        ps_dir = dst_wt / ".agents" / "plugins" / ids.port_id
        if not opts.dry_run:
            _ensure_agy_plugin_json(ps_dir, ids.port_id, f"Ported hooks & MCP plugin ({ids.port_id})", tx, mode=0o644)
            tx.apply_json_merge(
                ps_dir / "hooks.json",
                [[ids.port_id]],
                lambda doc: {**doc, ids.port_id: agy_group},
                mode=0o644,
            )
        exclude_rels.append(f"/.agents/plugins/{ids.port_id}/")
        if ids.port_id not in res.agy_plugin_ids:
            res.agy_plugin_ids.append(ids.port_id)

    elif dst == "claude" and claude_hooks_by_ev:
        if not opts.dry_run:
            def _mut_cl_hooks(doc: dict[str, Any]) -> dict[str, Any]:
                h_root = doc.setdefault("hooks", {})
                for ev_k, grps in claude_hooks_by_ev.items():
                    cur_g = list(h_root.get(ev_k) or [])
                    cur_g.extend(grps)
                    h_root[ev_k] = cur_g
                return doc

            tx.apply_json_merge(
                dst_wt / ".claude" / "settings.local.json",
                [],
                _mut_cl_hooks,
                array_match_substr=ids.port_id,
                mode=0o600,
            )
        exclude_rels.append("/.claude/settings.local.json")

    elif dst == "codex" and codex_hooks_by_ev:
        hooks_target = (codex_home / "hooks.json") if use_codex_wt_gate else (dst_wt / ".codex" / "hooks.json")
        match_sub = str(tx.archive_root) if use_codex_wt_gate else ids.port_id
        f_mode = 0o600 if use_codex_wt_gate else 0o644
        if not opts.dry_run:
            def _mut_cx_hooks(doc: dict[str, Any]) -> dict[str, Any]:
                h_root = doc.setdefault("hooks", {})
                for ev_k, grps in codex_hooks_by_ev.items():
                    cur_g = list(h_root.get(ev_k) or [])
                    cur_g.extend(grps)
                    h_root[ev_k] = cur_g
                return doc

            tx.apply_json_merge(hooks_target, [], _mut_cx_hooks, array_match_substr=match_sub, mode=f_mode)

        if not use_codex_wt_gate:
            exclude_rels.append("/.codex/hooks.json")

        enable_hooks = opts.enable_ported_hooks
        if enable_hooks is None:
            if not opts.dry_run and opts.interactive_tty and not opts.yes:
                total_h = sum(len(grps) for grps in codex_hooks_by_ev.values())
                try:
                    h_ans = input(
                        f"Enable {total_h} ported hook group(s) in Codex via --dangerously-bypass-hook-trust? [y/N]: "
                    ).strip().lower()
                except EOFError:
                    h_ans = "n"
                enable_hooks = h_ans in ("y", "yes")
            else:
                enable_hooks = bool(opts.yes)

        if enable_hooks:
            res.cli_flags.append("--dangerously-bypass-hook-trust")
            res.warnings.append(
                DiagnosticWarning(
                    code="WARN_CODEX_HOOK_TRUST_EPHEMERAL",
                    severity="warning",
                    message="--dangerously-bypass-hook-trust applies only to this session; run /hooks in TUI to persist.",
                )
            )

    if exclude_rels:
        eff_target_cwd = (
            tx.journal.workdir_realpath
            if (tx.journal is not None and tx.journal.workdir_realpath)
            else str(dst_wt)
        )
        _register_exclude_paths(str(dst_wt), eff_target_cwd, ids.port_id, exclude_rels, opts.commit_env, tx, opts.dry_run)

    return res
