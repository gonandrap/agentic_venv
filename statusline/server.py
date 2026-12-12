#!/usr/bin/env python3
"""Custom Codex CLI MCP statusline server replicating Claude Code's footer.

Renders:
- Bold magenta [ISOLATED] badge when cwd is inside ~/contribution (or profile == "contribution")
- Cyan model display name (+ reasoning effort)
- 20-char colored context bar (green <40%, yellow 40-79%, red >=80%) + pct% (usedk/ctxk)
- Bold red !! DUMB ZONE !! alert when context usage >= 40%
- Magenta git branch (fast cached subprocess with 0.2s timeout)
- Compact account rate-limit indicator when present
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

URI = "ui://codex-statusline/footer"
CONTRIB_ROOT = os.path.realpath(
    os.environ.get("CODEX_HARNESS_ISOLATED_ROOT", str(Path.home() / "contribution"))
)
GIT_TIMEOUT_SEC = 0.2
GIT_CACHE_TTL_SEC = 2.0

TOOL = {
    "name": "statusline",
    "title": "Claude-style Statusline",
    "description": (
        "Show isolated badge, model + effort, 20-char context bar, "
        "DUMB ZONE alert, git branch, and rate limits in the Codex footer."
    ),
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}
    },
}

_git_cache: dict[str, tuple[float, str]] = {}


def _is_contribution_cwd(cwd: str) -> bool:
    if not cwd:
        return False
    try:
        real = os.path.realpath(cwd)
    except OSError:
        real = os.path.abspath(cwd)
    return real == CONTRIB_ROOT or real.startswith(CONTRIB_ROOT + os.sep)


def _git_branch(cwd: str) -> str:
    if not cwd or not os.path.isdir(cwd):
        return ""
    now = time.monotonic()
    cached = _git_cache.get(cwd)
    if cached and (now - cached[0]) < GIT_CACHE_TTL_SEC:
        return cached[1]

    branch = ""
    try:
        res = subprocess.run(
            ["git", "-C", cwd, "--no-optional-locks", "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SEC,
            check=False,
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
        else:
            res2 = subprocess.run(
                ["git", "-C", cwd, "--no-optional-locks", "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SEC,
                check=False,
            )
            if res2.returncode == 0:
                branch = res2.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        branch = ""

    _git_cache[cwd] = (now, branch)
    if len(_git_cache) > 32:
        _git_cache.clear()
    return branch


def _build_bar(pct: float, width: int = 20) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = max(0, min(width, int((clamped / 100.0) * width)))
    return ("█" * filled) + ("░" * (width - filled))


def _window_label(minutes: int | None, fallback: str) -> str:
    if not isinstance(minutes, int) or minutes <= 0:
        return fallback
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def _format_rate_limits(account: dict) -> tuple[str, str] | None:
    snapshots = account.get("rate_limits")
    if not isinstance(snapshots, list) or not snapshots:
        return None
    parts: list[str] = []
    max_pct = 0.0
    for snap in snapshots:
        if not isinstance(snap, dict):
            continue
        primary = snap.get("primary_limit")
        secondary = snap.get("secondary_limit")
        if isinstance(primary, dict) and primary.get("used_percent") is not None:
            p = float(primary["used_percent"])
            max_pct = max(max_pct, p)
            lbl = _window_label(primary.get("window_minutes"), "5h")
            parts.append(f"{lbl}:{int(round(p))}%")
        if isinstance(secondary, dict) and secondary.get("used_percent") is not None:
            s = float(secondary["used_percent"])
            max_pct = max(max_pct, s)
            lbl = _window_label(secondary.get("window_minutes"), "7d")
            parts.append(f"{lbl}:{int(round(s))}%")
        if parts:
            break
    if not parts:
        return None
    color = "red" if max_pct >= 85 else ("yellow" if max_pct >= 65 else "status-limit")
    return (" ".join(parts), color)


def render(state: dict) -> dict:
    """Return the UiTree for this resource read's thread."""
    if not isinstance(state, dict):
        state = {}
    thread = state.get("thread") if isinstance(state.get("thread"), dict) else {}
    config = state.get("config") if isinstance(state.get("config"), dict) else {}
    account = state.get("account") if isinstance(state.get("account"), dict) else {}
    workspace = thread.get("workspace") if isinstance(thread.get("workspace"), dict) else {}
    model_obj = thread.get("model") if isinstance(thread.get("model"), dict) else {}
    usage = thread.get("usage") if isinstance(thread.get("usage"), dict) else {}
    ctx = usage.get("context") if isinstance(usage.get("context"), dict) else {}

    children: list[dict] = []

    cwd = workspace.get("cwd") if isinstance(workspace.get("cwd"), str) else ""
    profile = config.get("profile") if isinstance(config.get("profile"), str) else ""
    if _is_contribution_cwd(cwd) or profile == "contribution":
        children.append(
            {
                "type": "text",
                "props": {"color": "magenta", "weight": "bold"},
                "children": ["[ISOLATED]"],
            }
        )

    model_name = model_obj.get("display_name") or model_obj.get("id") or "Codex"
    effort = model_obj.get("reasoning_level")
    model_label = f"{model_name} ({effort})" if effort else str(model_name)
    children.append(
        {"type": "text", "props": {"color": "cyan"}, "children": [model_label]}
    )

    ctx_size = ctx.get("context_window_size")
    used_tokens = ctx.get("used_tokens")
    used_pct = ctx.get("used_percentage")

    if used_pct is None and isinstance(used_tokens, (int, float)) and isinstance(ctx_size, (int, float)) and ctx_size > 0:
        used_pct = (float(used_tokens) * 100.0) / float(ctx_size)
    if used_tokens is None and isinstance(used_pct, (int, float)) and isinstance(ctx_size, (int, float)) and ctx_size > 0:
        used_tokens = int((float(used_pct) / 100.0) * float(ctx_size))

    if isinstance(used_pct, (int, float)):
        pct_val = max(0.0, min(100.0, float(used_pct)))
        pct_int = int(round(pct_val))
        if pct_int >= 80:
            bar_color = "red"
        elif pct_int >= 40:
            bar_color = "yellow"
        else:
            bar_color = "green"

        bar = _build_bar(pct_val, width=20)
        if isinstance(ctx_size, (int, float)) and ctx_size > 0 and isinstance(used_tokens, (int, float)):
            tok_text = f"{pct_int}% ({int(used_tokens) // 1000}k/{int(ctx_size) // 1000}k)"
        else:
            tok_text = f"{pct_int}%"

        ctx_children: list[dict] = [
            {"type": "text", "props": {"color": bar_color}, "children": [bar]},
            {"type": "text", "props": {"color": "status-metadata"}, "children": [tok_text]},
        ]
        if pct_int >= 40:
            ctx_children.append(
                {
                    "type": "text",
                    "props": {"color": "red", "weight": "bold"},
                    "children": ["!! DUMB ZONE !!"],
                }
            )
        children.append(
            {"type": "row", "props": {"gap": 1, "wrap": "nowrap"}, "children": ctx_children}
        )

    branch = _git_branch(cwd)
    if branch:
        children.append(
            {"type": "text", "props": {"color": "magenta"}, "children": [f"⎇ {branch}"]}
        )

    rl = _format_rate_limits(account)
    if rl is not None:
        rl_text, rl_color = rl
        children.append(
            {"type": "text", "props": {"color": rl_color}, "children": [rl_text]}
        )

    return {"type": "row", "props": {"gap": 2, "wrap": "wrap"}, "children": children}


def respond(method: str, params: dict) -> dict:
    if not isinstance(params, dict):
        params = {}
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "codex-statusline", "version": "1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {
            "content": [{"type": "text", "text": f"The statusline resource is {URI}."}]
        }
    if method == "resources/list":
        return {
            "resources": [
                {"name": "footer", "uri": URI, "mimeType": "application/json"}
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        state = meta.get("com.openai/codex-statusline-state", {})
        return {
            "contents": [
                {
                    "uri": URI,
                    "mimeType": "application/json",
                    "text": json.dumps(render(state), ensure_ascii=False),
                }
            ]
        }
    raise KeyError(method)


def main() -> None:
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        reply: dict = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(
                request.get("method"), str
            ):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params", {}))
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
