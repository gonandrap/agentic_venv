"""Unit and live Codex 0.174.0 validation tests for IR, emitter, and unified CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from codex_harness import cli
from codex_harness.emitter import (
    emit_harness,
    render_agent_toml,
    render_project_config_toml,
    render_rules_starlark,
)
from codex_harness.models import (
    HARNESS_PARTS,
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


def _sample_spec(skill_dir: Path, *, use_custom_statusline: bool = True) -> HarnessSpec:
    return HarnessSpec(
        instructions=[
            InstructionBlock(
                source="~/.claude/CLAUDE.md",
                scope="user",
                title="Global Navigation",
                content="Prefer pyright LSP for Python symbol lookup.",
            ),
            InstructionBlock(
                source="CLAUDE.md",
                scope="project",
                title="Project Guide",
                content='Run `pytest` before pushing. Avoid """triple""" issues and \\ backslashes.',
            ),
        ],
        skills=[
            SkillRef(
                name="demo-skill",
                source_path=skill_dir,
                scope="project",
                vendor="claude",
            )
        ],
        agents=[
            AgentSpec(
                name="reviewer",
                description="Read-only diff reviewer",
                developer_instructions="Review diffs carefully.\nDo not edit files.",
                model="gpt-6.2-astra",
                reasoning_effort="high",
                features={"shell_tool": False},
                source=".claude/agents/reviewer.md",
                scope="project",
            )
        ],
        rules=[
            RuleSpec(
                pattern=["git", ["status", "diff"]],
                decision="allow",
                justification="Safe read-only git inspection",
                match=["git status", "git diff HEAD"],
                not_match=["git push origin main"],
                source="~/.gemini/policies/main.toml",
                scope="user",
            ),
            RuleSpec(
                pattern=["git", "commit", "-n"],
                decision="forbidden",
                justification="Never bypass git hooks",
                match=["git commit -n -m test"],
                not_match=["git commit -m test"],
                source="~/.claude-contribution/settings.json",
                scope="user",
            ),
        ],
        bash_guards=[
            BashGuardRule(
                pattern="git *--no-verify*",
                reason="Blocked: --no-verify is not allowed",
                source="~/.claude-contribution/settings.json",
                scope="user",
            ),
            BashGuardRule(
                pattern="*/opt/homebrew/bin/gh*",
                reason="Blocked: use gh shim from PATH",
                source="~/.claude-contribution/settings.json",
                scope="user",
            ),
            BashGuardRule(
                pattern=r"^rm\s+-rf\s+/$",
                reason="Blocked: destructive root rm regex",
                source=".gemini/policies/shell.toml",
                scope="project",
                is_regex=True,
            ),
            BashGuardRule(
                pattern="[invalid(regex",
                reason="Invalid regex should be ignored safely",
                source=".gemini/policies/shell.toml",
                scope="project",
                is_regex=True,
            ),
        ],
        hooks=[
            HookSpec(
                event="SessionStart",
                matcher="startup|resume|clear|compact",
                timeout=5,
                status_message="Loading caveman mode",
                source="caveman",
                scope="user",
                builtin_script="caveman-activate.py",
            ),
            HookSpec(
                event="PostToolUse",
                matcher="apply_patch|Edit|Write",
                timeout=5,
                status_message="Scanning edits",
                source="security-guidance",
                scope="user",
                builtin_script="security-reminder.py",
            ),
        ],
        mcp_servers=[
            McpServerSpec(
                name="code-search",
                transport="stdio",
                command="uv",
                args=["run", "python", "server.py"],
                cwd="/tmp",
                env_vars=["HOME"],
                source="~/.claude.json",
                scope="user",
            ),
            McpServerSpec(
                name="atlassian",
                transport="http",
                url="https://mcp.atlassian.com/v1/mcp",
                enabled_tools=["getJiraIssue", "searchJiraIssuesUsingJql"],
                source="atlassian",
                scope="user",
            ),
            McpServerSpec(
                name="developer-knowledge",
                transport="http",
                url="https://developerknowledge.googleapis.com/mcp",
                env_http_headers={"X-Goog-Api-Key": "DEVELOPERKNOWLEDGE_API_KEY"},
                source="google-cloud-developer",
                scope="user",
            ),
        ],
        tui=TuiSpec(
            theme="dark-ansi",
            status_line=["model-with-reasoning", "current-dir", "git-branch", "bogus-item"],
            use_custom_statusline=use_custom_statusline,
        ),
        unmapped=[
            UnmappedItem(
                vendor="claude",
                scope="project",
                category="agent",
                item="worker.isolation=worktree",
                reason="Codex agent TOMLs do not support per-subagent worktree isolation",
            )
        ],
        caveman_mode="full",
    )


class TestModelsAndMerge(unittest.TestCase):
    def test_extract_request_semantics(self) -> None:
        user_only = ExtractRequest(vendor="claude")
        self.assertEqual(user_only.effective_user_parts(), HARNESS_PARTS)
        for part in HARNESS_PARTS:
            self.assertTrue(user_only.wants_user_part(part))
            self.assertFalse(user_only.wants_project_part(part))

        proj_only = ExtractRequest(vendor="agy", project_dir=Path("/tmp/repo"))
        self.assertEqual(proj_only.effective_user_parts(), ())
        self.assertFalse(proj_only.wants_user_part("skills"))
        self.assertTrue(proj_only.wants_project_part("skills"))

        partial = ExtractRequest(
            vendor="both",
            project_dir=Path("/tmp/repo"),
            include_user=("instructions", "skills"),
        )
        self.assertTrue(partial.wants_user_part("instructions"))
        self.assertTrue(partial.wants_user_part("skills"))
        self.assertFalse(partial.wants_user_part("mcp"))
        self.assertTrue(partial.wants_project_part("mcp"))

        with self.assertRaises(ValueError):
            ExtractRequest(vendor="invalid")
        with self.assertRaises(ValueError):
            ExtractRequest(vendor="claude", project_dir=Path("/tmp"), include_user=("nope",))

    def test_merge_precedence_project_beats_user_regardless_of_order(self) -> None:
        user_spec = HarnessSpec(
            instructions=[
                InstructionBlock("~/.claude/CLAUDE.md", "user", "User Rules", "Always be concise."),
            ],
            skills=[
                SkillRef("shared", Path("/user/shared"), "user", "claude"),
                SkillRef("user-only", Path("/user/only"), "user", "claude"),
            ],
            agents=[
                AgentSpec("reviewer", "User reviewer", "User prompt", scope="user"),
            ],
            mcp_servers=[
                McpServerSpec("serena", "stdio", command="user-serena", scope="user"),
            ],
            rules=[
                RuleSpec(["git", "status"], "allow", justification="user", scope="user"),
            ],
            hooks=[
                HookSpec("SessionStart", "startup", builtin_script="caveman-activate.py", scope="user"),
            ],
            tui=TuiSpec(theme="ansi", status_line=["model"], use_custom_statusline=False),
        )
        project_spec = HarnessSpec(
            instructions=[
                InstructionBlock("CLAUDE.md", "project", "Project Rules", "Use pytest."),
                InstructionBlock("~/.claude/CLAUDE.md", "user", "User Rules", "Always be concise."),
            ],
            skills=[
                SkillRef("shared", Path("/proj/shared"), "project", "claude"),
            ],
            agents=[
                AgentSpec("reviewer", "Project reviewer", "Project prompt", scope="project"),
            ],
            mcp_servers=[
                McpServerSpec("serena", "stdio", command="proj-serena", scope="project"),
            ],
            rules=[
                RuleSpec(["git", "status"], "allow", justification="project", scope="project"),
            ],
            hooks=[
                HookSpec("SessionStart", "startup", builtin_script="caveman-activate.py", scope="user"),
            ],
            tui=TuiSpec(theme=None, status_line=["model", "git-branch"], use_custom_statusline=True),
        )

        # Merge in both directions: project must always win on collisions and instructions must stay user -> project
        for merged in (user_spec.merge(project_spec), project_spec.merge(user_spec)):
            self.assertEqual([b.scope for b in merged.instructions], ["user", "project"])
            self.assertEqual(len(merged.instructions), 2)

            skills_by_name = {s.name: s for s in merged.skills}
            self.assertEqual(set(skills_by_name.keys()), {"shared", "user-only"})
            self.assertEqual(skills_by_name["shared"].source_path, Path("/proj/shared"))

            self.assertEqual(len(merged.agents), 1)
            self.assertEqual(merged.agents[0].description, "Project reviewer")

            self.assertEqual(len(merged.mcp_servers), 1)
            self.assertEqual(merged.mcp_servers[0].command, "proj-serena")

            self.assertEqual(len(merged.rules), 1)
            self.assertEqual(merged.rules[0].justification, "project")

            self.assertEqual(len(merged.hooks), 1)
            self.assertEqual(merged.tui.theme, "ansi")
            self.assertEqual(merged.tui.status_line, ["model", "git-branch"])
            self.assertTrue(merged.tui.use_custom_statusline)


class TestEmitter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="codex-harness-emit-"))
        self.skill_dir = self.tmpdir / "src-skills" / "demo-skill"
        self.skill_dir.mkdir(parents=True)
        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: Demo skill\n---\nBody\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_dry_run_writes_nothing(self) -> None:
        out = self.tmpdir / "dry-bundle"
        spec = _sample_spec(self.skill_dir, use_custom_statusline=True)
        res = emit_harness(
            spec,
            out,
            vendor="both",
            project_dir=Path("/tmp/fake-proj"),
            include_user=("instructions", "skills"),
            dry_run=True,
        )
        self.assertTrue(res.dry_run)
        self.assertFalse(out.exists())
        self.assertIn("profiles/default.config.toml", res.files)
        self.assertIn("hooks/policy-guard.py", res.files)
        self.assertIn("statusline/server.py", res.files)
        self.assertEqual(res.symlinks["skills/demo-skill"], str(self.skill_dir))
        self.assertEqual(res.manifest["counts"]["skills"], 1)
        self.assertEqual(res.manifest["counts"]["bash_guards"], 4)

    def test_emit_full_bundle_and_policy_guard_execution(self) -> None:
        out = self.tmpdir / "emitted"
        spec = _sample_spec(self.skill_dir, use_custom_statusline=True)
        res = emit_harness(
            spec,
            out,
            vendor="both",
            project_dir=Path("/tmp/my-repo"),
            include_user=HARNESS_PARTS,
        )
        self.assertFalse(res.dry_run)

        # Validate default.config.toml (project-safe)
        default_toml = tomllib.loads(
            (out / "profiles" / "default.config.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(default_toml["project_doc_fallback_filenames"], ["CLAUDE.md", "GEMINI.md"])
        self.assertEqual(default_toml["project_doc_max_bytes"], 65536)
        self.assertIn("Global Navigation", default_toml["developer_instructions"])
        self.assertIn("Project Guide", default_toml["developer_instructions"])
        self.assertLess(
            default_toml["developer_instructions"].index("Global Navigation"),
            default_toml["developer_instructions"].index("Project Guide"),
        )
        self.assertNotIn("status_line_provider", default_toml.get("tui", {}))
        self.assertNotIn("notify", default_toml)
        self.assertEqual(
            default_toml["tui"]["status_line"],
            ["model-with-reasoning", "current-dir", "git-branch"],
        )
        for srv_cfg in default_toml["mcp_servers"].values():
            self.assertFalse(srv_cfg["required"])

        # Validate contribution.config.toml disables work MCPs
        contrib_toml = tomllib.loads(
            (out / "profiles" / "contribution.config.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(contrib_toml["model"], "gpt-6.2-astra")
        self.assertFalse(contrib_toml["mcp_servers"]["atlassian"]["enabled"])
        self.assertFalse(contrib_toml["mcp_servers"]["developer-knowledge"]["enabled"])
        self.assertNotIn("enabled", contrib_toml["mcp_servers"]["code-search"])

        # Validate user-promote/config.toml has custom statusline
        up_toml = tomllib.loads(
            (out / "user-promote" / "config.toml").read_text(encoding="utf-8")
        )
        self.assertTrue(up_toml["features"]["tui_extensions_statusline"])
        self.assertEqual(up_toml["tui"]["status_line_provider"]["server"], "codex-statusline")
        self.assertIn("codex-statusline", up_toml["mcp_servers"])
        self.assertTrue((out / "statusline" / "server.py").is_file())

        # Validate agent TOML has no unsupported keys
        agent_toml = tomllib.loads(
            (out / "agents" / "reviewer.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(agent_toml["name"], "reviewer")
        self.assertEqual(agent_toml["features"]["shell_tool"], False)
        for forbidden_key in ("sandbox_mode", "approval_policy", "isolation", "tools"):
            self.assertNotIn(forbidden_key, agent_toml)

        # Validate skills symlink
        skill_link = out / "skills" / "demo-skill"
        self.assertTrue(skill_link.is_symlink())
        self.assertEqual(os.readlink(skill_link), str(self.skill_dir))

        # Validate hooks.json + copied builtins + generated policy-guard.py
        hooks_data = json.loads((out / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("SessionStart", hooks_data["hooks"])
        self.assertIn("PreToolUse", hooks_data["hooks"])
        self.assertTrue((out / "hooks" / "caveman-activate.py").is_file())
        self.assertTrue((out / "hooks" / "security-reminder.py").is_file())
        guard_script = out / "hooks" / "policy-guard.py"
        self.assertTrue(guard_script.is_file())

        # Execute generated policy-guard.py directly
        blocked = subprocess.run(
            [sys.executable, str(guard_script)],
            input=json.dumps({"tool_input": {"command": "git commit --no-verify -m x"}}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("--no-verify", blocked.stderr)

        allowed = subprocess.run(
            [sys.executable, str(guard_script)],
            input=json.dumps({"tool_input": {"command": "git status"}}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(allowed.returncode, 0)

        regex_blocked = subprocess.run(
            [sys.executable, str(guard_script)],
            input=json.dumps({"tool_input": {"command": "rm -rf /"}}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(regex_blocked.returncode, 2)
        self.assertIn("destructive root rm", regex_blocked.stderr)

        regex_allowed = subprocess.run(
            [sys.executable, str(guard_script)],
            input=json.dumps({"tool_input": {"command": "rm -rf ./tmp"}}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(regex_allowed.returncode, 0)

        # Validate manifest.json
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["vendor"], "both")
        self.assertEqual(manifest["counts"]["unmapped"], 1)
        self.assertEqual(manifest["skills"], ["demo-skill"])

    def test_emit_without_custom_statusline(self) -> None:
        out = self.tmpdir / "no-sl"
        spec = _sample_spec(self.skill_dir, use_custom_statusline=False)
        emit_harness(spec, out, vendor="agy")
        up_toml = tomllib.loads(
            (out / "user-promote" / "config.toml").read_text(encoding="utf-8")
        )
        self.assertNotIn("tui_extensions_statusline", up_toml["features"])
        self.assertNotIn("status_line_provider", up_toml["tui"])
        self.assertNotIn("codex-statusline", up_toml.get("mcp_servers", {}))
        self.assertFalse((out / "statusline" / "server.py").exists())


class TestUnifiedCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="codex-harness-cli-"))
        self.home_bundle = self.tmpdir / "bundle-home"
        self.home_bundle.mkdir()
        # Copy only tracked portable hooks (*.py) and statusline into temp bundle-home
        # and synthesize minimal root bundle templates so tests pass on a fresh git clone.
        (self.home_bundle / "hooks").mkdir()
        for hook_py in sorted((REPO_ROOT / "hooks").glob("*.py")):
            shutil.copy2(hook_py, self.home_bundle / "hooks" / hook_py.name)
        (self.home_bundle / "hooks" / "hooks.json").write_text('{"hooks": {}}\n', encoding="utf-8")

        (self.home_bundle / "statusline").mkdir()
        shutil.copy2(
            REPO_ROOT / "statusline" / "server.py",
            self.home_bundle / "statusline" / "server.py",
        )

        (self.home_bundle / "profiles").mkdir()
        (self.home_bundle / "profiles" / "default.config.toml").write_text(
            'model = "gpt-6.2-sol"\n', encoding="utf-8"
        )
        (self.home_bundle / "profiles" / "contribution.config.toml").write_text(
            'model = "gpt-6.2-astra"\n', encoding="utf-8"
        )
        (self.home_bundle / "user-promote").mkdir()
        (self.home_bundle / "user-promote" / "config.toml").write_text(
            'model = "gpt-6.2-sol"\n', encoding="utf-8"
        )
        (self.home_bundle / "user-promote" / "contribution.config.toml").write_text(
            'model = "gpt-6.2-astra"\n', encoding="utf-8"
        )
        (self.home_bundle / "user-promote" / "AGENTS.md").write_text(
            "# Default Instructions\n", encoding="utf-8"
        )
        (self.home_bundle / "rules").mkdir()
        (self.home_bundle / "rules" / "default.rules").write_text(
            "# Default execpolicy rules\n", encoding="utf-8"
        )
        (self.home_bundle / "agents").mkdir()
        (self.home_bundle / "skills").mkdir()

        self.user_codex = self.tmpdir / "user-codex"
        self.user_codex.mkdir()
        (self.user_codex / "skills" / ".system").mkdir(parents=True)

        self.src_proj = self.tmpdir / "sample_repo"
        self.src_proj.mkdir()

        self.target_repo = self.tmpdir / "target-repo"
        self.target_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.target_repo)], check=True)

        self.skill_dir = self.tmpdir / "skills" / "demo-skill"
        self.skill_dir.mkdir(parents=True)
        (self.skill_dir / "SKILL.md").write_text("---\nname: demo-skill\n---\n", encoding="utf-8")

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "CODEX_HARNESS_HOME": str(self.home_bundle),
                "CODEX_HARNESS_USER_HOME": str(self.user_codex),
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = cli.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_create_include_user_modes_and_auto_slugs(self) -> None:
        captured_reqs: list[ExtractRequest] = []

        def fake_extract(req: ExtractRequest) -> HarnessSpec:
            captured_reqs.append(req)
            return _sample_spec(self.skill_dir, use_custom_statusline=(req.vendor != "agy"))

        with mock.patch("codex_harness.cli.extract_harness", side_effect=fake_extract):
            # 1. User-only
            rc, out, _ = self._run_cli(["create", "--vendor", "claude"])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1].project_dir, None)
            self.assertEqual(captured_reqs[-1].include_user, HARNESS_PARTS)
            self.assertTrue((self.home_bundle / "harnesses" / "claude-user" / "manifest.json").is_file())
            self.assertIn("claude-user", out)

            # 2. Project-only
            rc, _, _ = self._run_cli(
                ["create", "--vendor", "agy", "--from", str(self.src_proj)]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1].project_dir, self.src_proj.resolve())
            self.assertEqual(captured_reqs[-1].include_user, ())
            self.assertTrue(
                (self.home_bundle / "harnesses" / "agy-sample_repo" / "manifest.json").is_file()
            )

            # 3. Project + bare --include-user (all)
            rc, _, _ = self._run_cli(
                [
                    "create",
                    "--vendor",
                    "claude",
                    "--from",
                    str(self.src_proj),
                    "--include-user",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1].include_user, HARNESS_PARTS)
            self.assertTrue(
                (
                    self.home_bundle
                    / "harnesses"
                    / "claude-sample_repo+user"
                    / "manifest.json"
                ).is_file()
            )

            # 4. Project + selective --include-user instructions,skills + --name + --attach + --trust
            rc, out, _ = self._run_cli(
                [
                    "create",
                    "--vendor",
                    "both",
                    "--from",
                    str(self.src_proj),
                    "--include-user",
                    "instructions,skills",
                    "--name",
                    "custom-mix",
                    "--attach",
                    str(self.target_repo),
                    "--trust",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1].include_user, ("instructions", "skills"))
            self.assertTrue((self.target_repo / ".codex" / "config.toml").is_file())
            self.assertTrue((self.target_repo / ".codex" / ".codex-harness-managed").is_file())
            # Git status must stay clean via .git/info/exclude
            gs = subprocess.run(
                ["git", "-C", str(self.target_repo), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(gs.stdout.strip(), "")
            # Trust entry written to isolated user_codex
            self.assertEqual(
                cli.read_trust_status(self.user_codex, os.path.realpath(self.target_repo)),
                "trusted",
            )

            # 5. Dry-run creates nothing
            dry_out = self.tmpdir / "should-not-exist"
            rc, out, _ = self._run_cli(
                [
                    "create",
                    "--vendor",
                    "claude",
                    "--output",
                    str(dry_out),
                    "--dry-run",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertFalse(dry_out.exists())
            self.assertIn("[dry-run]", out)

        # 6. list & inspect
        rc, list_out, _ = self._run_cli(["list"])
        self.assertEqual(rc, 0)
        for name in ("default", "claude-user", "agy-sample_repo", "claude-sample_repo+user", "custom-mix"):
            self.assertIn(name, list_out)

        rc, insp_out, _ = self._run_cli(["inspect", "custom-mix"])
        self.assertEqual(rc, 0)
        self.assertIn("vendor:      both", insp_out)
        self.assertIn("instructions, skills", insp_out)
        self.assertIn("worker.isolation=worktree", insp_out)

        # 7. status, detach, re-attach with --harness, run --dry-run, promote
        rc, st_out, _ = self._run_cli(["status", str(self.target_repo)])
        self.assertEqual(rc, 0)
        self.assertIn("attached", st_out)

        rc, _, _ = self._run_cli(["detach", str(self.target_repo)])
        self.assertEqual(rc, 0)
        self.assertFalse((self.target_repo / ".codex").exists())

        rc, _, _ = self._run_cli(
            ["attach", str(self.target_repo), "--harness", "agy-sample_repo"]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((self.target_repo / ".codex" / "config.toml").is_file())

        rc, run_out, _ = self._run_cli(
            ["run", "--harness", "agy-sample_repo", "--dry-run"]
        )
        self.assertEqual(rc, 0)
        self.assertIn("CODEX_HOME=", run_out)
        self.assertTrue(
            (self.home_bundle / "harnesses" / "agy-sample_repo" / "runtime-home" / "config.toml").is_file()
        )

        # Promote harness WITHOUT custom statusline (agy-sample_repo)
        rc, prom_out, _ = self._run_cli(
            ["promote", "--harness", "agy-sample_repo"]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((self.user_codex / "config.toml").is_file())
        self.assertTrue((self.user_codex / "skills" / ".system").is_dir())
        self.assertIn("Summary: promoted", prom_out)

    def test_cli_edge_cases_and_bin_entrypoint(self) -> None:
        # Invalid --include-user part returns exit code 2
        rc, _, err = self._run_cli(
            [
                "create",
                "--vendor",
                "claude",
                "--from",
                str(self.src_proj),
                "--include-user",
                "bogus_part",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertIn("Invalid --include-user part", err)

        # Unmanaged .codex/ is refused by attach (without --force) and detach
        unmanaged = self.tmpdir / "unmanaged-repo"
        (unmanaged / ".codex").mkdir(parents=True)
        rc, _, err = self._run_cli(["attach", str(unmanaged)])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing", err)
        rc, _, err = self._run_cli(["detach", str(unmanaged)])
        self.assertEqual(rc, 1)
        self.assertIn("Refusing", err)

        # Missing --harness returns exit code 1
        rc, _, err = self._run_cli(["inspect", "does-not-exist"])
        self.assertEqual(rc, 1)
        self.assertIn("Harness not found", err)

        # Explicit path --harness works for inspect and attach
        custom_dir = self.tmpdir / "explicit-harness"
        emit_harness(_sample_spec(self.skill_dir), custom_dir, vendor="claude")
        rc, insp_out, _ = self._run_cli(["inspect", str(custom_dir)])
        self.assertEqual(rc, 0)
        self.assertIn("vendor:      claude", insp_out)

        # Executable bin/codex-harness entrypoint works end-to-end
        proc = subprocess.run(
            [str(REPO_ROOT / "bin" / "codex-harness"), "list"],
            env={
                **os.environ,
                "CODEX_HARNESS_HOME": str(self.home_bundle),
                "CODEX_HARNESS_USER_HOME": str(self.user_codex),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("default", proc.stdout)


@unittest.skipUnless(shutil.which("codex"), "codex CLI binary not installed")
class TestLiveCodexValidation(unittest.TestCase):
    """Validate emitted bundles directly against installed codex 0.174.0."""

    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="codex-harness-live-"))
        self.skill_dir = self.tmpdir / "src-skill"
        self.skill_dir.mkdir()
        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: live-skill\ndescription: Live validation skill\n---\nInstructions.\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_codex_strict(self, codex_home: Path, cwd: Path) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(codex_home)
        return subprocess.run(
            ["codex", "app-server", "--strict-config", "--print-startup-config"],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_strict_config_and_execpolicy_on_emitted_bundle(self) -> None:
        codex_bin = shutil.which("codex")
        assert codex_bin is not None

        bundle = self.tmpdir / "bundle-full"
        spec = _sample_spec(self.skill_dir, use_custom_statusline=True)
        emit_harness(spec, bundle, vendor="both")

        # 1. Runtime home (with custom MCP statusline)
        user_codex = self.tmpdir / "empty-user-codex"
        user_codex.mkdir()
        rt = cli.prepare_runtime_home(bundle, user_codex)
        res_rt = self._run_codex_strict(rt, self.tmpdir)
        self.assertEqual(
            res_rt.returncode,
            0,
            f"runtime-home --strict-config failed:\nSTDOUT:\n{res_rt.stdout}\nSTDERR:\n{res_rt.stderr}",
        )

        # 2. Attached project .codex/ (default and contribution) with trusted project
        proj = self.tmpdir / "proj"
        proj.mkdir()
        for profile in ("default", "contribution"):
            with mock.patch.dict(os.environ, {"CODEX_HARNESS_USER_HOME": str(user_codex)}):
                rc = cli.attach_bundle_to_target(
                    bundle, proj, profile=profile, trust=True, force=True, user_codex=user_codex
                )
                self.assertEqual(rc, 0)
            res_proj = self._run_codex_strict(user_codex, proj)
            self.assertEqual(
                res_proj.returncode,
                0,
                f"attached ({profile}) --strict-config failed:\nSTDOUT:\n{res_proj.stdout}\nSTDERR:\n{res_proj.stderr}",
            )

        # 3. Runtime home WITHOUT custom statusline
        bundle_no_sl = self.tmpdir / "bundle-no-sl"
        emit_harness(_sample_spec(self.skill_dir, use_custom_statusline=False), bundle_no_sl, vendor="agy")
        rt_no_sl = cli.prepare_runtime_home(bundle_no_sl, user_codex)
        res_no_sl = self._run_codex_strict(rt_no_sl, self.tmpdir)
        self.assertEqual(
            res_no_sl.returncode,
            0,
            f"no-statusline --strict-config failed:\nSTDERR:\n{res_no_sl.stderr}",
        )

        # 4. execpolicy check on emitted rules/default.rules
        rules_file = bundle / "rules" / "default.rules"
        allow_res = subprocess.run(
            ["codex", "execpolicy", "check", "--pretty", "--rules", str(rules_file), "--", "git", "status"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(allow_res.returncode, 0, allow_res.stderr)
        self.assertIn('"decision": "allow"', allow_res.stdout)

        forbid_res = subprocess.run(
            [
                "codex",
                "execpolicy",
                "check",
                "--pretty",
                "--rules",
                str(rules_file),
                "--",
                "git",
                "commit",
                "-n",
                "-m",
                "x",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(forbid_res.returncode, 0, forbid_res.stderr)
        self.assertIn('"decision": "forbidden"', forbid_res.stdout)

        # 5. Empty rules file must also pass execpolicy check
        empty_bundle = self.tmpdir / "bundle-empty"
        emit_harness(HarnessSpec(), empty_bundle, vendor="claude")
        empty_check = subprocess.run(
            [
                "codex",
                "execpolicy",
                "check",
                "--pretty",
                "--rules",
                str(empty_bundle / "rules" / "default.rules"),
                "--",
                "git",
                "status",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(empty_check.returncode, 0, empty_check.stderr)

    def test_end_to_end_real_extractors_both_vendors_live_codex(self) -> None:
        """Exercise real extract_claude + extract_agy -> emit_harness -> codex 0.174.0."""
        claude_home = self.tmpdir / "fake-claude"
        gemini_home = self.tmpdir / "fake-gemini"
        agents_home = self.tmpdir / "fake-agents"
        project_dir = self.tmpdir / "fake-project"
        out_bundle = self.tmpdir / "e2e-both"

        # Minimal Claude user fixture
        claude_home.mkdir()
        (claude_home / "CLAUDE.md").write_text("Prefer pyright.\n", encoding="utf-8")
        (claude_home / "settings.json").write_text(
            json.dumps(
                {
                    "theme": "dark-ansi",
                    "permissions": {
                        "allow": ["Bash(git worktree:*)"],
                        "deny": ["Bash(git *--no-verify*)"],
                    },
                    "statusLine": {"type": "command", "command": "echo hi"},
                }
            ),
            encoding="utf-8",
        )
        # Minimal AGY user fixture
        (gemini_home / "config" / "rules").mkdir(parents=True)
        (gemini_home / "config" / "rules" / "concise.md").write_text(
            "---\ntrigger: always_on\n---\nBe concise.\n", encoding="utf-8"
        )
        (gemini_home / "policies").mkdir(parents=True)
        (gemini_home / "policies" / "main.toml").write_text(
            '[[rule]]\ntoolName = "run_shell_command"\ncommandPrefix = ["cat", "git status"]\ndecision = "allow"\npriority = 100\n',
            encoding="utf-8",
        )
        (agents_home / "skills" / "find-skills").mkdir(parents=True)
        (agents_home / "skills" / "find-skills" / "SKILL.md").write_text(
            "---\nname: find-skills\ndescription: Find skills\n---\nBody\n",
            encoding="utf-8",
        )
        # Minimal Project fixture
        (project_dir / ".claude" / "agents").mkdir(parents=True)
        (project_dir / "CLAUDE.md").write_text("Project instructions.\n", encoding="utf-8")
        (project_dir / ".claude" / "agents" / "lead.md").write_text(
            "---\nname: lead\ndescription: Project lead\nmodel: opus\ndisallowedTools: Edit, Write\n---\nCoordinate work.\n",
            encoding="utf-8",
        )
        (project_dir / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "serena": {"command": "serena", "args": ["start-mcp-server"]}
                    }
                }
            ),
            encoding="utf-8",
        )

        # Invoke real CLI create --vendor both --from <project> --include-user
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = cli.main(
                [
                    "create",
                    "--vendor",
                    "both",
                    "--from",
                    str(project_dir),
                    "--include-user",
                    "--claude-home",
                    str(claude_home),
                    "--gemini-home",
                    str(gemini_home),
                    "--agents-home",
                    str(agents_home),
                    "--output",
                    str(out_bundle),
                ]
            )
        self.assertEqual(rc, 0, err_buf.getvalue())
        self.assertTrue((out_bundle / "manifest.json").is_file())
        self.assertTrue((out_bundle / "hooks" / "policy-guard.py").is_file())
        self.assertTrue((out_bundle / "agents" / "lead.toml").is_file())
        self.assertTrue((out_bundle / "skills" / "find-skills").is_symlink())

        # Validate live with codex --strict-config and execpolicy check
        user_codex = self.tmpdir / "e2e-user-codex"
        user_codex.mkdir()
        rt = cli.prepare_runtime_home(out_bundle, user_codex)
        res_rt = self._run_codex_strict(rt, self.tmpdir)
        self.assertEqual(
            res_rt.returncode,
            0,
            f"e2e --strict-config failed:\nSTDOUT:\n{res_rt.stdout}\nSTDERR:\n{res_rt.stderr}",
        )
        ep = subprocess.run(
            [
                "codex",
                "execpolicy",
                "check",
                "--pretty",
                "--rules",
                str(out_bundle / "rules" / "default.rules"),
                "--",
                "git",
                "worktree",
                "list",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ep.returncode, 0, ep.stderr)
        self.assertIn('"decision": "allow"', ep.stdout)


if __name__ == "__main__":
    unittest.main()
