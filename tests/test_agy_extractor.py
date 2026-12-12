"""Unit tests for the Antigravity (AGY / Gemini CLI) harness extractor.

100% sandbox-safe: uses synthetic temporary fixtures under ``/tmp`` with zero
dependency on real ``~/.gemini`` or ``~/.agents`` directories.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from codex_harness.extractors.agy import (
    VALID_CODEX_EFFORTS,
    VALID_CODEX_MODELS,
    extract_agy,
)
from codex_harness.models import ExtractRequest


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_json(path: Path, data: object) -> Path:
    return _write(path, json.dumps(data, indent=2))


class TestAgyExtractor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_extractor_test_")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.gemini_home = self.home / ".gemini"
        self.agents_home = self.home / ".agents"
        self.project_dir = self.root / "project_alpha"
        self.other_project = self.root / "project_other"
        self.gemini_home.mkdir(parents=True, exist_ok=True)
        self.agents_home.mkdir(parents=True, exist_ok=True)
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.other_project.mkdir(parents=True, exist_ok=True)
        self._chmod_cleanup: list[Path] = []

    def tearDown(self) -> None:
        for p in self._chmod_cleanup:
            try:
                p.chmod(stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        self._tmp.cleanup()

    def _populate_user_fixture(self) -> None:
        # 1. Instructions: rules with frontmatter, AGENTS.md, GEMINI.md, plugin rule
        _write(
            self.gemini_home / "config" / "rules" / "caveman.md",
            "---\ntrigger: always_on\nname: Caveman Voice\n---\nTerse smart caveman voice.\n",
        )
        _write(
            self.gemini_home / "config" / "rules" / "concise.md",
            "Be concise and direct.\n",
        )
        _write(
            self.gemini_home / "config" / "rules" / "scoped-only.md",
            "---\ntrigger: glob\nglobs: '*.sql'\n---\nOnly for SQL files.\n",
        )
        _write(
            self.gemini_home / "AGENTS.md",
            "## Gemini Added Memories\n- Always open tickets in ENG.\n",
        )
        _write(
            self.gemini_home / "GEMINI.md",
            "Global Gemini instruction.\n",
        )
        _write(
            self.gemini_home
            / "config"
            / "plugins"
            / "google-cloud-developer"
            / "rules"
            / "google-cloud-discovery.md",
            "---\ntrigger: always_on\n---\nRoute GCP tasks to bundled skills.\n",
        )

        # 2. Skills across .gemini/skills, .agents/skills, plugins, extensions
        _write(
            self.gemini_home / "skills" / "caveman" / "SKILL.md",
            "---\nname: caveman\ndescription: User caveman override\n---\nUser caveman skill.\n",
        )
        _write(
            self.gemini_home / "skills" / "sample-troubleshooter" / "SKILL.md",
            "---\nname: sample-troubleshooter\ndescription: Custom RCA\n---\nRCA steps.\n",
        )
        # Invalid skill dir without SKILL.md should be ignored
        (self.gemini_home / "skills" / "empty-dir").mkdir(parents=True)

        _write(
            self.agents_home / "skills" / "find-skills" / "SKILL.md",
            "---\nname: find-skills\ndescription: Discover skills\n---\nFind skills.\n",
        )

        # Plugin google-cloud-developer (with MCP + skill)
        gcp_plugin = self.gemini_home / "config" / "plugins" / "google-cloud-developer"
        _write_json(
            gcp_plugin / "plugin.json",
            {
                "name": "google-cloud-developer",
                "version": "1.1.13",
                "mcpServers": {
                    "developer-knowledge": {
                        "type": "streamable-http",
                        "url": "https://developerknowledge.googleapis.com/mcp",
                        "headers": {
                            "X-Goog-Api-Key": "${DEVELOPERKNOWLEDGE_API_KEY}"
                        },
                    }
                },
            },
        )
        _write(
            gcp_plugin / "skills" / "gcloud" / "SKILL.md",
            "---\nname: gcloud\ndescription: GCP CLI\n---\nUse gcloud.\n",
        )

        # Plugin superpowers v7.0.1 (newer than extension v5.0.7!)
        sp_plugin = self.gemini_home / "config" / "plugins" / "superpowers"
        _write_json(
            sp_plugin / "plugin.json",
            {"name": "superpowers", "version": "7.0.1"},
        )
        _write(
            sp_plugin / "skills" / "brainstorming" / "SKILL.md",
            "---\nname: brainstorming\ndescription: Plugin v7 brainstorming\n---\nV7.\n",
        )
        _write(
            sp_plugin / "agents" / "code-reviewer.md",
            "---\nname: code-reviewer\ndescription: Reviews code\nmodel: gemini-2.5-pro\nreadonly: true\nisolation: worktree\n---\nReview carefully.\n",
        )

        # Extensions & enablement
        ext_root = self.gemini_home / "extensions"
        _write_json(
            ext_root / "extension-enablement.json",
            {
                "caveman": {"overrides": [f"{self.root}/*"]},
                "superpowers": {"overrides": [f"{self.root}/*"]},
                "atlassian-rovo-mcp-server": {"overrides": [f"{self.root}/*"]},
                "gemini-cli-security": {"overrides": [f"{self.root}/*"]},
                "sample-ext": {"overrides": [f"{self.root}/*"]},
                "ralph": {"overrides": [f"{self.root}/*"]},
                "disabled-ext": {"overrides": [f"!{self.root}/*"]},
            },
        )

        # Extension: caveman (skill should lose to user ~/.gemini/skills/caveman)
        _write_json(
            ext_root / "caveman" / "gemini-extension.json",
            {"name": "caveman", "version": "1.8.2"},
        )
        _write(
            ext_root / "caveman" / "skills" / "caveman" / "SKILL.md",
            "---\nname: caveman\ndescription: Ext caveman\n---\nExt caveman.\n",
        )
        _write(
            ext_root / "caveman" / "skills" / "caveman-commit" / "SKILL.md",
            "---\nname: caveman-commit\ndescription: Terse commits\n---\nCommits.\n",
        )
        _write(
            ext_root / "caveman" / "agents" / "cavecrew-builder.md",
            "---\nname: cavecrew-builder\ndescription: Surgical edit\nmodel: gemini-2.5-flash\ndisallowedTools: [run_shell_command]\nsandbox_mode: read-only\n---\nEdit 1-2 files only.\n",
        )

        # Extension: superpowers v5.0.7 (skill brainstorming should lose to plugin v7.0.1)
        _write_json(
            ext_root / "superpowers" / "gemini-extension.json",
            {"name": "superpowers", "version": "5.0.7"},
        )
        _write(
            ext_root / "superpowers" / "skills" / "brainstorming" / "SKILL.md",
            "---\nname: brainstorming\ndescription: Ext v5 brainstorming\n---\nV5.\n",
        )

        # Extension: sample-ext (extension-root SKILL.md + stdio MCP with env placeholders)
        _write_json(
            ext_root / "sample-ext" / "gemini-extension.json",
            {
                "name": "sample-ext",
                "version": "0.1.0",
                "mcpServers": {
                    "serena": {
                        "command": "serena",
                        "args": ["start-mcp-server", "--project", "/code"],
                    },
                    "atlassian": {
                        "command": "mcp-atlassian",
                        "env": {
                            "JIRA_URL": "${JIRA_URL}",
                            "JIRA_API_TOKEN": "${JIRA_API_TOKEN}",
                        },
                    },
                },
            },
        )
        _write(
            ext_root / "sample-ext" / "SKILL.md",
            "---\nname: sample-ext\ndescription: Tier-1 support\n---\nSupport workflow.\n",
        )

        # Extension: atlassian-rovo-mcp-server (HTTP MCP matched by policy allowlist)
        _write_json(
            ext_root / "atlassian-rovo-mcp-server" / "gemini-extension.json",
            {
                "name": "atlassian-rovo-mcp-server",
                "version": "1.0.0",
                "mcpServers": {
                    "atlassian-rovo-mcp-server": {
                        "httpUrl": "https://mcp.atlassian.com/v1/mcp"
                    }
                },
            },
        )

        # Extension: gemini-cli-security (uses ${extensionPath})
        _write_json(
            ext_root / "gemini-cli-security" / "gemini-extension.json",
            {
                "name": "gemini-cli-security",
                "version": "0.4.0",
                "mcpServers": {
                    "securityServer": {
                        "command": "node",
                        "args": ["${extensionPath}/mcp-server/dist/index.js"],
                        "cwd": "${extensionPath}",
                    }
                },
            },
        )

        # Extension: ralph (Gemini-only AfterAgent hook)
        _write_json(
            ext_root / "ralph" / "gemini-extension.json",
            {"name": "ralph", "version": "1.0.1"},
        )
        _write_json(
            ext_root / "ralph" / "hooks" / "hooks.json",
            {
                "hooks": {
                    "AfterAgent": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "${extensionPath}/hooks/stop-hook.sh",
                                }
                            ],
                        }
                    ]
                }
            },
        )

        # Disabled extension (must be ignored!)
        _write_json(
            ext_root / "disabled-ext" / "gemini-extension.json",
            {
                "name": "disabled-ext",
                "version": "1.0.0",
                "mcpServers": {
                    "should-not-appear": {"command": "nope"}
                },
            },
        )
        _write(
            ext_root / "disabled-ext" / "skills" / "hidden-skill" / "SKILL.md",
            "---\nname: hidden-skill\n---\nHidden.\n",
        )

        # User-level custom agent
        _write(
            self.gemini_home / "agents" / "fast-helper.md",
            "---\nname: fast-helper\ndescription: Fast helper\nmodel: gemini-2.5-flash-lite\neffort: low\n---\nBe fast.\n",
        )

        # Policies TOML
        _write(
            self.gemini_home / "policies" / "main.toml",
            """
[[rule]]
toolName = "run_shell_command"
commandPrefix = ["cat", "ls", "git status", "git diff"]
decision = "allow"
priority = 100

[[rule]]
toolName = "run_shell_command"
commandPrefix = ["git push --force", "git *--no-verify*"]
decision = "deny"
description = "Block force push and hook bypass"
priority = 200

[[rule]]
mcpName = "atlassian-rovo-mcp-server"
toolName = ["getJiraIssue", "searchJiraIssuesUsingJql", "getConfluencePage"]
decision = "allow"
priority = 500

[[rule]]
mcpName = "observability"
decision = "allow"
priority = 500
""",
        )

        # User settings.json (UI theme + footer items)
        _write_json(
            self.gemini_home / "settings.json",
            {
                "ui": {
                    "theme": "ANSI",
                    "footer": {
                        "hideContextPercentage": False,
                        "items": [
                            "model",
                            "context",
                            "tokens",
                            "cwd",
                            "sandbox",
                            "vim",
                        ],
                    },
                }
            },
        )

        # trusted_hooks.json for both project_dir and other_project
        _write_json(
            self.gemini_home / "trusted_hooks.json",
            {
                str(self.project_dir): [
                    "validate-mermaid:./.gemini/hooks/validate-mermaid.sh --gemini-hook"
                ],
                str(self.other_project): [
                    "other-hook:./.gemini/hooks/other.sh"
                ],
            },
        )

    def _populate_project_fixture(self) -> None:
        _write(self.project_dir / "AGENTS.md", "Project AGENTS guidance.\n")
        _write(self.project_dir / "GEMINI.md", "Project GEMINI guidance.\n")
        _write(self.project_dir / "CONTEXT.md", "Project CONTEXT guidance.\n")
        _write(
            self.project_dir / ".gemini" / "GEMINI.md",
            "Project nested .gemini/GEMINI.md guidance.\n",
        )
        _write(
            self.project_dir / ".gemini" / "rules" / "style.md",
            "---\ntrigger: always_on\nname: Project Style\n---\nUse strict typing.\n",
        )
        _write(
            self.project_dir / ".gemini" / "rules" / "manual-only.md",
            "---\ntrigger: manual\n---\nManual rule.\n",
        )

        # Project skills (collision test: .gemini/skills overrides .agents/skills AND user skill!)
        _write(
            self.project_dir / ".agents" / "skills" / "shared-skill" / "SKILL.md",
            "---\nname: shared-skill\n---\nFrom .agents/skills.\n",
        )
        _write(
            self.project_dir / ".gemini" / "skills" / "shared-skill" / "SKILL.md",
            "---\nname: shared-skill\n---\nFrom .gemini/skills.\n",
        )
        _write(
            self.project_dir / ".gemini" / "skills" / "caveman" / "SKILL.md",
            "---\nname: caveman\n---\nProject caveman override.\n",
        )

        # Project agents (also overrides user code-reviewer on merge)
        _write(
            self.project_dir / ".gemini" / "agents" / "code-reviewer.md",
            "---\nname: code-reviewer\ndescription: Project reviewer\nmodel: gpt-6.2-astra\neffort: xhigh\n---\nProject-specific review rules.\n",
        )
        _write(
            self.project_dir / ".agents" / "agents" / "worker.md",
            "---\nname: worker\ndescription: Project worker\n---\nExecute tasks.\n",
        )

        # Project policies
        _write(
            self.project_dir / ".gemini" / "policies" / "repo.toml",
            """
[[rule]]
toolName = "run_shell_command"
commandPrefix = ["pytest", "ruff check"]
decision = "allow"
""",
        )

        # Project settings.json (MCP + hooks + UI)
        _write_json(
            self.project_dir / ".gemini" / "settings.json",
            {
                "mcpServers": {
                    "repo-mcp": {
                        "command": "python3",
                        "args": ["${workspacePath}/scripts/mcp.py"],
                    },
                    "serena": {
                        "command": "serena",
                        "args": ["start-mcp-server", "--project", "repo-override"],
                    },
                },
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "./.gemini/hooks/pre-bash.sh",
                                    "timeout": 10,
                                    "statusMessage": "Project pre-bash check",
                                }
                            ],
                        }
                    ]
                },
                "ui": {
                    "theme": "dark",
                    "footer": {"items": ["model", "cwd"]},
                },
            },
        )

        # Project .gemini/mcp_config.json
        _write_json(
            self.project_dir / ".gemini" / "mcp_config.json",
            {
                "mcpServers": {
                    "docs-http": {
                        "url": "https://docs.internal.example/mcp",
                        "headers": {
                            "Authorization": "Bearer ${DOCS_BEARER_TOKEN}"
                        },
                    }
                }
            },
        )

    # ------------------------------------------------------------------
    # Test 1: User-only extraction
    # ------------------------------------------------------------------

    def test_user_only_extraction(self) -> None:
        self._populate_user_fixture()
        req = ExtractRequest(
            vendor="agy",
            project_dir=None,
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        # Instructions: caveman (frontmatter stripped), concise, AGENTS.md, GEMINI.md, plugin rule
        titles = [b.title for b in spec.instructions]
        self.assertIn("Caveman Voice", titles)
        self.assertIn("AGY Global AGENTS.md", titles)
        self.assertIn("AGY Global GEMINI.md", titles)
        self.assertTrue(any("google-cloud-developer" in t for t in titles))
        caveman_block = next(b for b in spec.instructions if b.title == "Caveman Voice")
        self.assertEqual(caveman_block.content, "Terse smart caveman voice.")
        self.assertNotIn("trigger:", caveman_block.content)
        # Restrictive trigger rule excluded and logged as unmapped
        self.assertFalse(any("Only for SQL files" in b.content for b in spec.instructions))
        self.assertTrue(
            any(
                u.category == "instructions" and "scoped-only.md" in u.item
                for u in spec.unmapped
            )
        )

        # Skills: all 4 sources + deduplication + disabled ext skipped
        skills_by_name = {s.name: s for s in spec.skills}
        self.assertIn("caveman", skills_by_name)
        self.assertIn("sample-troubleshooter", skills_by_name)
        self.assertIn("find-skills", skills_by_name)
        self.assertIn("gcloud", skills_by_name)
        self.assertIn("brainstorming", skills_by_name)
        self.assertIn("caveman-commit", skills_by_name)
        self.assertIn("sample-ext", skills_by_name)
        self.assertNotIn("hidden-skill", skills_by_name)
        self.assertNotIn("empty-dir", skills_by_name)

        # Precedence checks: user caveman beats extension caveman; plugin superpowers v7 beats ext v5
        self.assertEqual(
            skills_by_name["caveman"].source_path,
            self.gemini_home / "skills" / "caveman",
        )
        self.assertEqual(
            skills_by_name["brainstorming"].source_path,
            self.gemini_home / "config" / "plugins" / "superpowers" / "skills" / "brainstorming",
        )
        # Extension-root SKILL.md (sample-ext)
        self.assertEqual(
            skills_by_name["sample-ext"].source_path,
            self.gemini_home / "extensions" / "sample-ext",
        )

        # Agents: valid Codex 0.174.0 models/efforts, tool restrictions, unmapped sandbox/isolation
        agents_by_name = {a.name: a for a in spec.agents}
        self.assertEqual(
            set(agents_by_name.keys()),
            {"code-reviewer", "cavecrew-builder", "fast-helper"},
        )
        for a in agents_by_name.values():
            self.assertIn(a.model, VALID_CODEX_MODELS)
            self.assertIn(a.reasoning_effort, VALID_CODEX_EFFORTS)
        self.assertEqual(agents_by_name["code-reviewer"].model, "gpt-6.2-astra")
        self.assertEqual(agents_by_name["cavecrew-builder"].model, "gpt-6.2-sol")
        self.assertEqual(agents_by_name["cavecrew-builder"].features.get("shell_tool"), False)
        self.assertEqual(agents_by_name["fast-helper"].model, "gpt-6-luna")
        self.assertEqual(agents_by_name["fast-helper"].reasoning_effort, "low")
        self.assertTrue(
            any(u.category == "agents" and "isolation" in u.item for u in spec.unmapped)
        )
        self.assertTrue(
            any(u.category == "agents" and "sandbox_mode" in u.item for u in spec.unmapped)
        )

        # Permissions: allow + deny RuleSpec + wildcard BashGuardRule + MCP allowlist
        allow_patterns = [r.pattern for r in spec.rules if r.decision == "allow"]
        deny_patterns = [r.pattern for r in spec.rules if r.decision == "forbidden"]
        self.assertIn(["cat"], allow_patterns)
        self.assertIn(["git", "status"], allow_patterns)
        self.assertIn(["git", "push", "--force"], deny_patterns)
        self.assertTrue(any(g.pattern == "git *--no-verify*" for g in spec.bash_guards))

        # MCP servers: plugin HTTP + extension HTTP/stdio + ${extensionPath} + attached policy allowlist
        mcps = {m.name: m for m in spec.mcp_servers}
        self.assertNotIn("should-not-appear", mcps)
        self.assertEqual(mcps["developer-knowledge"].transport, "http")
        self.assertEqual(
            mcps["developer-knowledge"].env_http_headers,
            {"X-Goog-Api-Key": "DEVELOPERKNOWLEDGE_API_KEY"},
        )
        self.assertEqual(
            mcps["atlassian-rovo-mcp-server"].enabled_tools,
            ["getJiraIssue", "searchJiraIssuesUsingJql", "getConfluencePage"],
        )
        sec_srv = mcps["securityServer"]
        expected_ext = str(self.gemini_home / "extensions" / "gemini-cli-security")
        self.assertEqual(sec_srv.args, [f"{expected_ext}/mcp-server/dist/index.js"])
        self.assertEqual(sec_srv.cwd, expected_ext)
        self.assertEqual(mcps["atlassian"].env_vars, ["JIRA_URL", "JIRA_API_TOKEN"])

        # Hooks: builtin caveman + superpowers; ralph AfterAgent -> UnmappedItem; no trusted_hooks leaked
        builtins = {h.builtin_script for h in spec.hooks if h.builtin_script}
        self.assertEqual(
            builtins,
            {
                "caveman-activate.py",
                "caveman-mode-tracker.py",
                "superpowers-bootstrap.py",
            },
        )
        self.assertFalse(any("validate-mermaid" in h.command for h in spec.hooks))
        self.assertFalse(any("other.sh" in h.command for h in spec.hooks))
        self.assertTrue(
            any(
                u.category == "hooks" and "AfterAgent" in u.item
                for u in spec.unmapped
            )
        )

        # Statusline: ANSI -> ansi, footer items mapped, vim -> UnmappedItem
        self.assertEqual(spec.tui.theme, "ansi")
        self.assertEqual(
            spec.tui.status_line,
            [
                "model-with-reasoning",
                "context-used",
                "context-remaining",
                "used-tokens",
                "current-dir",
                "permissions",
            ],
        )
        self.assertTrue(
            any(
                u.category == "statusline" and u.item == "vim"
                for u in spec.unmapped
            )
        )

    # ------------------------------------------------------------------
    # Test 2: Project-only extraction
    # ------------------------------------------------------------------

    def test_project_only_extraction(self) -> None:
        self._populate_user_fixture()
        self._populate_project_fixture()

        req = ExtractRequest(
            vendor="agy",
            project_dir=self.project_dir,
            include_user=(),
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        # Only project instructions present (zero user instructions)
        self.assertTrue(all(b.scope == "project" for b in spec.instructions))
        titles = {b.title for b in spec.instructions}
        self.assertEqual(
            titles,
            {
                "Project AGENTS.md",
                "Project GEMINI.md",
                "Project CONTEXT.md",
                "Project .gemini/GEMINI.md",
                "Project Style",
            },
        )

        # Project skills only; .gemini/skills overrides .agents/skills on shared-skill
        skills_by_name = {s.name: s for s in spec.skills}
        self.assertEqual(set(skills_by_name.keys()), {"shared-skill", "caveman"})
        self.assertEqual(
            skills_by_name["shared-skill"].source_path,
            self.project_dir / ".gemini" / "skills" / "shared-skill",
        )
        self.assertNotIn("find-skills", skills_by_name)

        # Project agents only
        agents_by_name = {a.name: a for a in spec.agents}
        self.assertEqual(set(agents_by_name.keys()), {"code-reviewer", "worker"})
        self.assertEqual(agents_by_name["code-reviewer"].reasoning_effort, "xhigh")

        # Project policies only
        patterns = [r.pattern for r in spec.rules]
        self.assertIn(["pytest"], patterns)
        self.assertIn(["ruff", "check"], patterns)
        self.assertNotIn(["cat"], patterns)

        # Project hooks + matching trusted_hooks.json ONLY (not other_project, not user builtins)
        cmds = {h.command for h in spec.hooks}
        self.assertIn("./.gemini/hooks/pre-bash.sh", cmds)
        self.assertIn(
            "./.gemini/hooks/validate-mermaid.sh --gemini-hook", cmds
        )
        self.assertFalse(any("other.sh" in c for c in cmds))
        self.assertFalse(any(h.builtin_script for h in spec.hooks))

        # Project MCP only (settings.json + mcp_config.json)
        mcps = {m.name: m for m in spec.mcp_servers}
        self.assertEqual(set(mcps.keys()), {"repo-mcp", "serena", "docs-http"})
        self.assertEqual(
            mcps["repo-mcp"].args,
            [f"{self.project_dir}/scripts/mcp.py"],
        )
        self.assertEqual(mcps["docs-http"].bearer_token_env_var, "DOCS_BEARER_TOKEN")

        # Project statusline only
        self.assertEqual(spec.tui.theme, "dark")
        self.assertEqual(
            spec.tui.status_line, ["model-with-reasoning", "current-dir"]
        )

    # ------------------------------------------------------------------
    # Test 3: Project + selective --include-user & collision precedence
    # ------------------------------------------------------------------

    def test_project_with_selective_include_user(self) -> None:
        self._populate_user_fixture()
        self._populate_project_fixture()

        req = ExtractRequest(
            vendor="agy",
            project_dir=self.project_dir,
            include_user=("instructions", "permissions"),
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        # User instructions included AND ordered before project instructions
        scopes = [b.scope for b in spec.instructions]
        self.assertIn("user", scopes)
        self.assertIn("project", scopes)
        first_project_idx = scopes.index("project")
        self.assertTrue(all(s == "user" for s in scopes[:first_project_idx]))
        self.assertTrue(all(s == "project" for s in scopes[first_project_idx:]))

        # User permissions included alongside project permissions
        patterns = [r.pattern for r in spec.rules]
        self.assertIn(["cat"], patterns)
        self.assertIn(["pytest"], patterns)

        # Unrequested user parts MUST NOT be included
        skill_names = {s.name for s in spec.skills}
        self.assertNotIn("find-skills", skill_names)
        self.assertNotIn("sample-troubleshooter", skill_names)
        self.assertNotIn("sample-ext", skill_names)

        agent_names = {a.name for a in spec.agents}
        self.assertEqual(agent_names, {"code-reviewer", "worker"})
        self.assertNotIn("fast-helper", agent_names)

        self.assertFalse(any(h.builtin_script for h in spec.hooks))

        mcp_names = {m.name for m in spec.mcp_servers}
        self.assertEqual(mcp_names, {"repo-mcp", "serena", "docs-http"})
        self.assertNotIn("developer-knowledge", mcp_names)

        # Statusline comes only from project (not user's used-tokens/permissions)
        self.assertEqual(spec.tui.theme, "dark")
        self.assertEqual(
            spec.tui.status_line, ["model-with-reasoning", "current-dir"]
        )

    def test_project_overrides_user_on_collisions(self) -> None:
        self._populate_user_fixture()
        self._populate_project_fixture()

        req = ExtractRequest(
            vendor="agy",
            project_dir=self.project_dir,
            include_user=("skills", "agents", "mcp"),
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        skills = {s.name: s for s in spec.skills}
        self.assertEqual(skills["caveman"].scope, "project")
        self.assertEqual(
            skills["caveman"].source_path,
            self.project_dir / ".gemini" / "skills" / "caveman",
        )
        self.assertIn("find-skills", skills)

        agents = {a.name: a for a in spec.agents}
        self.assertEqual(agents["code-reviewer"].scope, "project")
        self.assertEqual(agents["code-reviewer"].description, "Project reviewer")
        self.assertIn("fast-helper", agents)

        mcps = {m.name: m for m in spec.mcp_servers}
        self.assertEqual(mcps["serena"].scope, "project")
        self.assertIn("repo-override", mcps["serena"].args)
        self.assertIn("developer-knowledge", mcps)

    # ------------------------------------------------------------------
    # Test 4: Secret safety & unreadable file resilience
    # ------------------------------------------------------------------

    def test_secret_safety_never_reads_env_or_copies_literals(self) -> None:
        literal_secrets = [
            "ENV_FILE_SECRET_NEVER_READ_999",
            "sk-literal-bearer-secret-abc123",
            "literal-header-api-key-xyz789",
            "literal-env-jira-token-456",
            "literal-cli-arg-secret-777",
            "literal-two-token-secret-888",
            "literal-url-pass-555",
            "literal-query-key-333",
        ]

        # ~/.gemini/.env must NEVER be read
        _write(
            self.gemini_home / ".env",
            f"TOP_SECRET={literal_secrets[0]}\n",
        )

        # Extension with mix of safe ${ENV_VAR} and unsafe literal secrets
        ext_dir = self.gemini_home / "extensions" / "secret-test"
        _write_json(
            ext_dir / "gemini-extension.json",
            {
                "name": "secret-test",
                "version": "1.0.0",
                "mcpServers": {
                    "safe-http": {
                        "url": "https://api.example.com/mcp",
                        "headers": {
                            "X-Api-Key": "${SAFE_API_KEY}",
                            "Authorization": "Bearer ${SAFE_BEARER_TOKEN}",
                        },
                    },
                    "unsafe-http": {
                        "url": f"https://user:{literal_secrets[6]}@api.example.com/mcp?api_key={literal_secrets[7]}&mode=ro",
                        "headers": {
                            "Authorization": f"Bearer {literal_secrets[1]}",
                            "X-Custom-Key": literal_secrets[2],
                        },
                    },
                    "unsafe-stdio": {
                        "command": "my-mcp",
                        "args": [
                            f"--api-key={literal_secrets[4]}",
                            "--secret-token",
                            literal_secrets[5],
                            "--verbose",
                        ],
                        "env": {
                            "SAFE_ENV": "${SAFE_ENV}",
                            "JIRA_API_TOKEN": literal_secrets[3],
                        },
                    },
                },
            },
        )

        req = ExtractRequest(
            vendor="agy",
            project_dir=None,
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        # Ensure ZERO literal secrets appear anywhere in the entire HarnessSpec
        serialized = repr(spec)
        for secret in literal_secrets:
            self.assertNotIn(
                secret, serialized, f"Literal secret leaked into spec: {secret}"
            )

        mcps = {m.name: m for m in spec.mcp_servers}
        self.assertEqual(
            mcps["safe-http"].env_http_headers, {"X-Api-Key": "SAFE_API_KEY"}
        )
        self.assertEqual(
            mcps["safe-http"].bearer_token_env_var, "SAFE_BEARER_TOKEN"
        )

        self.assertEqual(mcps["unsafe-http"].env_http_headers, {})
        self.assertIsNone(mcps["unsafe-http"].bearer_token_env_var)
        self.assertEqual(
            mcps["unsafe-http"].url, "https://api.example.com/mcp?mode=ro"
        )

        self.assertIn("SAFE_ENV", mcps["unsafe-stdio"].env_vars)
        self.assertIn("JIRA_API_TOKEN", mcps["unsafe-stdio"].env_vars)
        self.assertIn("API_KEY", mcps["unsafe-stdio"].env_vars)
        self.assertIn("SECRET_TOKEN", mcps["unsafe-stdio"].env_vars)
        self.assertIn("--verbose", mcps["unsafe-stdio"].args)

    def test_gracefully_skips_unreadable_and_malformed_files(self) -> None:
        # Malformed JSON and TOML
        _write(self.gemini_home / "settings.json", "{not valid json")
        _write(self.gemini_home / "policies" / "broken.toml", "[[rule\nbroken")
        # Valid rule alongside unreadable rule
        _write(
            self.gemini_home / "config" / "rules" / "good.md",
            "Good rule body.\n",
        )
        locked = _write(
            self.gemini_home / "config" / "rules" / "locked.md",
            "Unreadable rule.\n",
        )
        if os.geteuid() != 0:
            locked.chmod(0)
            self._chmod_cleanup.append(locked)

        # Extension without extension-enablement.json -> still discovered
        _write(
            self.gemini_home / "extensions" / "fallback-ext" / "SKILL.md",
            "---\nname: fallback-ext\n---\nFallback skill.\n",
        )

        req = ExtractRequest(
            vendor="agy",
            project_dir=None,
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        self.assertTrue(any("Good rule body." in b.content for b in spec.instructions))
        self.assertTrue(any(s.name == "fallback-ext" for s in spec.skills))

    def test_command_regex_and_quoted_or_unbalanced_prefixes(self) -> None:
        _write(
            self.gemini_home / "policies" / "edge.toml",
            r'''
[[rule]]
toolName = "run_shell_command"
commandPrefix = ['git commit -m "hello world"', 'echo "unbalanced']
decision = "deny"
description = "Quoted and unbalanced command prefixes"

[[rule]]
toolName = "run_shell_command"
commandPrefix = ["git *--no-verify*"]
decision = "deny"
description = "Glob deny rule"

[[rule]]
toolName = "run_shell_command"
commandRegex = "^rm\\s+-rf\\s+/"
decision = "deny"
description = "Regex deny rule"
''',
        )

        req = ExtractRequest(
            vendor="agy",
            project_dir=None,
            gemini_home=self.gemini_home,
            agents_home=self.agents_home,
        )
        spec = extract_agy(req)

        # Quoted and unbalanced prefixes produce shell-escaped match examples
        rules_by_pat = {tuple(r.pattern): r for r in spec.rules}
        self.assertIn(("git", "commit", "-m", "hello world"), rules_by_pat)
        self.assertEqual(
            rules_by_pat[("git", "commit", "-m", "hello world")].match,
            ["git commit -m 'hello world'"],
        )
        self.assertIn(("echo", '"unbalanced'), rules_by_pat)
        self.assertEqual(
            rules_by_pat[("echo", '"unbalanced')].match,
            ["echo '\"unbalanced'"],
        )

        # Glob guard has is_regex=False; commandRegex guard has is_regex=True
        guards_by_pat = {g.pattern: g for g in spec.bash_guards}
        self.assertIn("git *--no-verify*", guards_by_pat)
        self.assertFalse(guards_by_pat["git *--no-verify*"].is_regex)
        self.assertIn(r"^rm\s+-rf\s+/", guards_by_pat)
        self.assertTrue(guards_by_pat[r"^rm\s+-rf\s+/"].is_regex)


if __name__ == "__main__":
    unittest.main()
