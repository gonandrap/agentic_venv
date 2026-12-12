"""Tests for portable single-file .harness.json snapshots, diffing, and Codex import/export."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from codex_harness import cli
from codex_harness.emitter import emit_harness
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
    UnmappedItem,
)
from codex_harness.snapshot import (
    SCHEMA_VERSION,
    compute_digest,
    diff_harness_files,
    load_harness_file,
    materialize_embedded_skill,
    save_harness_file,
    spec_to_dict,
)


def _rich_spec(skill_dir: Path) -> HarnessSpec:
    return HarnessSpec(
        model="gpt-6.2-sol",
        reasoning_effort="high",
        approval_policy="on-request",
        sandbox_mode="workspace-write",
        web_search="live",
        features={"memories": True},
        caveman_mode="full",
        instructions=[
            InstructionBlock("~/.claude/CLAUDE.md", "user", "Global Style", "Be terse."),
            InstructionBlock("CLAUDE.md", "project", "Repo Guide", "Run unittest."),
        ],
        skills=[
            SkillRef("alpha-skill", skill_dir, "project", "claude"),
        ],
        agents=[
            AgentSpec(
                name="reviewer",
                description="Reviews diffs",
                developer_instructions="Stay read-only.",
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
                justification="Read-only git",
                match=["git status"],
                not_match=["git push"],
                source="~/.gemini/policies/main.toml",
                scope="user",
            )
        ],
        bash_guards=[
            BashGuardRule(
                pattern="git *--no-verify*",
                reason="Do not bypass git hooks",
                source="~/.claude-contribution/settings.json",
                scope="user",
            ),
            BashGuardRule(
                pattern=r"^rm\s+-rf\s+/",
                reason="Do not delete root",
                source=".gemini/policies/shell.toml",
                scope="project",
                is_regex=True,
            ),
        ],
        hooks=[
            HookSpec(
                event="SessionStart",
                matcher="startup|resume",
                timeout=5,
                status_message="Activate caveman",
                source="caveman",
                scope="user",
                builtin_script="caveman-activate.py",
            )
        ],
        mcp_servers=[
            McpServerSpec(
                name="serena",
                transport="stdio",
                command="serena",
                args=["start-mcp-server"],
                cwd="/tmp",
                env_vars=["HOME"],
                enabled_tools=["find_symbol"],
                disabled_tools=["delete_file"],
                enabled=True,
                source=".mcp.json",
                scope="project",
            ),
            McpServerSpec(
                name="dev-docs",
                transport="http",
                url="https://developerknowledge.googleapis.com/mcp",
                env_http_headers={"X-Goog-Api-Key": "DEVELOPERKNOWLEDGE_API_KEY"},
                bearer_token_env_var="MY_TOKEN",
                source="plugin.json",
                scope="user",
            ),
        ],
        tui=TuiSpec(
            theme="ansi",
            status_line=["model-with-reasoning", "current-dir", "git-branch"],
            use_custom_statusline=True,
        ),
        unmapped=[
            UnmappedItem("claude", "project", "agent", "worker.isolation", "Unsupported")
        ],
    )


class TestSnapshotCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="codex-snapshot-"))
        self.skill_dir = self.tmpdir / "skills" / "alpha-skill"
        (self.skill_dir / "references").mkdir(parents=True)
        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: alpha-skill\ndescription: Alpha\n---\nHello alpha.\n",
            encoding="utf-8",
        )
        (self.skill_dir / "references" / "notes.md").write_text(
            "Reference notes.\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_round_trip_fidelity_and_deterministic_digest(self) -> None:
        spec = _rich_spec(self.skill_dir)
        snap_a = self.tmpdir / "a.harness.json"
        snap_b = self.tmpdir / "b.harness.json"

        payload_a = save_harness_file(
            spec,
            snap_a,
            source_meta={
                "vendor": "both",
                "project_dir": Path("/tmp/repo"),
                "include_user": ("instructions", "skills"),
                "exported_at": "2026-01-01T00:00:00+00:00",
            },
            embed_skills=True,
        )
        payload_b = save_harness_file(
            spec,
            snap_b,
            source_meta={
                "vendor": "both",
                "project_dir": Path("/tmp/repo"),
                "include_user": ("instructions", "skills"),
                "exported_at": "2026-12-31T23:59:59+00:00",
            },
            embed_skills=True,
        )

        # Volatile timestamp exported_at MUST NOT affect digest
        self.assertEqual(payload_a["schema_version"], SCHEMA_VERSION)
        self.assertEqual(payload_a["digest"], payload_b["digest"])
        self.assertEqual(
            payload_a["digest"],
            compute_digest(payload_a["spec"], payload_a["embedded_skills"]),
        )

        loaded_spec, meta, embedded = load_harness_file(snap_a)
        self.assertTrue(meta["digest_verified"])
        self.assertEqual(meta["digest"], payload_a["digest"])
        self.assertEqual(spec_to_dict(loaded_spec), spec_to_dict(spec.normalized()))
        self.assertEqual(
            set(embedded["alpha-skill"].keys()),
            {"SKILL.md", "references/notes.md"},
        )

        # Tampering with spec invalidates digest_verified
        tampered = json.loads(snap_a.read_text(encoding="utf-8"))
        tampered["spec"]["model"] = "gpt-6.2-astra"
        snap_tampered = self.tmpdir / "tampered.harness.json"
        snap_tampered.write_text(json.dumps(tampered), encoding="utf-8")
        _, meta_tampered, _ = load_harness_file(snap_tampered)
        self.assertFalse(meta_tampered["digest_verified"])

    def test_embed_skills_skips_binary_and_oversized_and_survives_source_deletion(self) -> None:
        (self.skill_dir / "binary.bin").write_bytes(b"\x89PNG\x00\x01\x02")
        (self.skill_dir / "huge.txt").write_text("x" * 2048, encoding="utf-8")

        spec = _rich_spec(self.skill_dir)
        snap_emb = self.tmpdir / "embedded.harness.json"
        snap_ref = self.tmpdir / "refonly.harness.json"

        save_harness_file(
            spec,
            snap_emb,
            source_meta={"vendor": "claude"},
            embed_skills=True,
            max_skill_file_bytes=512,
        )
        save_harness_file(
            spec,
            snap_ref,
            source_meta={"vendor": "claude"},
            embed_skills=False,
        )

        loaded_emb, meta_emb, emb_files = load_harness_file(snap_emb)
        self.assertIn("SKILL.md", emb_files["alpha-skill"])
        self.assertNotIn("binary.bin", emb_files["alpha-skill"])
        self.assertNotIn("huge.txt", emb_files["alpha-skill"])
        unmapped_items = {u.item: u.reason for u in loaded_emb.unmapped}
        self.assertIn("alpha-skill/binary.bin", unmapped_items)
        self.assertIn("alpha-skill/huge.txt", unmapped_items)

        _, _, ref_files = load_harness_file(snap_ref)
        self.assertEqual(ref_files, {})

        # Delete original skill source directory and verify embedded import still materializes cleanly!
        shutil.rmtree(self.skill_dir)
        out_dir = self.tmpdir / "materialized-bundle"
        emit_harness(
            loaded_emb,
            out_dir,
            vendor="claude",
            embedded_skills=emb_files,
            snapshot_digest=meta_emb["digest"],
            snapshot_source=meta_emb,
        )
        skill_out = out_dir / "skills" / "alpha-skill"
        self.assertTrue(skill_out.is_dir())
        self.assertFalse(skill_out.is_symlink())
        self.assertIn("Hello alpha.", (skill_out / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIn(
            "Reference notes.",
            (skill_out / "references" / "notes.md").read_text(encoding="utf-8"),
        )
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["snapshot_digest"], meta_emb["digest"])

    def test_path_traversal_rejected_on_materialize_and_emit(self) -> None:
        bad_paths = [
            "../escape.txt",
            "sub/../../escape.txt",
            "/etc/passwd",
            "\\windows\\bad.txt",
            "C:drive.txt",
        ]
        target = self.tmpdir / "safe-skill"
        for bad in bad_paths:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                materialize_embedded_skill(target, {bad: "evil"})

        # Also rejected during emit_harness(..., dry_run=True) before touching disk
        spec = _rich_spec(self.skill_dir)
        with self.assertRaises(ValueError):
            emit_harness(
                spec,
                self.tmpdir / "should-not-write",
                embedded_skills={"alpha-skill": {"../pwn.txt": "nope"}},
                dry_run=True,
            )

        # Malicious skill.name values must be rejected in BOTH embedded and symlink modes (and dry_run)
        victim_dir = self.tmpdir / "victim-dir"
        victim_dir.mkdir()
        (victim_dir / "keep.txt").write_text("do not delete", encoding="utf-8")

        bad_names = [
            "../../victim-dir",
            str(victim_dir),
            "nested/skill",
            "bad\\skill",
            "..",
            ".",
            "",
        ]
        for bad_name in bad_names:
            bad_spec = HarnessSpec(
                skills=[SkillRef(bad_name, self.skill_dir, "project", "claude")]
            )
            # Embedded mode (real + dry_run)
            for dry in (True, False):
                with self.assertRaises(ValueError, msg=f"Embedded should reject {bad_name!r}"):
                    emit_harness(
                        bad_spec,
                        self.tmpdir / "out-bad-emb",
                        embedded_skills={bad_name: {"SKILL.md": "pwn"}},
                        dry_run=dry,
                    )
                # Symlink mode (real + dry_run)
                with self.assertRaises(ValueError, msg=f"Symlink should reject {bad_name!r}"):
                    emit_harness(
                        bad_spec,
                        self.tmpdir / "out-bad-sym",
                        dry_run=dry,
                    )
        # Ensure victim_dir outside output_dir was completely untouched
        self.assertTrue((victim_dir / "keep.txt").is_file())

    def test_diff_detects_regressions_including_embedded_skill_edits(self) -> None:
        spec_a = _rich_spec(self.skill_dir)
        snap_a = self.tmpdir / "v1.harness.json"
        save_harness_file(spec_a, snap_a, source_meta={"vendor": "both"}, embed_skills=True)

        # Modify skill file text, add an agent, remove an MCP server, flip a feature, change TUI
        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: alpha-skill\ndescription: Alpha v2\n---\nUpdated skill body.\n",
            encoding="utf-8",
        )
        spec_b = _rich_spec(self.skill_dir)
        spec_b.agents.append(
            AgentSpec("builder", "Builds code", "Write clean Python.", scope="project")
        )
        spec_b.mcp_servers = [m for m in spec_b.mcp_servers if m.name != "dev-docs"]
        spec_b.features["memories"] = False
        spec_b.tui.use_custom_statusline = False
        spec_b.rules.append(RuleSpec(["ls"], "allow", justification="List files", scope="user"))

        snap_b = self.tmpdir / "v2.harness.json"
        save_harness_file(spec_b, snap_b, source_meta={"vendor": "both"}, embed_skills=True)

        # Identical diff
        same = diff_harness_files(snap_a, snap_a)
        self.assertTrue(same["digest_equal"])
        self.assertFalse(same["has_changes"])

        # Regression diff
        diff = diff_harness_files(snap_a, snap_b)
        self.assertFalse(diff["digest_equal"])
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["changes"]["skills"]["changed"], ["alpha-skill"])
        self.assertEqual(diff["changes"]["agents"]["added"], ["builder"])
        self.assertEqual(diff["changes"]["mcp_servers"]["removed"], ["dev-docs"])
        self.assertEqual(diff["changes"]["features"]["changed"], ["memories"])
        self.assertEqual(diff["changes"]["tui"]["changed"], ["use_custom_statusline"])
        self.assertEqual(len(diff["changes"]["rules"]["added"]), 1)


class TestSnapshotCliAndLiveCodex(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="codex-snapshot-cli-"))
        self.home_bundle = self.tmpdir / "bundle-home"
        self.home_bundle.mkdir()
        (self.home_bundle / "hooks").mkdir()
        for hook_py in sorted((REPO_ROOT / "hooks").glob("*.py")):
            shutil.copy2(hook_py, self.home_bundle / "hooks" / hook_py.name)
        (self.home_bundle / "hooks" / "hooks.json").write_text('{"hooks": {}}\n', encoding="utf-8")
        (self.home_bundle / "statusline").mkdir()
        shutil.copy2(
            REPO_ROOT / "statusline" / "server.py",
            self.home_bundle / "statusline" / "server.py",
        )
        for sub in ("profiles", "user-promote", "rules", "agents", "skills"):
            (self.home_bundle / sub).mkdir()

        self.user_codex = self.tmpdir / "user-codex"
        self.user_codex.mkdir()

        # Synthetic Claude + AGY fixtures
        self.claude_home = self.tmpdir / "claude-home"
        self.claude_home.mkdir()
        (self.claude_home / "CLAUDE.md").write_text("Prefer pyright.\n", encoding="utf-8")
        (self.claude_home / "settings.json").write_text(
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

        self.proj = self.tmpdir / "my-proj"
        (self.proj / ".claude" / "skills" / "shipit").mkdir(parents=True)
        (self.proj / ".claude" / "skills" / "shipit" / "SKILL.md").write_text(
            "---\nname: shipit\ndescription: Ship workflow\n---\nRun tests and ship.\n",
            encoding="utf-8",
        )
        (self.proj / "CLAUDE.md").write_text("Project instructions.\n", encoding="utf-8")

        self.target_repo = self.tmpdir / "target-repo"
        self.target_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.target_repo)], check=True)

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

    def test_cli_export_diff_import_and_live_codex_strict_config(self) -> None:
        snap1 = self.tmpdir / "bench-v1.harness.json"
        snap2 = self.tmpdir / "bench-v2.harness.json"

        # 1. Export v1
        rc, out, err = self._run_cli(
            [
                "export",
                "--vendor",
                "claude",
                "--from",
                str(self.proj),
                "--include-user",
                "--claude-home",
                str(self.claude_home),
                "--output",
                str(snap1),
            ]
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue(snap1.is_file())
        self.assertIn("embedded_skills: 1", out)

        # 2. Mutate skill and export v2, then diff (--json and text)
        (self.proj / ".claude" / "skills" / "shipit" / "SKILL.md").write_text(
            "---\nname: shipit\ndescription: Ship workflow v2\n---\nRun tests + lint.\n",
            encoding="utf-8",
        )
        rc, _, err = self._run_cli(
            [
                "export",
                "--vendor",
                "claude",
                "--from",
                str(self.proj),
                "--include-user",
                "--claude-home",
                str(self.claude_home),
                "--output",
                str(snap2),
            ]
        )
        self.assertEqual(rc, 0, err)

        rc, diff_json_out, err = self._run_cli(
            ["diff", str(snap1), str(snap2), "--json"]
        )
        self.assertEqual(rc, 0, err)
        diff_data = json.loads(diff_json_out)
        self.assertFalse(diff_data["digest_equal"])
        self.assertEqual(diff_data["changes"]["skills"]["changed"], ["shipit"])

        rc, diff_txt_out, _ = self._run_cli(["diff", str(snap1), str(snap2)])
        self.assertEqual(rc, 0)
        self.assertIn("~ shipit", diff_txt_out)

        # 3. Delete original source project, then import v1 + attach + trust
        shutil.rmtree(self.proj)
        rc, imp_out, err = self._run_cli(
            [
                "import",
                str(snap1),
                "--name",
                "bench-v1",
                "--attach",
                str(self.target_repo),
                "--trust",
            ]
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("verified", imp_out)

        imported_bundle = self.home_bundle / "harnesses" / "bench-v1"
        self.assertTrue((imported_bundle / "skills" / "shipit" / "SKILL.md").is_file())
        self.assertFalse((imported_bundle / "skills" / "shipit").is_symlink())
        self.assertTrue((self.target_repo / ".codex" / "config.toml").is_file())

        # Inspect shows snapshot digest
        rc, insp_out, _ = self._run_cli(["inspect", "bench-v1"])
        self.assertEqual(rc, 0)
        self.assertIn("digest:", insp_out)

        # 4. Live Codex 0.174.0 --strict-config & execpolicy check on imported harness
        if shutil.which("codex"):
            rt = cli.prepare_runtime_home(imported_bundle, self.user_codex)
            env = os.environ.copy()
            env["CODEX_HOME"] = str(rt)
            res = subprocess.run(
                ["codex", "app-server", "--strict-config", "--print-startup-config"],
                cwd=str(self.tmpdir),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            ep = subprocess.run(
                [
                    "codex",
                    "execpolicy",
                    "check",
                    "--pretty",
                    "--rules",
                    str(imported_bundle / "rules" / "default.rules"),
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
