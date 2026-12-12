"""Unit and integration tests for AGY harness emitter, agy-harness CLI, and snapshots.

100% sandbox-safe: uses temporary fixtures under ``/tmp`` and overrides
``AGY_HARNESS_HOME`` / ``AGY_HARNESS_USER_HOME``; never touches real ``~/.gemini``
or ``~/.codex``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from codex_harness.agy_emitter import emit_agy_harness
from codex_harness.extractors.agy import _parse_frontmatter
from codex_harness.models import (
    AgentSpec,
    BashGuardRule,
    HarnessSpec,
    HookSpec,
    InstructionBlock,
    McpServerSpec,
    RuleSpec,
    SkillRef,
    TuiSpec,
)

AGY_BIN = REPO_ROOT / "bin" / "agy-harness"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_json(path: Path, data: object) -> Path:
    return _write(path, json.dumps(data, indent=2))


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Test User"],
        check=True,
    )
    _write(repo_dir / "README.md", "# Demo Repo\n")
    _write(repo_dir / "AGENTS.md", "# Existing Repo Agents\nDo not clobber.\n")
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-q", "-m", "initial"],
        check=True,
    )


class TestAgyEmitterAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_harness_test_")
        self.root = Path(self._tmp.name)
        self.bundle_home = self.root / "bundle_home"
        self.bundle_home.mkdir(parents=True, exist_ok=True)
        self.user_gemini = self.root / "user_gemini"
        self.user_gemini.mkdir(parents=True, exist_ok=True)

        self.fake_home = self.root / "fake_home"
        self.claude_home = self.fake_home / ".claude"
        self.gemini_home = self.fake_home / ".gemini"
        self.agents_home = self.fake_home / ".agents"
        self.project_dir = self.root / "claude_project"
        for d in (
            self.claude_home,
            self.gemini_home,
            self.agents_home,
            self.project_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self._populate_claude_user_fixture()
        self._populate_claude_project_fixture()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(
        self,
        *cli_args: str,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["AGY_HARNESS_HOME"] = str(self.bundle_home)
        env["AGY_HARNESS_USER_HOME"] = str(self.user_gemini)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(AGY_BIN), *cli_args],
            cwd=str(cwd or self.root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _populate_claude_user_fixture(self) -> None:
        _write(
            self.claude_home / "CLAUDE.md",
            "User global rule: always keep answers crisp and verified.\n",
        )
        _write(
            self.claude_home / "skills" / "user-skill" / "SKILL.md",
            "---\nname: user-skill\ndescription: User skill for testing\n---\nRun user checklist.\n",
        )
        _write(
            self.claude_home / "agents" / "user-reviewer.md",
            "---\nname: user-reviewer\ndescription: User read-only reviewer\nmodel: opus\ndisallowedTools: Bash\n---\nReview PRs without editing.\n",
        )
        _write_json(
            self.claude_home / "settings.json",
            {
                "theme": "dark-ansi",
                "permissions": {
                    "allow": [
                        "Bash(git status:*)",
                        "Bash(git diff:*)",
                        "mcp__atlassian__getJiraIssue",
                    ],
                    "deny": [
                        "Bash(git push --force:*)",
                        "Bash(git *--no-verify*)",
                    ],
                },
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "startup",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo user-start",
                                    "timeout": 5,
                                }
                            ],
                        }
                    ],
                    "SubagentStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo subagent-start",
                                }
                            ]
                        }
                    ],
                },
            },
        )
        _write_json(
            self.fake_home / ".claude.json",
            {
                "mcpServers": {
                    "atlassian": {
                        "type": "http",
                        "url": "https://mcp.atlassian.com/v1/mcp",
                        "headers": {
                            "Authorization": "Bearer ${ATLASSIAN_TOKEN}",
                            "X-Static-Secret": "sk-plaintext-must-never-leak-1234567890",
                        },
                    },
                    "local-user-mcp": {
                        "command": "npx",
                        "args": ["-y", "@example/user-mcp"],
                        "env": {
                            "USER_API_KEY": "sk-super-secret-literal-9999999999",
                            "SERVICE_URL": "${SERVICE_URL}",
                        },
                    },
                },
            },
        )

    def _populate_claude_project_fixture(self) -> None:
        _write(
            self.project_dir / "CLAUDE.md",
            "Project rule: run python3 -m unittest before finishing.\n",
        )
        _write(
            self.project_dir / ".claude" / "skills" / "proj-skill" / "SKILL.md",
            "---\nname: proj-skill\ndescription: Project workflow skill\n---\nFollow project workflow.\n",
        )
        _write(
            self.project_dir / ".claude" / "skills" / "proj-skill" / "references" / "notes.md",
            "Extra reference notes.\n",
        )
        _write(
            self.project_dir / ".claude" / "agents" / "proj-builder.md",
            "---\nname: proj-builder\ndescription: Project builder agent\nmodel: sonnet\n---\nImplement features cleanly.\n",
        )
        _write_json(
            self.project_dir / ".claude" / "settings.json",
            {
                "permissions": {
                    "allow": ["Bash(pytest:*)", "Bash(ruff check:*)"],
                    "deny": ["Bash(git *--no-verify*)", "Bash(rm -rf /:*)"],
                },
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo proj-pre-bash",
                                    "timeout": 7,
                                }
                            ],
                        }
                    ]
                },
            },
        )
        _write_json(
            self.project_dir / ".mcp.json",
            {
                "mcpServers": {
                    "proj-db": {
                        "command": "sqlite-mcp",
                        "args": ["--db", "local.sqlite"],
                        "env": {
                            "DB_TOKEN": "${DB_TOKEN}",
                            "LEAKED_PASS": "sk-project-secret-do-not-leak-987654321",
                        },
                    }
                }
            },
        )

    def _assert_no_plaintext_secrets(self, directory: Path) -> None:
        forbidden = (
            "sk-plaintext-must-never-leak-1234567890",
            "sk-super-secret-literal-9999999999",
            "sk-project-secret-do-not-leak-987654321",
        )
        for p in directory.rglob("*"):
            if p.is_file() and not p.is_symlink():
                text = p.read_text(encoding="utf-8", errors="ignore")
                for secret in forbidden:
                    self.assertNotIn(
                        secret,
                        text,
                        f"Plaintext secret leaked into {p}",
                    )

    # ------------------------------------------------------------------
    # 1. Claude user-only -> AGY harness emission & validation
    # ------------------------------------------------------------------

    def test_claude_user_only_emission_and_validation(self) -> None:
        out_dir = self.root / "out_claude_user"
        res = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--output",
            str(out_dir),
            "--claude-home",
            str(self.claude_home),
            "--gemini-home",
            str(self.gemini_home),
            "--agents-home",
            str(self.agents_home),
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        # Manifest check
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["target"], "agy")
        self.assertEqual(manifest["vendor"], "claude")
        self.assertIsNone(manifest["project_dir"])
        self.assertGreaterEqual(manifest["counts"]["rules"], 1)
        self.assertEqual(manifest["counts"]["skills"], 1)
        self.assertEqual(manifest["counts"]["agents"], 1)
        self.assertGreaterEqual(manifest["counts"]["policy_rules"], 2)
        self.assertGreaterEqual(manifest["counts"]["bash_guards"], 1)
        self.assertEqual(manifest["counts"]["mcp_servers"], 2)
        # SubagentStart has no AGY equivalent -> recorded in unmapped
        self.assertTrue(
            any(
                u["category"] == "hooks" and "SubagentStart" in u["item"]
                for u in manifest["unmapped"]
            ),
            manifest["unmapped"],
        )

        # Rules YAML frontmatter validation
        rule_files = list((out_dir / "rules").glob("harness-*.md"))
        self.assertEqual(len(rule_files), manifest["counts"]["rules"])
        for rf in rule_files:
            meta, body = _parse_frontmatter(rf.read_text(encoding="utf-8"))
            self.assertEqual(meta.get("trigger"), "always_on")
            self.assertTrue(meta.get("description"))
            self.assertTrue(body.strip())

        # Skills symlink validation
        skill_link = out_dir / "skills" / "user-skill"
        self.assertTrue(skill_link.is_symlink())
        self.assertTrue((skill_link / "SKILL.md").is_file())

        # Agent markdown frontmatter validation
        agent_md = out_dir / "agents" / "user-reviewer.md"
        self.assertTrue(agent_md.is_file())
        agent_meta, agent_body = _parse_frontmatter(agent_md.read_text(encoding="utf-8"))
        self.assertEqual(agent_meta.get("name"), "user-reviewer")
        self.assertEqual(agent_meta.get("model"), "gemini-2.5-pro")
        self.assertIn("Disallowed tools", agent_body)
        self.assertIn("Review PRs", agent_body)

        # Policies TOML validation (matches ~/.gemini/policies/main.toml schema)
        policies_data = tomllib.loads(
            (out_dir / "policies" / "harness.toml").read_text(encoding="utf-8")
        )
        rules_list = policies_data.get("rule", [])
        self.assertTrue(len(rules_list) >= 2)
        shell_allow = [
            r
            for r in rules_list
            if r.get("toolName") == "run_shell_command" and r.get("decision") == "allow"
        ]
        shell_deny = [
            r
            for r in rules_list
            if r.get("toolName") == "run_shell_command" and r.get("decision") == "deny"
        ]
        self.assertTrue(shell_allow)
        self.assertTrue(shell_deny)
        self.assertTrue(any("git push --force" in r["commandPrefix"] for r in shell_deny))

        # settings.json & mcp_config.json validation
        settings = json.loads((out_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["ui"]["theme"], "ANSI")
        self.assertFalse(settings["ui"]["footer"]["hideContextPercentage"])
        self.assertIn("model", settings["ui"]["footer"]["items"])
        self.assertIn("atlassian", settings["mcpServers"])
        self.assertEqual(
            settings["mcpServers"]["atlassian"]["headers"]["Authorization"],
            "Bearer ${ATLASSIAN_TOKEN}",
        )
        self.assertEqual(
            settings["mcpServers"]["local-user-mcp"]["env"]["SERVICE_URL"],
            "${SERVICE_URL}",
        )
        # Dynamic path resolution for policy-guard.py
        before_tool = settings["hooks"].get("BeforeTool", [])
        self.assertTrue(
            any(
                entry.get("matcher") == "run_shell_command"
                and any(
                    "git rev-parse --show-toplevel" in h.get("command", "")
                    and "policy-guard.py" in h.get("command", "")
                    for h in entry.get("hooks", [])
                )
                for entry in before_tool
            ),
            before_tool,
        )

        mcp_cfg = json.loads((out_dir / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(
            mcp_cfg["mcpServers"]["atlassian"]["url"],
            "https://mcp.atlassian.com/v1/mcp",
        )

        # Native AGY hooks/hooks.json validation
        agy_hooks = json.loads(
            (out_dir / "hooks" / "hooks.json").read_text(encoding="utf-8")
        )
        self.assertIn("agy-harness", agy_hooks)
        self.assertIn("PreToolUse", agy_hooks["agy-harness"])

        # Zero plaintext secrets anywhere
        self._assert_no_plaintext_secrets(out_dir)

    # ------------------------------------------------------------------
    # 2. Claude project-only -> AGY harness emission + dry-run
    # ------------------------------------------------------------------

    def test_claude_project_only_and_dry_run(self) -> None:
        dry_out = self.root / "out_dry_run"
        res_dry = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--output",
            str(dry_out),
            "--claude-home",
            str(self.claude_home),
            "--dry-run",
        )
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr + res_dry.stdout)
        self.assertFalse(dry_out.exists(), "dry-run must not write any files")

        out_dir = self.root / "out_proj_only"
        res = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--output",
            str(out_dir),
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["skills"], ["proj-skill"])
        self.assertEqual(manifest["agents"], ["proj-builder"])
        self.assertEqual(manifest["mcp_servers"], ["proj-db"])
        self.assertNotIn("user-skill", manifest["skills"])
        self.assertNotIn("user-reviewer", manifest["agents"])
        self.assertNotIn("atlassian", manifest["mcp_servers"])
        self.assertTrue((out_dir / "hooks" / "policy-guard.py").is_file())
        self._assert_no_plaintext_secrets(out_dir)

    # ------------------------------------------------------------------
    # 3. Selective --include-user instructions,skills
    # ------------------------------------------------------------------

    def test_claude_project_plus_selective_include_user(self) -> None:
        out_dir = self.root / "out_selective"
        res = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--include-user",
            "instructions,skills",
            "--output",
            str(out_dir),
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["include_user"], ["instructions", "skills"])
        # User + project instructions & skills included
        self.assertEqual(manifest["skills"], ["proj-skill", "user-skill"])
        rules_text = "\n".join(
            p.read_text(encoding="utf-8") for p in (out_dir / "rules").glob("*.md")
        )
        self.assertIn("User global rule", rules_text)
        self.assertIn("Project rule", rules_text)
        # User agents & MCPs excluded
        self.assertEqual(manifest["agents"], ["proj-builder"])
        self.assertEqual(manifest["mcp_servers"], ["proj-db"])

    # ------------------------------------------------------------------
    # 4. attach / status / git status clean / detach in main repo + worktree
    # ------------------------------------------------------------------

    def test_attach_status_detach_main_repo_and_worktree(self) -> None:
        # Save named harness under agy-harnesses/
        res_create = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--name",
            "claude-proj",
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res_create.returncode, 0, res_create.stderr + res_create.stdout)

        # list & inspect
        res_list = self._run_cli("list")
        self.assertEqual(res_list.returncode, 0)
        self.assertIn("claude-proj", res_list.stdout)

        res_inspect = self._run_cli("inspect", "claude-proj")
        self.assertEqual(res_inspect.returncode, 0)
        self.assertIn("target:      agy", res_inspect.stdout)
        self.assertIn("proj-skill", res_inspect.stdout)

        # Main git repo
        main_repo = self.root / "main_repo"
        _init_git_repo(main_repo)
        # Pre-seed info/exclude with codex-harness block to confirm coexistence
        exclude_file = main_repo / ".git" / "info" / "exclude"
        _write(exclude_file, "# >>> codex-harness >>>\n.codex/\n# <<< codex-harness <<<\n")

        res_attach = self._run_cli("attach", str(main_repo), "--harness", "claude-proj")
        self.assertEqual(res_attach.returncode, 0, res_attach.stderr + res_attach.stdout)

        # Verify .gemini/ structure & marker
        dot_gemini = main_repo / ".gemini"
        self.assertTrue((dot_gemini / ".agy-harness-managed").is_file())
        self.assertTrue((dot_gemini / "settings.json").is_file())
        self.assertTrue((dot_gemini / "mcp_config.json").is_file())
        for sub in ("rules", "skills", "agents", "policies", "hooks"):
            self.assertTrue((dot_gemini / sub).is_symlink())

        # Existing AGENTS.md untouched
        self.assertIn("Do not clobber.", (main_repo / "AGENTS.md").read_text(encoding="utf-8"))

        # git status --porcelain MUST be empty
        st = subprocess.run(
            ["git", "-C", str(main_repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(st.stdout.strip(), "", f"Expected clean git status, got: {st.stdout}")

        # Idempotent re-attach keeps single exclude block & preserves codex-harness block
        res_attach2 = self._run_cli("attach", str(main_repo), "--harness", "claude-proj")
        self.assertEqual(res_attach2.returncode, 0)
        exc_text = exclude_file.read_text(encoding="utf-8")
        self.assertEqual(exc_text.count("# >>> agy-harness >>>"), 1)
        self.assertIn("# >>> codex-harness >>>", exc_text)

        # status reports attached & configured
        res_status = self._run_cli("status", str(main_repo))
        self.assertEqual(res_status.returncode, 0)
        self.assertIn("attached (harness=claude-proj", res_status.stdout)
        self.assertIn("configured", res_status.stdout)

        # Dynamic hook command from settings.json works from a nested repo subdir!
        subdir = main_repo / "pkg" / "nested"
        subdir.mkdir(parents=True)
        settings = json.loads((dot_gemini / "settings.json").read_text(encoding="utf-8"))
        guard_cmd = next(
            h["command"]
            for entry in settings["hooks"]["BeforeTool"]
            for h in entry["hooks"]
            if "policy-guard.py" in h["command"]
        )
        hook_proc = subprocess.run(
            ["sh", "-c", guard_cmd],
            cwd=str(subdir),
            input=json.dumps(
                {"tool_input": {"command": "git commit --no-verify -m oops"}}
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(hook_proc.returncode, 0, hook_proc.stderr)
        self.assertEqual(json.loads(hook_proc.stdout)["decision"], "deny")

        # detach main repo
        res_detach = self._run_cli("detach", str(main_repo))
        self.assertEqual(res_detach.returncode, 0, res_detach.stderr + res_detach.stdout)
        self.assertFalse(dot_gemini.exists())
        exc_after = exclude_file.read_text(encoding="utf-8")
        self.assertNotIn("# >>> agy-harness >>>", exc_after)
        self.assertIn("# >>> codex-harness >>>", exc_after)

        # Git worktree test
        wt_dir = self.root / "main_repo_wt"
        subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "wt-branch", str(wt_dir)],
            check=True,
        )
        res_wt_attach = self._run_cli("attach", str(wt_dir), "--harness", "claude-proj")
        self.assertEqual(res_wt_attach.returncode, 0, res_wt_attach.stderr + res_wt_attach.stdout)
        st_wt = subprocess.run(
            ["git", "-C", str(wt_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(st_wt.stdout.strip(), "", f"Worktree git status dirty: {st_wt.stdout}")
        res_wt_detach = self._run_cli("detach", str(wt_dir))
        self.assertEqual(res_wt_detach.returncode, 0)
        self.assertFalse((wt_dir / ".gemini").exists())

    # ------------------------------------------------------------------
    # 5. Unmanaged .gemini/ safety refusal
    # ------------------------------------------------------------------

    def test_unmanaged_dot_gemini_safety_refusal(self) -> None:
        out_dir = self.root / "out_for_safety"
        res_create = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--output",
            str(out_dir),
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res_create.returncode, 0)

        target = self.root / "unmanaged_repo"
        target.mkdir()
        _write(target / ".gemini" / "settings.json", '{"custom": true}\n')

        # attach without --force must refuse
        res_attach = self._run_cli("attach", str(target), "--harness", str(out_dir))
        self.assertNotEqual(res_attach.returncode, 0)
        self.assertIn("Refusing", res_attach.stderr)
        self.assertIn('"custom": true', (target / ".gemini" / "settings.json").read_text(encoding="utf-8"))

        # detach without marker must refuse
        res_detach = self._run_cli("detach", str(target))
        self.assertNotEqual(res_detach.returncode, 0)
        self.assertIn("Refusing", res_detach.stderr)
        self.assertTrue((target / ".gemini" / "settings.json").is_file())

        # status reports unmanaged
        res_status = self._run_cli("status", str(target))
        self.assertEqual(res_status.returncode, 0)
        self.assertIn("unmanaged", res_status.stdout)

        # attach WITH --force succeeds and writes marker
        res_force = self._run_cli("attach", str(target), "--harness", str(out_dir), "--force")
        self.assertEqual(res_force.returncode, 0, res_force.stderr)
        self.assertTrue((target / ".gemini" / ".agy-harness-managed").is_file())

    # ------------------------------------------------------------------
    # 6. promote --dry-run and real promote (protected files untouched!)
    # ------------------------------------------------------------------

    def test_promote_dry_run_and_real_preserves_protected_files(self) -> None:
        out_dir = self.root / "out_for_promote"
        res_create = self._run_cli(
            "create",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--output",
            str(out_dir),
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res_create.returncode, 0)

        # Pre-seed protected files in temp AGY_HARNESS_USER_HOME
        env_file = _write(self.user_gemini / ".env", "API_KEY=keep-me-untouched\n")
        main_policy = _write(
            self.user_gemini / "policies" / "main.toml",
            '[[rule]]\ntoolName = "run_shell_command"\ncommandPrefix = ["ls"]\ndecision = "allow"\npriority = 100\n',
        )
        protected_cfg = _write(
            self.user_gemini / "config" / "config.json",
            '{"protected": true}\n',
        )
        protected_cli = _write(
            self.user_gemini / "antigravity-cli" / "settings.json",
            '{"cli_protected": true}\n',
        )

        # Dry run makes zero writes
        res_dry = self._run_cli("promote", "--harness", str(out_dir), "--dry-run")
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr + res_dry.stdout)
        self.assertIn("[dry-run]", res_dry.stdout)
        self.assertFalse((self.user_gemini / "policies" / "harness.toml").exists())
        self.assertFalse((self.user_gemini / "agents" / "proj-builder.md").exists())

        # Real promote installs rules, skills, agents, policies/harness.toml, hooks
        res_real = self._run_cli("promote", "--harness", str(out_dir))
        self.assertEqual(res_real.returncode, 0, res_real.stderr + res_real.stdout)
        self.assertTrue(any((self.user_gemini / "config" / "rules").glob("harness-*.md")))
        self.assertTrue((self.user_gemini / "skills" / "proj-skill").exists())
        self.assertTrue((self.user_gemini / "agents" / "proj-builder.md").is_file())
        self.assertTrue((self.user_gemini / "policies" / "harness.toml").is_file())
        self.assertTrue((self.user_gemini / "hooks" / "policy-guard.py").is_file())

        # Protected files MUST be 100% untouched
        self.assertEqual(env_file.read_text(encoding="utf-8"), "API_KEY=keep-me-untouched\n")
        self.assertIn('commandPrefix = ["ls"]', main_policy.read_text(encoding="utf-8"))
        self.assertEqual(protected_cfg.read_text(encoding="utf-8"), '{"protected": true}\n')
        self.assertEqual(protected_cli.read_text(encoding="utf-8"), '{"cli_protected": true}\n')

    # ------------------------------------------------------------------
    # 7. Generated policy-guard.py smoke test (AGY + Gemini CLI formats)
    # ------------------------------------------------------------------

    def test_generated_policy_guard_smoke(self) -> None:
        out_dir = self.root / "out_guard"
        spec = HarnessSpec(
            bash_guards=[
                BashGuardRule(
                    pattern="git *--no-verify*",
                    reason="Blocked: --no-verify is forbidden",
                    source="test",
                    scope="project",
                ),
                BashGuardRule(
                    pattern=r"^rm\s+-rf\s+/$",
                    reason="Blocked: root rm -rf is forbidden",
                    is_regex=True,
                    source="test",
                    scope="project",
                ),
            ]
        )
        emit_agy_harness(spec, out_dir, source_meta={"vendor": "claude"})
        guard = out_dir / "hooks" / "policy-guard.py"
        self.assertTrue(guard.is_file())

        # AGY PreToolUse format: blocks --no-verify
        p_deny_agy = subprocess.run(
            [sys.executable, str(guard)],
            input=json.dumps(
                {
                    "toolCall": {
                        "id": "t1",
                        "name": "run_command",
                        "args": {"CommandLine": "git commit --no-verify -m fast"},
                    },
                    "hookEventName": "PreToolUse",
                }
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        out_deny_agy = json.loads(p_deny_agy.stdout)
        self.assertEqual(out_deny_agy["decision"], "deny")
        self.assertIn("--no-verify", out_deny_agy["reason"])

        # Gemini CLI BeforeTool format: blocks --no-verify
        p_deny_gem = subprocess.run(
            [sys.executable, str(guard)],
            input=json.dumps(
                {
                    "tool_name": "run_shell_command",
                    "tool_input": {"command": "git push --no-verify origin main"},
                    "hook_event_name": "BeforeTool",
                }
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(p_deny_gem.stdout)["decision"], "deny")

        # Regex deny guard blocks exact regex match
        p_deny_re = subprocess.run(
            [sys.executable, str(guard)],
            input=json.dumps({"tool_input": {"command": "rm -rf /"}}),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(p_deny_re.stdout)["decision"], "deny")

        # Safe git command allowed
        p_allow = subprocess.run(
            [sys.executable, str(guard)],
            input=json.dumps(
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "git status && git commit -m 'clean'"},
                    }
                }
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(p_allow.stdout)["decision"], "allow")

    # ------------------------------------------------------------------
    # 8. Portable .harness.json export -> import --attach -> diff round-trip
    # ------------------------------------------------------------------

    def test_snapshot_export_import_attach_and_diff_round_trip(self) -> None:
        snap_v1 = self.root / "v1.harness.json"
        res_exp1 = self._run_cli(
            "export",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--output",
            str(snap_v1),
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res_exp1.returncode, 0, res_exp1.stderr + res_exp1.stdout)
        self.assertTrue(snap_v1.is_file())
        snap_data = json.loads(snap_v1.read_text(encoding="utf-8"))
        self.assertIn("proj-skill", snap_data["embedded_skills"])
        self.assertIn("SKILL.md", snap_data["embedded_skills"]["proj-skill"])
        self.assertIn("references/notes.md", snap_data["embedded_skills"]["proj-skill"])

        # Delete original project skill dir to prove imported bundle is 100% self-contained!
        shutil.rmtree(self.project_dir / ".claude" / "skills" / "proj-skill")

        target_repo = self.root / "import_target_repo"
        _init_git_repo(target_repo)

        res_imp = self._run_cli(
            "import",
            str(snap_v1),
            "--name",
            "imported-v1",
            "--attach",
            str(target_repo),
        )
        self.assertEqual(res_imp.returncode, 0, res_imp.stderr + res_imp.stdout)

        bundle_dir = self.bundle_home / "agy-harnesses" / "imported-v1"
        skill_dir = bundle_dir / "skills" / "proj-skill"
        self.assertTrue(skill_dir.is_dir())
        self.assertFalse(skill_dir.is_symlink(), "Embedded skill should materialize as files, not symlink")
        self.assertIn("Follow project workflow.", (skill_dir / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIn(
            "Extra reference notes.",
            (skill_dir / "references" / "notes.md").read_text(encoding="utf-8"),
        )

        manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["snapshot_digest"], snap_data["digest"])
        self.assertEqual(manifest["snapshot_source"], str(snap_v1.resolve()))

        # git status stays empty in attached target_repo
        st = subprocess.run(
            ["git", "-C", str(target_repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(st.stdout.strip(), "")

        # Modify project and export v2, then verify `agy-harness diff` detects regression
        _write(
            self.project_dir / "CLAUDE.md",
            "Project rule: run python3 -m unittest AND ruff check before finishing.\n",
        )
        snap_v2 = self.root / "v2.harness.json"
        res_exp2 = self._run_cli(
            "export",
            "--vendor",
            "claude",
            "--from",
            str(self.project_dir),
            "--output",
            str(snap_v2),
            "--claude-home",
            str(self.claude_home),
        )
        self.assertEqual(res_exp2.returncode, 0, res_exp2.stderr + res_exp2.stdout)

        res_diff_json = self._run_cli("diff", str(snap_v1), str(snap_v2), "--json")
        self.assertEqual(res_diff_json.returncode, 0, res_diff_json.stderr)
        diff_obj = json.loads(res_diff_json.stdout)
        self.assertFalse(diff_obj["digest_equal"])
        self.assertTrue(diff_obj["has_changes"])

        res_diff_txt = self._run_cli("diff", str(snap_v1), str(snap_v2))
        self.assertEqual(res_diff_txt.returncode, 0, res_diff_txt.stderr)
        self.assertTrue(res_diff_txt.stdout.strip())

    def test_embedded_skill_path_traversal_rejected(self) -> None:
        out_dir = self.root / "out_traversal"
        spec = HarnessSpec(
            skills=[
                SkillRef(
                    name="evil-skill",
                    source_path=self.root / "nonexistent",
                    scope="project",
                    vendor="claude",
                )
            ]
        )
        with self.assertRaises(ValueError):
            emit_agy_harness(
                spec,
                out_dir,
                source_meta={"vendor": "claude"},
                embedded_skills={"evil-skill": {"../escape.txt": "nope"}},
            )

    def test_agent_shell_disabled_frontmatter_and_rule_prefix_expansion(self) -> None:
        out_dir = self.root / "out_direct_ir"
        spec = HarnessSpec(
            agents=[
                AgentSpec(
                    name="no-shell-auditor",
                    description="Read-only auditor",
                    developer_instructions="Audit code only.",
                    model="gpt-6-luna",
                    reasoning_effort="xhigh",
                    features={"shell_tool": False},
                )
            ],
            rules=[
                RuleSpec(
                    pattern=["git", ["status", "diff"]],
                    decision="allow",
                    justification="Safe read-only git",
                )
            ],
            mcp_servers=[
                McpServerSpec(
                    name="atlassian-rovo-mcp-server",
                    transport="http",
                    url="https://mcp.atlassian.com/v1/mcp",
                    enabled_tools=["getJiraIssue", "getConfluencePage"],
                    disabled_tools=["deleteJiraIssue"],
                )
            ],
            tui=TuiSpec(
                theme="dark-ansi",
                status_line=["model-with-reasoning", "current-dir", "context-used"],
            ),
        )
        emit_agy_harness(spec, out_dir, source_meta={"vendor": "both"})

        meta, _ = _parse_frontmatter(
            (out_dir / "agents" / "no-shell-auditor.md").read_text(encoding="utf-8")
        )
        self.assertEqual(meta["model"], "gemini-2.5-flash-lite")
        self.assertEqual(meta["effort"], "high")
        self.assertEqual(meta["disallowedTools"], ["run_shell_command"])

        pol = tomllib.loads((out_dir / "policies" / "harness.toml").read_text(encoding="utf-8"))
        self.assertEqual(pol["rule"][0]["commandPrefix"], ["git status", "git diff"])
        mcp_allow = [
            r for r in pol["rule"]
            if r.get("mcpName") == "atlassian-rovo-mcp-server" and r.get("decision") == "allow"
        ]
        mcp_deny = [
            r for r in pol["rule"]
            if r.get("mcpName") == "atlassian-rovo-mcp-server" and r.get("decision") == "deny"
        ]
        self.assertEqual(mcp_allow[0]["toolName"], ["getJiraIssue", "getConfluencePage"])
        self.assertEqual(mcp_deny[0]["toolName"], ["deleteJiraIssue"])

        settings = json.loads((out_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["ui"]["footer"]["items"], ["model", "cwd", "context"])


if __name__ == "__main__":
    unittest.main()
