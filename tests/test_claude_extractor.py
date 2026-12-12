"""Unit tests for codex_harness.extractors.claude (100% sandbox-safe /tmp fixtures)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codex_harness.extractors.claude import extract_claude
from codex_harness.models import ExtractRequest


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _build_full_user_claude_home(root: Path) -> tuple[Path, Path]:
    """Build a synthetic ~/.claude + sibling ~/.claude.json inside ``root``."""
    claude_home = root / ".claude"
    claude_home.mkdir(parents=True, exist_ok=True)

    # Instructions & rules & caveman flag
    _write_text(
        claude_home / "CLAUDE.md",
        "## Code Navigation\nPrefer Pyright LSP for Python symbol lookups.\n",
    )
    _write_text(
        claude_home / "rules" / "python-style.md",
        "---\npaths:\n  - '**/*.py'\n---\nAlways use type annotations.\n",
    )
    _write_text(claude_home / ".caveman-active", "full\n")

    # An existing helper script for allow-rule path validation
    existing_script = claude_home / "bin" / "ok-helper.sh"
    _write_text(existing_script, "#!/bin/sh\necho ok\n")

    # User skills (including synced/ to be skipped and an invalid dir without SKILL.md)
    _write_text(
        claude_home / "skills" / "create-jira" / "SKILL.md",
        "---\nname: create-jira\ndescription: Create Jira tickets\n---\nOpen ENG tickets.\n",
    )
    _write_text(
        claude_home / "skills" / "shared-skill" / "SKILL.md",
        "---\nname: shared-skill\ndescription: User version\n---\nUser shared skill.\n",
    )
    _write_text(
        claude_home / "skills" / "synced" / "org_user" / "docx" / "SKILL.md",
        "---\nname: docx\ndescription: Synced skill\n---\nShould be skipped.\n",
    )
    (claude_home / "skills" / "not-a-skill").mkdir(parents=True, exist_ok=True)

    # User standalone agent
    _write_text(
        claude_home / "agents" / "user-helper.md",
        (
            "---\n"
            "name: user-helper\n"
            "description: Fast triage helper\n"
            "model: haiku\n"
            "tools: [Read, Grep]\n"
            "---\n"
            "Answer triage questions quickly.\n"
        ),
    )

    # Plugin cache: superpowers, caveman, atlassian, code-simplifier, security-guidance,
    # hookify (Claude-only), claude-code-setup (Claude-only), custom-plugin (generic hook)
    cache = claude_home / "plugins" / "cache"

    # superpowers
    sp_root = cache / "claude-plugins-official" / "superpowers" / "7.0.2"
    _write_text(
        sp_root / "skills" / "brainstorming" / "SKILL.md",
        "---\nname: brainstorming\ndescription: Brainstorm designs\n---\nBrainstorm first.\n",
    )
    _write_text(
        sp_root / "agents" / "code-reviewer.md",
        (
            "---\n"
            "name: code-reviewer\n"
            "description: Reviews code changes\n"
            "model: sonnet\n"
            "disallowedTools: Edit, Write\n"
            "---\n"
            "Check diffs carefully.\n"
        ),
    )

    # caveman
    caveman_root = cache / "caveman" / "caveman" / "84cc3c14fa1e"
    _write_text(
        caveman_root / "skills" / "caveman-review" / "SKILL.md",
        "---\nname: caveman-review\ndescription: Terse code review\n---\nReview tersely.\n",
    )

    # atlassian (skills + HTTP MCP in .mcp.json)
    atl_root = cache / "claude-plugins-official" / "atlassian" / "1.0.0"
    _write_text(
        atl_root / "skills" / "triage-issue" / "SKILL.md",
        "---\nname: triage-issue\ndescription: Triage Jira issue\n---\nTriage.\n",
    )
    _write_json(
        atl_root / ".mcp.json",
        {
            "mcpServers": {
                "atlassian": {
                    "type": "http",
                    "url": "https://mcp.atlassian.com/v2/mcp",
                }
            }
        },
    )

    # code-simplifier (agent)
    cs_root = cache / "claude-plugins-official" / "code-simplifier" / "1.0.0"
    _write_text(
        cs_root / "agents" / "code-simplifier.md",
        (
            "---\n"
            "name: code-simplifier\n"
            "description: Simplifies recently modified code\n"
            "model: opus\n"
            "---\n"
            "Keep behavior identical while simplifying.\n"
        ),
    )

    # hookify & claude-code-setup (Claude-only -> must be skipped with UnmappedItem)
    hookify_root = cache / "claude-plugins-official" / "hookify" / "0.1.1"
    _write_text(
        hookify_root / "skills" / "writing-rules" / "SKILL.md",
        "---\nname: writing-rules\ndescription: Write hookify rules\n---\nHookify.\n",
    )
    _write_text(
        hookify_root / "agents" / "conversation-analyzer.md",
        "---\nname: conversation-analyzer\ndescription: Analyze transcripts\nmodel: inherit\n---\nAnalyze.\n",
    )
    ccs_root = cache / "claude-plugins-official" / "claude-code-setup" / "1.0.1"
    _write_text(
        ccs_root / "skills" / "claude-automation-recommender" / "SKILL.md",
        "---\nname: claude-automation-recommender\ndescription: Recommend setup\n---\nSetup.\n",
    )

    # User settings.json + settings.local.json
    _write_json(
        claude_home / "settings.json",
        {
            "model": "opus",
            "theme": "dark-ansi",
            "statusLine": {
                "type": "command",
                "command": "bash ~/.claude/statusline-command.sh",
            },
            "enabledPlugins": {
                "superpowers@claude-plugins-official": True,
                "caveman@caveman": True,
                "atlassian@claude-plugins-official": True,
                "code-simplifier@claude-plugins-official": True,
                "security-guidance@claude-plugins-official": True,
                "hookify@claude-plugins-official": True,
                "claude-code-setup@claude-plugins-official": True,
                "disabled-plugin@claude-plugins-official": False,
            },
            "permissions": {
                "defaultMode": "auto",
                "allow": [
                    "Bash(git worktree:*)",
                    "Bash(limactl start dev-vm:*)",
                    "Bash(limactl start dev-vm)",
                    f"Bash({existing_script}:*)",
                    "Bash(/nonexistent/path/send-code.sh:*)",
                    "Bash(cat ~/.claude/*)",
                    "Read(//Users/someone/.claude/**)",
                ],
                "deny": [],
            },
            "autoMode": {
                "environment": {
                    "cloud": "GCP with registry.example.io",
                    "protected": ["prod", "production", "IAM/RBAC"],
                }
            },
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "startup",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "echo user-hook",
                                "timeout": 10,
                                "statusMessage": "User init",
                                "holdsTools": True,
                            }
                        ],
                    }
                ],
                "Notification": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "echo notify",
                            }
                        ]
                    }
                ],
            },
        },
    )
    _write_json(
        claude_home / "settings.local.json",
        {
            "permissions": {
                "allow": ["Bash(curl -fsS:*)"],
            }
        },
    )

    # Sibling ~/.claude.json with stdio MCP, HTTP MCP with env headers, and secrets to redact
    claude_json = root / ".claude.json"
    _write_json(
        claude_json,
        {
            "mcpServers": {
                "code-search": {
                    "command": "uv",
                    "args": ["run", "python", "server.py"],
                    "env": {
                        "API_TOKEN": "${CODE_SEARCH_TOKEN}",
                        "GITHUB_TOKEN": "ghp_plaintextsecretvalue999",
                    },
                },
                "secure-api": {
                    "type": "http",
                    "url": "https://user:supersecretpass@api.example.com/mcp",
                    "headers": {
                        "Authorization": "Bearer ${API_BEARER_TOKEN}",
                        "X-Goog-Api-Key": "${DEV_KNOWLEDGE_KEY}",
                        "X-Literal-Secret": "sk-literal-secret-header-123",
                    },
                },
                "bad-auth": {
                    "type": "http",
                    "url": "https://bad.example.com/mcp",
                    "headers": {
                        "Authorization": "Bearer sk-raw-bearer-token-456",
                    },
                },
            }
        },
    )

    return claude_home, claude_json


def _build_project_fixture(project_dir: Path, claude_json: Path | None = None) -> None:
    """Build a synthetic project with CLAUDE.md, .claude/{rules,skills,agents,settings}, .mcp.json."""
    _write_text(project_dir / "CLAUDE.md", "You are assistant. Prefer CLI commands.\n")
    _write_text(project_dir / ".claude" / "CLAUDE.md", "Use Serena for symbol edits.\n")
    _write_text(project_dir / "CLAUDE.local.md", "Local dev notes.\n")
    _write_text(
        project_dir / ".claude" / "rules" / "safety.md",
        "Never deploy to prod from dev branch.\n",
    )

    # Project skills (including collision with user `shared-skill`)
    _write_text(
        project_dir / ".claude" / "skills" / "shipit" / "SKILL.md",
        "---\nname: shipit\ndescription: Ship PR safely\n---\nRun tests and push.\n",
    )
    _write_text(
        project_dir / ".claude" / "skills" / "shared-skill" / "SKILL.md",
        "---\nname: shared-skill\ndescription: Project version\n---\nProject shared skill.\n",
    )

    # Project agents (sample_repo style: lead, reviewer, worker, plus collision with user-helper)
    _write_text(
        project_dir / ".claude" / "agents" / "lead.md",
        (
            "---\n"
            "name: lead\n"
            "description: Orchestrates reviewer and worker\n"
            "model: fable\n"
            "effort: high\n"
            "disallowedTools:\n"
            "  - Edit\n"
            "  - Write\n"
            "  - NotebookEdit\n"
            "---\n"
            "Delegate edits to worker; review with reviewer.\n"
        ),
    )
    _write_text(
        project_dir / ".claude" / "agents" / "reviewer.md",
        (
            "---\n"
            "name: reviewer\n"
            "description: Read-only PR defect finder\n"
            "model: opus\n"
            "disallowedTools: Edit, Write, NotebookEdit, Agent\n"
            "---\n"
            "Find bugs in the diff.\n"
        ),
    )
    _write_text(
        project_dir / ".claude" / "agents" / "worker.md",
        (
            "---\n"
            "name: worker\n"
            "description: Implements code changes\n"
            "model: sonnet\n"
            "isolation: worktree\n"
            "disallowedTools: Agent\n"
            "---\n"
            "Implement changes cleanly.\n"
        ),
    )
    _write_text(
        project_dir / ".claude" / "agents" / "user-helper.md",
        (
            "---\n"
            "name: user-helper\n"
            "description: Project-overridden helper\n"
            "model: sonnet\n"
            "---\n"
            "Project helper body.\n"
        ),
    )

    # Project settings.json + settings.local.json
    _write_json(
        project_dir / ".claude" / "settings.json",
        {
            "permissions": {
                "allow": ["Bash(mycli *)"],
                "deny": ["Bash(rm -rf /:*)"],
            },
            "statusLine": {"type": "command", "command": "echo proj-status"},
            "theme": "dark",
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash|Edit|Write",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "${CLAUDE_PROJECT_DIR}/.venv/bin/mycli _hook",
                                "timeout": 30,
                                "asyncRewake": True,
                                "if": "Bash(git*push*)",
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "mycli _post",
                                "timeout": 15,
                            }
                        ],
                    }
                ],
                "Notification": [
                    {
                        "hooks": [
                            {"type": "command", "command": "mycli _notify"}
                        ]
                    }
                ],
            },
        },
    )
    _write_json(
        project_dir / ".claude" / "settings.local.json",
        {
            "permissions": {
                "allow": ["Bash(pytest:*)"],
            }
        },
    )

    # Project MCP servers: .mcp.json + .claude/.mcp.json + optional ~/.claude.json projects entry
    _write_json(
        project_dir / ".claude" / ".mcp.json",
        {
            "mcpServers": {
                "claude-dir-mcp": {
                    "command": "python3",
                    "args": ["mcp_claude.py"],
                },
                "serena": {
                    "command": "uvx",
                    "args": ["old-serena"],
                },
            }
        },
    )
    _write_json(
        project_dir / ".mcp.json",
        {
            "mcpServers": {
                "serena": {
                    "command": "uvx",
                    "args": ["serena", "start-mcp-server", "--project", "${CLAUDE_PROJECT_DIR}"],
                },
                "code-search": {
                    "command": "uv",
                    "args": ["run", "project-code-search.py"],
                },
            }
        },
    )

    if claude_json is not None and claude_json.is_file():
        data = json.loads(claude_json.read_text(encoding="utf-8"))
        data.setdefault("projects", {})[str(project_dir.resolve())] = {
            "mcpServers": {
                "proj-registry-mcp": {
                    "type": "http",
                    "url": "https://registry.example.com/mcp",
                }
            }
        }
        _write_json(claude_json, data)


class TestClaudeExtractor(unittest.TestCase):
    def test_user_only_extraction_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_home, _ = _build_full_user_claude_home(root)

            req = ExtractRequest(vendor="claude", claude_home=claude_home)
            spec = extract_claude(req)

            # 1. Instructions: CLAUDE.md, rules/python-style.md, caveman persona, autoMode.environment
            titles = [b.title for b in spec.instructions]
            self.assertIn("Claude User Instructions (CLAUDE.md)", titles)
            self.assertIn("Claude User Rule: python-style", titles)
            self.assertIn("Caveman Persona (Claude)", titles)
            self.assertIn("Safety Guardrails (Claude autoMode.environment)", titles)
            self.assertEqual(spec.caveman_mode, "full")
            self.assertEqual(spec.model, "gpt-6.2-astra")

            rule_block = next(
                b for b in spec.instructions if b.title == "Claude User Rule: python-style"
            )
            self.assertIn("**/*.py", rule_block.content)
            self.assertIn("Always use type annotations.", rule_block.content)
            self.assertNotIn("---", rule_block.content)

            # 2. Skills: user skills + enabled plugins, skipping synced/ and Claude-only plugins
            skill_names = {s.name for s in spec.skills}
            self.assertIn("create-jira", skill_names)
            self.assertIn("shared-skill", skill_names)
            self.assertIn("brainstorming", skill_names)
            self.assertIn("caveman-review", skill_names)
            self.assertIn("triage-issue", skill_names)
            self.assertNotIn("docx", skill_names)  # synced/ skipped
            self.assertNotIn("writing-rules", skill_names)  # hookify skipped
            self.assertNotIn("claude-automation-recommender", skill_names)  # claude-code-setup skipped

            unmapped_items = {(u.category, u.item) for u in spec.unmapped}
            self.assertIn(("skills", "hookify/writing-rules"), unmapped_items)
            self.assertIn(
                ("skills", "claude-code-setup/claude-automation-recommender"),
                unmapped_items,
            )

            # 3. Agents: user + enabled plugins (skipping hookify conversation-analyzer)
            agents_by_name = {a.name: a for a in spec.agents}
            self.assertIn("user-helper", agents_by_name)
            self.assertIn("code-simplifier", agents_by_name)
            self.assertIn("code-reviewer", agents_by_name)
            self.assertNotIn("conversation-analyzer", agents_by_name)

            self.assertEqual(agents_by_name["code-simplifier"].model, "gpt-6.2-astra")
            self.assertEqual(agents_by_name["code-reviewer"].model, "gpt-6.2-sol")
            self.assertEqual(agents_by_name["user-helper"].model, "gpt-6-luna")
            self.assertIn(
                "Read-only role", agents_by_name["code-reviewer"].developer_instructions
            )
            self.assertIn(("agents", "hookify/conversation-analyzer"), unmapped_items)

            # 4. Permissions
            allow_patterns = [r.pattern for r in spec.rules if r.decision == "allow"]
            self.assertIn(["git", "worktree"], allow_patterns)
            self.assertIn(["limactl", "start", "dev-vm"], allow_patterns)
            self.assertIn(["curl", "-fsS"], allow_patterns)
            # Duplicate limactl start dev-vm deduplicated
            self.assertEqual(allow_patterns.count(["limactl", "start", "dev-vm"]), 1)
            # Existing script path allowed; missing script path skipped & recorded
            self.assertIn([str(claude_home / "bin" / "ok-helper.sh")], allow_patterns)
            self.assertNotIn(["/nonexistent/path/send-code.sh"], allow_patterns)
            self.assertIn(
                ("permissions", "Bash(/nonexistent/path/send-code.sh:*)"), unmapped_items
            )
            self.assertIn(("permissions", "Read(//Users/someone/.claude/**)"), unmapped_items)
            self.assertIn(("permissions", "Bash(cat ~/.claude/*)"), unmapped_items)
            self.assertEqual(spec.approval_policy, "on-request")
            self.assertEqual(spec.sandbox_mode, "workspace-write")

            # 5. Hooks: builtin plugin hooks + generic supported + unmapped Notification/holdsTools/hookify
            builtin_scripts = {h.builtin_script for h in spec.hooks if h.builtin_script}
            self.assertEqual(
                builtin_scripts,
                {
                    "caveman-activate.py",
                    "caveman-mode-tracker.py",
                    "superpowers-bootstrap.py",
                    "security-reminder.py",
                },
            )
            generic_cmds = [h.command for h in spec.hooks if not h.builtin_script]
            self.assertIn("echo user-hook", generic_cmds)
            self.assertNotIn("echo notify", generic_cmds)
            self.assertIn(("hooks", "event:Notification"), unmapped_items)
            self.assertIn(("hooks", "SessionStart.holdsTools"), unmapped_items)
            self.assertIn(("hooks", "plugin:hookify"), unmapped_items)

            # 6. MCP + strict secret redaction
            mcp_by_name = {m.name: m for m in spec.mcp_servers}
            self.assertIn("code-search", mcp_by_name)
            self.assertIn("atlassian", mcp_by_name)
            self.assertIn("secure-api", mcp_by_name)
            self.assertIn("bad-auth", mcp_by_name)

            self.assertEqual(mcp_by_name["code-search"].transport, "stdio")
            self.assertEqual(mcp_by_name["code-search"].command, "uv")
            self.assertIn("CODE_SEARCH_TOKEN", mcp_by_name["code-search"].env_vars)
            self.assertIn("GITHUB_TOKEN", mcp_by_name["code-search"].env_vars)

            self.assertEqual(mcp_by_name["atlassian"].transport, "http")
            self.assertEqual(
                mcp_by_name["atlassian"].url, "https://mcp.atlassian.com/v2/mcp"
            )

            self.assertEqual(
                mcp_by_name["secure-api"].url, "https://api.example.com/mcp"
            )
            self.assertEqual(
                mcp_by_name["secure-api"].bearer_token_env_var, "API_BEARER_TOKEN"
            )
            self.assertEqual(
                mcp_by_name["secure-api"].env_http_headers,
                {"X-Goog-Api-Key": "DEV_KNOWLEDGE_KEY"},
            )
            self.assertIsNone(mcp_by_name["bad-auth"].bearer_token_env_var)

            # Verify ZERO plaintext secrets appear anywhere in the entire HarnessSpec!
            serialized = repr(spec)
            for forbidden_secret in (
                "ghp_plaintextsecretvalue999",
                "supersecretpass",
                "sk-literal-secret-header-123",
                "sk-raw-bearer-token-456",
            ):
                self.assertNotIn(forbidden_secret, serialized)

            self.assertIn(("mcp", "code-search.env.GITHUB_TOKEN"), unmapped_items)
            self.assertIn(("mcp", "secure-api.url.credentials"), unmapped_items)
            self.assertIn(("mcp", "secure-api.headers.X-Literal-Secret"), unmapped_items)
            self.assertIn(("mcp", "bad-auth.headers.Authorization"), unmapped_items)

            # 7. Statusline & theme
            self.assertTrue(spec.tui.use_custom_statusline)
            self.assertEqual(spec.tui.theme, "ansi")

    def test_project_only_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_home, claude_json = _build_full_user_claude_home(root)
            project_dir = root / "my_project"
            project_dir.mkdir()
            _build_project_fixture(project_dir, claude_json=claude_json)

            req = ExtractRequest(
                vendor="claude",
                project_dir=project_dir,
                include_user=(),
                claude_home=claude_home,
            )
            spec = extract_claude(req)

            # Instructions: project only (zero user blocks)
            self.assertTrue(all(b.scope == "project" for b in spec.instructions))
            titles = [b.title for b in spec.instructions]
            self.assertIn("Project Instructions (CLAUDE.md)", titles)
            self.assertIn("Project Instructions (.claude/CLAUDE.md)", titles)
            self.assertIn("Project Local Instructions (CLAUDE.local.md)", titles)
            self.assertIn("Project Rule: safety", titles)
            self.assertIsNone(spec.caveman_mode)

            # Skills: project only
            self.assertEqual({s.name for s in spec.skills}, {"shipit", "shared-skill"})

            # Agents: project only (lead, reviewer, worker, user-helper)
            agents = {a.name: a for a in spec.agents}
            self.assertEqual(set(agents.keys()), {"lead", "reviewer", "worker", "user-helper"})
            self.assertEqual(agents["lead"].model, "gpt-6.2-astra")
            self.assertEqual(agents["lead"].reasoning_effort, "high")
            self.assertIn("Read-only role", agents["lead"].developer_instructions)
            self.assertIn("Do NOT spawn nested subagents", agents["reviewer"].developer_instructions)
            self.assertEqual(agents["worker"].model, "gpt-6.2-sol")

            unmapped_items = {(u.category, u.item) for u in spec.unmapped}
            self.assertIn(("agents", "worker.isolation=worktree"), unmapped_items)

            # Permissions: project allow & deny only
            allow_patterns = [r.pattern for r in spec.rules if r.decision == "allow"]
            deny_patterns = [r.pattern for r in spec.rules if r.decision == "forbidden"]
            self.assertEqual(allow_patterns, [["mycli"], ["pytest"]])
            self.assertEqual(deny_patterns, [["rm", "-rf", "/"]])

            # Hooks: project hooks with ${CLAUDE_PROJECT_DIR} expanded; no user builtins
            self.assertTrue(all(h.builtin_script is None for h in spec.hooks))
            events = {h.event for h in spec.hooks}
            self.assertEqual(events, {"PreToolUse", "PostToolUse"})
            pre_hook = next(h for h in spec.hooks if h.event == "PreToolUse")
            self.assertIn(str(project_dir), pre_hook.command)
            self.assertEqual(pre_hook.timeout, 30)
            self.assertIn(("hooks", "event:Notification"), unmapped_items)
            self.assertIn(("hooks", "PreToolUse.asyncRewake"), unmapped_items)
            self.assertIn(("hooks", "PreToolUse.if"), unmapped_items)

            # MCP: .mcp.json overrides .claude/.mcp.json + projects entry from ~/.claude.json
            mcps = {m.name: m for m in spec.mcp_servers}
            self.assertEqual(
                set(mcps.keys()),
                {"serena", "code-search", "claude-dir-mcp", "proj-registry-mcp"},
            )
            self.assertIn(str(project_dir), mcps["serena"].args)
            self.assertNotIn("old-serena", mcps["serena"].args)

            # Statusline
            self.assertTrue(spec.tui.use_custom_statusline)
            self.assertEqual(spec.tui.theme, "dark")

    def test_project_plus_selective_include_user_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_home, claude_json = _build_full_user_claude_home(root)
            project_dir = root / "my_project"
            project_dir.mkdir()
            _build_project_fixture(project_dir, claude_json=claude_json)

            # Include ONLY user instructions & skills
            req = ExtractRequest(
                vendor="claude",
                project_dir=project_dir,
                include_user=("instructions", "skills"),
                claude_home=claude_home,
            )
            spec = extract_claude(req)

            # Instructions: user comes BEFORE project
            scopes_seq = [b.scope for b in spec.instructions]
            self.assertIn("user", scopes_seq)
            self.assertIn("project", scopes_seq)
            first_proj_idx = scopes_seq.index("project")
            self.assertTrue(all(s == "user" for s in scopes_seq[:first_proj_idx]))
            self.assertTrue(all(s == "project" for s in scopes_seq[first_proj_idx:]))

            # Skills: user + plugin + project, AND project overrides user on `shared-skill`
            skills = {s.name: s for s in spec.skills}
            self.assertIn("create-jira", skills)  # user
            self.assertIn("brainstorming", skills)  # user plugin
            self.assertIn("shipit", skills)  # project
            self.assertEqual(skills["shared-skill"].scope, "project")
            self.assertEqual(
                skills["shared-skill"].source_path,
                (project_dir / ".claude" / "skills" / "shared-skill").resolve(),
            )

            # User agents, permissions, hooks, mcp MUST NOT be included
            agent_names = {a.name for a in spec.agents}
            self.assertNotIn("code-simplifier", agent_names)
            self.assertNotIn("code-reviewer", agent_names)
            self.assertEqual(agent_names, {"lead", "reviewer", "worker", "user-helper"})

            allow_patterns = [r.pattern for r in spec.rules if r.decision == "allow"]
            self.assertNotIn(["git", "worktree"], allow_patterns)
            self.assertIn(["mycli"], allow_patterns)

            self.assertTrue(all(h.builtin_script is None for h in spec.hooks))

            mcp_names = {m.name for m in spec.mcp_servers}
            self.assertNotIn("atlassian", mcp_names)
            self.assertNotIn("secure-api", mcp_names)
            self.assertIn("serena", mcp_names)

            # Now test collision precedence for agents & mcp when all user parts included
            req_all = ExtractRequest(
                vendor="claude",
                project_dir=project_dir,
                include_user=(
                    "instructions",
                    "skills",
                    "agents",
                    "permissions",
                    "hooks",
                    "mcp",
                    "statusline",
                ),
                claude_home=claude_home,
            )
            spec_all = extract_claude(req_all)
            agents_all = {a.name: a for a in spec_all.agents}
            self.assertEqual(agents_all["user-helper"].scope, "project")
            self.assertEqual(agents_all["user-helper"].model, "gpt-6.2-sol")

            mcps_all = {m.name: m for m in spec_all.mcp_servers}
            self.assertEqual(mcps_all["code-search"].scope, "project")
            self.assertEqual(mcps_all["code-search"].args, ["run", "project-code-search.py"])
            self.assertIn("atlassian", mcps_all)

    def test_isolated_profile_dir_and_deny_globs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Put a sibling ~/.claude.json that MUST NOT be read by isolated profile!
            _write_json(
                root / ".claude.json",
                {
                    "mcpServers": {
                        "work-only-mcp": {"command": "work-mcp", "args": []},
                    }
                },
            )

            iso_home = root / ".claude-contribution"
            iso_home.mkdir()
            _write_text(
                iso_home / "CLAUDE.md",
                "Isolated personal GitHub identity (personal-user).\n",
            )
            _write_text(iso_home / ".caveman-active", "caveman\n")
            _write_json(
                iso_home / ".claude.json",
                {
                    "mcpServers": {
                        "personal-mcp": {"command": "personal-mcp", "args": ["--ok"]},
                    }
                },
            )
            _write_json(
                iso_home / "settings.json",
                {
                    "model": "fable",
                    "permissions": {
                        "allow": ["Bash(git worktree:*)"],
                        "deny": [
                            "Bash(*/opt/homebrew/Cellar/gh/*)",
                            "Bash(*/opt/homebrew/bin/gh*)",
                            "Bash(git * -c core.hooksPath*)",
                            "Bash(git *--no-verify*)",
                            "Bash(git -c core.hooksPath*)",
                            "Bash(git commit * -n*)",
                            "Bash(git commit -n*)",
                            "Bash(git push --no-verify:*)",
                        ],
                    },
                },
            )

            req = ExtractRequest(vendor="claude", claude_home=iso_home)
            spec = extract_claude(req)

            # Isolated profile reads its OWN .claude.json, NOT sibling ~/.claude.json
            mcp_names = {m.name for m in spec.mcp_servers}
            self.assertEqual(mcp_names, {"personal-mcp"})
            self.assertNotIn("work-only-mcp", mcp_names)

            self.assertEqual(spec.model, "gpt-6.2-astra")
            self.assertEqual(spec.caveman_mode, "caveman")

            # Mid-command / leading globs -> BashGuardRule
            guard_patterns = {g.pattern for g in spec.bash_guards}
            self.assertIn("*/opt/homebrew/Cellar/gh/*", guard_patterns)
            self.assertIn("*/opt/homebrew/bin/gh*", guard_patterns)
            self.assertIn("git * -c core.hooksPath*", guard_patterns)
            self.assertIn("git *--no-verify*", guard_patterns)
            self.assertIn("git commit * -n*", guard_patterns)
            self.assertIn("git commit -n*", guard_patterns)
            self.assertIn("git -c core.hooksPath*", guard_patterns)

            # Exact prefix deny rules -> RuleSpec(decision="forbidden")
            forbidden_patterns = [
                r.pattern for r in spec.rules if r.decision == "forbidden"
            ]
            self.assertIn(["git", "push", "--no-verify"], forbidden_patterns)
            self.assertIn(["git", "commit", "-n"], forbidden_patterns)
            self.assertIn(["git", "-c", "core.hooksPath"], forbidden_patterns)

            # Pure mid-command globs must NOT appear as broken Starlark rules
            for rule in spec.rules:
                for token in rule.pattern:
                    if isinstance(token, str):
                        self.assertNotIn("*", token)

    def test_plugin_json_mcp_custom_plugin_hooks_and_caveman_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_home = root / ".claude"
            claude_home.mkdir()

            # Caveman explicitly turned off via flag file
            _write_text(claude_home / ".caveman-active", "off\n")

            # Custom plugin with plugin.json mcpServers + custom hooks/hooks.json
            plug_root = claude_home / "plugins" / "cache" / "custom-mkt" / "my-plug" / "2.1.0"
            _write_json(
                plug_root / ".claude-plugin" / "plugin.json",
                {
                    "name": "my-plug",
                    "mcpServers": {
                        "custom-stdio": {
                            "command": "${CLAUDE_PLUGIN_ROOT}/bin/run.sh",
                            "args": ["--mode", "fast"],
                        }
                    },
                },
            )
            _write_json(
                plug_root / "hooks" / "hooks.json",
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/check.py",
                                        "timeout": 12,
                                    },
                                    {
                                        "type": "prompt",
                                        "prompt": "Check this",
                                    },
                                ],
                            }
                        ]
                    }
                },
            )

            _write_json(
                claude_home / "settings.json",
                {
                    "enabledPlugins": {
                        "my-plug@custom-mkt": True,
                        "caveman@caveman": True,
                    }
                },
            )

            spec = extract_claude(ExtractRequest(vendor="claude", claude_home=claude_home))

            # Caveman mode disabled when .caveman-active == "off"
            self.assertIsNone(spec.caveman_mode)
            self.assertFalse(
                any("Caveman Persona" in b.title for b in spec.instructions)
            )

            # Custom plugin MCP with ${CLAUDE_PLUGIN_ROOT} substituted
            mcps = {m.name: m for m in spec.mcp_servers}
            self.assertIn("custom-stdio", mcps)
            self.assertEqual(mcps["custom-stdio"].command, f"{plug_root}/bin/run.sh")

            # Custom plugin hook substituted; prompt hook logged as UnmappedItem
            pre_hooks = [h for h in spec.hooks if h.event == "PreToolUse"]
            self.assertEqual(len(pre_hooks), 1)
            self.assertEqual(
                pre_hooks[0].command, f"python3 {plug_root}/hooks/check.py"
            )
            self.assertEqual(pre_hooks[0].timeout, 12)
            unmapped_items = {(u.category, u.item) for u in spec.unmapped}
            self.assertIn(("hooks", "PreToolUse.type=prompt"), unmapped_items)

    def test_quoted_bash_rules_and_mcp_arg_url_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "proj"
            project_dir.mkdir()
            claude_home = root / ".claude"
            claude_home.mkdir()

            _write_json(
                project_dir / ".claude" / "settings.json",
                {
                    "permissions": {
                        "allow": [
                            'Bash(git commit -m "hello world":*)',
                            'Bash(echo "unbalanced:*)',
                        ],
                        "deny": [
                            'Bash(rm -rf "/tmp/my dir":*)',
                        ],
                    }
                },
            )
            _write_json(
                project_dir / ".mcp.json",
                {
                    "mcpServers": {
                        "leaky-stdio": {
                            "command": "node",
                            "args": [
                                "server.js",
                                "--api-key=sk-abc1234567890",
                                "--token",
                                "ghp_abc1234567890",
                                "--keep=${EXISTING_ENV_VAR}",
                                "--normal",
                                "ok-val",
                            ],
                        },
                        "leaky-http": {
                            "type": "http",
                            "url": "https://api.example.com/mcp?mode=v1&k=sk-abc1234567890xyz",
                        },
                    }
                },
            )

            spec = extract_claude(
                ExtractRequest(
                    vendor="claude",
                    project_dir=project_dir,
                    include_user=(),
                    claude_home=claude_home,
                )
            )

            # 1. RuleSpec.match must preserve shell quoting for spaced/quoted args
            import shlex

            allow_rules = [r for r in spec.rules if r.decision == "allow"]
            commit_rule = next(r for r in allow_rules if r.pattern[:2] == ["git", "commit"])
            self.assertEqual(commit_rule.pattern, ["git", "commit", "-m", "hello world"])
            self.assertEqual(commit_rule.match, [shlex.join(commit_rule.pattern)])
            self.assertEqual(shlex.split(commit_rule.match[0]), commit_rule.pattern)

            unbal_rule = next(r for r in allow_rules if r.pattern[0] == "echo")
            self.assertEqual(unbal_rule.match, [shlex.join(unbal_rule.pattern)])
            self.assertEqual(shlex.split(unbal_rule.match[0]), unbal_rule.pattern)

            deny_rule = next(r for r in spec.rules if r.decision == "forbidden")
            self.assertEqual(deny_rule.pattern, ["rm", "-rf", "/tmp/my dir"])
            self.assertEqual(deny_rule.match, [shlex.join(deny_rule.pattern)])

            # 2. MCP args & innocuous-key URL query secrets must be redacted
            mcps = {m.name: m for m in spec.mcp_servers}
            stdio = mcps["leaky-stdio"]
            self.assertEqual(
                stdio.args,
                [
                    "server.js",
                    "--api-key=${API_KEY}",
                    "--token",
                    "${TOKEN}",
                    "--keep=${EXISTING_ENV_VAR}",
                    "--normal",
                    "ok-val",
                ],
            )
            self.assertIn("API_KEY", stdio.env_vars)
            self.assertIn("TOKEN", stdio.env_vars)
            self.assertIn("EXISTING_ENV_VAR", stdio.env_vars)

            http = mcps["leaky-http"]
            self.assertEqual(http.url, "https://api.example.com/mcp?mode=v1")

            serialized = repr(spec)
            for secret in (
                "sk-abc1234567890",
                "ghp_abc1234567890",
                "sk-abc1234567890xyz",
            ):
                self.assertNotIn(secret, serialized)

            unmapped_items = {(u.category, u.item) for u in spec.unmapped}
            self.assertIn(("mcp", "leaky-stdio.args.--api-key"), unmapped_items)
            self.assertIn(("mcp", "leaky-stdio.args.--token"), unmapped_items)
            self.assertIn(("mcp", "leaky-http.url.query"), unmapped_items)

    def test_missing_and_malformed_files_handled_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_home = root / ".claude"
            claude_home.mkdir()
            _write_text(claude_home / "settings.json", "{not valid json!!!")
            _write_text(root / ".claude.json", "[]")

            req = ExtractRequest(
                vendor="claude",
                project_dir=root / "nonexistent-project",
                include_user=("instructions", "permissions", "mcp"),
                claude_home=claude_home,
            )
            spec = extract_claude(req)
            self.assertEqual(spec.instructions, [])
            self.assertEqual(spec.rules, [])
            self.assertEqual(spec.mcp_servers, [])


if __name__ == "__main__":
    unittest.main()
