"""Unit and real-filesystem integration tests for models, VendorAdapter, and utils/."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
import tomlkit
from pydantic import ValidationError

from conftest import git_run
from port_session.adapters.base import VendorAdapter
from port_session.models import (
    CompactionCheckpoint,
    DiagnosticWarning,
    EnvironmentBundle,
    EnvWriteResult,
    ExitCode,
    GitRoots,
    GitWorktreeState,
    HookItem,
    IRAssistantStep,
    IRToolPair,
    IRTurn,
    LivenessReport,
    ManifestEnvItem,
    ManifestV2,
    MCPServerItem,
    MemoryItem,
    MutationRecord,
    PermissionProfile,
    PermissionRule,
    PluginItem,
    PortIds,
    PortOptions,
    PortResult,
    PortSessionError,
    RollbackJournalV2,
    RuleItem,
    SessionIR,
    SessionSummary,
    SessionWriteResult,
    SkillItem,
    SourceDispositionJournal,
    StrictModel,
    SubagentItem,
    TaskChecklistItem,
    WorktreeJournal,
)
from port_session.utils.frontmatter import (
    emit_frontmatter,
    expand_brace_globs,
    parse_frontmatter,
    render_frontmatter,
    strip_markdown_fence,
    upsert_markdown_fence,
)
from port_session.utils.paths import (
    atomic_write_0600,
    canon_path,
    canonical_path,
    derive_port_ids,
    encode_claude_project_slug,
    ensure_dir_0700,
    find_claude_project_dirs,
    generate_uuid4,
    generate_uuid7,
    git_exclude_remove,
    git_exclude_upsert,
    resolve_git_roots,
    sqlite_ro_backup,
    uuid4_str,
    uuid7_str,
)
from port_session.utils.redact import (
    SEC_ENV_ASSIGN_RE,
    externalize_and_scrub_ir,
    externalize_blobs,
    is_high_entropy_secret_candidate,
    scrub_ir_leaves,
    scrub_text,
    shannon_entropy,
)
from port_session.utils.toml_merge import (
    merge_codex_4layer,
    merge_codex_4layer_config,
    remove_ported_toml_keys,
    upsert_codex_project_trust,
)


# ---------------------------------------------------------------------------
# 1. Hermetic Environment Fixture Verification
# ---------------------------------------------------------------------------


def test_hermetic_env_isolates_home_and_cli_shims(hermetic_env: dict[str, Path], tmp_path: Path) -> None:
    assert Path.home() == hermetic_env["home"]
    assert str(tmp_path) in os.environ["HOME"]
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(hermetic_env["claude_dir"])
    assert os.environ["CODEX_HOME"] == str(hermetic_env["codex_dir"])
    assert os.environ["CLAUDE_CODE_TMPDIR"] == str(hermetic_env["claude_tmpdir"])
    assert os.environ["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"
    assert os.environ["GIT_AUTHOR_NAME"] == "ps"
    assert os.environ["GIT_COMMITTER_NAME"] == "ps"
    assert os.environ["ANTIGRAVITY_LS_ADDRESS"] == ""

    for cli_name, expected_sub in (
        ("claude", "2.1."),
        ("codex", "0.174.0"),
        ("agy", "1.5.29"),
    ):
        resolved = shutil.which(cli_name)
        assert resolved == str(hermetic_env["mock_bin"] / cli_name)
        out = subprocess.check_output([resolved, "--version"], text=True)
        assert expected_sub in out


# ---------------------------------------------------------------------------
# 2. Canonical IR, StrictModel, ManifestV2, RollbackJournalV2, & Exceptions
# ---------------------------------------------------------------------------


def test_strict_models_reject_extra_fields_and_roundtrip_wire_payloads() -> None:
    all_model_classes = [
        PortIds,
        DiagnosticWarning,
        SessionSummary,
        LivenessReport,
        IRToolPair,
        IRAssistantStep,
        IRTurn,
        CompactionCheckpoint,
        TaskChecklistItem,
        SessionIR,
        GitRoots,
        GitWorktreeState,
        RuleItem,
        MemoryItem,
        SkillItem,
        SubagentItem,
        HookItem,
        MCPServerItem,
        PluginItem,
        PermissionRule,
        PermissionProfile,
        EnvironmentBundle,
        PortOptions,
        ManifestEnvItem,
        SessionWriteResult,
        EnvWriteResult,
        ManifestV2,
        PortResult,
        WorktreeJournal,
        SourceDispositionJournal,
        MutationRecord,
        RollbackJournalV2,
    ]
    assert len(all_model_classes) == 32
    for cls in all_model_classes:
        assert issubclass(cls, StrictModel)
        schema = cls.model_json_schema()
        assert schema.get("additionalProperties") is False

    with pytest.raises(ValidationError):
        PortOptions.model_validate({"cwd_realpath": "/tmp/repo", "unknown_flag": True})

    with pytest.raises(ValidationError):
        IRToolPair.model_validate({"call_id": "call_1", "tool_name": "Bash", "bogus": 123})

    # Verbatim SPEC-03 §1.2 ManifestV2 wire JSON payload
    manifest_wire = json.dumps(
        {
            "schema_version": 2,
            "port_id": "ps-4f2a",
            "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
            "direction": "agy->codex",
            "created_at": "2026-12-11T19:15:00Z",
            "source": {
                "vendor": "agy",
                "cli_version": "1.5.29",
                "session_id": "7b401ce9-10e1-4ea0-baa2-678179370b4b",
                "disposition": "keep",
            },
            "target": {
                "vendor": "codex",
                "cli_version": "0.174.0",
                "session_id": "0193b5e2-7c45-7d00-8111-9a8b7c6d5e4f",
                "target_cwd": "/Users/dev/repo/.worktrees/port-ps-4f2a",
            },
            "strategy_requested": "hybrid",
            "strategy_executed": "hybrid",
            "fallback_reason": None,
            "rolled_back": False,
            "counts": {
                "ir_turns": 28,
                "injected_turns": 14,
                "repaired_dangling_tools": 1,
                "externalized_blobs": 3,
                "redactions": 2,
                "dropped_events": 0,
            },
            "redaction_disabled": False,
            "environment_items": [
                {
                    "category": "mcp_server",
                    "logical_name": "github",
                    "source_scope": "project",
                    "target_scope": "workspace_config",
                    "source_digest_sha256": "a1b2c3",
                    "target_rel_path": ".codex/config.toml",
                    "status": "ported",
                    "warning_codes": [],
                }
            ],
            "degradation_codes": ["WARN_DANGLING_TOOL_REPAIRED"],
            "digests": {
                "capsule_sha256": "e3b0c442",
                "session_ir_sha256": "8f434346",
                "target_ledger_sha256": "2c26b46b",
            },
        }
    )
    manifest = ManifestV2.model_validate_json(manifest_wire)
    assert manifest == ManifestV2.model_validate_json(manifest.model_dump_json())

    # Verbatim SPEC-01 §3.3 + SPEC-02 §1.4 RollbackJournalV2 wire JSON payload
    rollback_wire = json.dumps(
        {
            "schema_version": 2,
            "port_uuid": "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
            "port_id": "ps-4f2a",
            "lifecycle_state": "COMPLETED",
            "created_at": "2026-12-11T19:15:00Z",
            "agy_plugin_ids": ["ps-4f2a", "pv-4f2a"],
            "source_vendor": "claude",
            "target_vendor": "codex",
            "workdir_realpath": "/Users/alice/repo/.worktrees/port-ps-4f2a",
            "git_exclude_path": "/Users/alice/repo/.git/info/exclude",
            "git_worktree": {
                "mode": "new",
                "created_worktree_path": "/Users/alice/repo/.worktrees/port-ps-4f2a",
                "created_branch": "port/ps-4f2a/feat/auth",
                "post_clone_porcelain_sha256": "8f31c9",
            },
            "source_disposition": {
                "session_id": "31f3f224-f440-41ac-9244-b27ff054116d",
                "source_cwd_realpath": "/Users/alice/repo",
                "mode": "archive",
                "was_active": False,
                "backup_dir": "/Users/alice/.port_session/archives/0193b5e2/backup/source",
                "archived_source_dir": "/Users/alice/.port_session/archived-sources/claude/31f3f224",
                "target_session_id": "0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
            },
            "created_dirs": ["/Users/alice/repo/.worktrees/port-ps-4f2a/.codex"],
            "mutations": [
                {
                    "abs_path": "/Users/alice/.codex/config.toml",
                    "existed_before": True,
                    "action": "toml_merge",
                    "tracked_key_paths": [["projects", "/Users/gonzalo.raposo/repo"]],
                    "array_match_substr": "codex-wt-gate-",
                    "pre_sha256": "aaa",
                    "post_sha256": "bbb",
                    "pre_mode": 384,
                    "backup_rel_path": "backups/001_config.toml.bak",
                }
            ],
        }
    )
    journal = RollbackJournalV2.model_validate_json(rollback_wire)
    assert journal.mutations[0].tracked_key_paths == [["projects", "/Users/gonzalo.raposo/repo"]]
    assert journal == RollbackJournalV2.model_validate_json(journal.model_dump_json())


def test_exit_codes_and_port_session_error_attributes() -> None:
    assert int(ExitCode.SUCCESS) == 0
    assert int(ExitCode.INTERNAL_ERROR) == 1
    assert int(ExitCode.PREFLIGHT_BLOCKED) == 2
    assert int(ExitCode.AUTO_ROLLED_BACK) == 3

    partial_res = PortResult(exit_code=ExitCode.AUTO_ROLLED_BACK, error_code="ERR_TARGET_VALIDATION_FAILED")
    err = PortSessionError(
        "ERR_TARGET_VALIDATION_FAILED",
        "Target ledger failed invariant check",
        exit_code=ExitCode.AUTO_ROLLED_BACK,
        result=partial_res,
    )
    assert err.code == "ERR_TARGET_VALIDATION_FAILED"
    assert err.message == "Target ledger failed invariant check"
    assert err.exit_code == ExitCode.AUTO_ROLLED_BACK
    assert err.result == partial_res
    assert "ERR_TARGET_VALIDATION_FAILED" in str(err)


# ---------------------------------------------------------------------------
# 3. VendorAdapter Protocol (Runtime Checkable Without transactions.py)
# ---------------------------------------------------------------------------


def test_vendor_adapter_protocol_runtime_checkable() -> None:
    class DummyAdapter:
        vendor = "claude"

        def detect_cli_version(self) -> str | None:
            return "2.1.7"

        def discover_sessions(
            self, cwd_realpath: str | None, include_all: bool = False, include_exec: bool = False
        ) -> list[SessionSummary]:
            return []

        def check_liveness(self, session_id: str, ledger_path: str | None = None) -> LivenessReport:
            return LivenessReport(status="IDLE")

        def backup_source(self, session_id: str, backup_dir: Path, allow_active: bool = False) -> dict[str, Any]:
            return {}

        def read_session(
            self, session_id: str, backup_dir: Path | None = None, allow_active: bool = False
        ) -> tuple[SessionIR, list[DiagnosticWarning]]:
            raise NotImplementedError

        def read_environment(
            self, session_ir: SessionIR, src_roots: GitRoots, opts: PortOptions
        ) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]:
            raise NotImplementedError

        def write_environment(
            self, bundle: EnvironmentBundle, dst_roots: GitRoots, target_cwd: str, ids: PortIds, tx: Any, opts: PortOptions
        ) -> EnvWriteResult:
            return EnvWriteResult()

        def write_session(
            self,
            scrubbed_ir: SessionIR,
            tail_turns: list[IRTurn],
            capsule_md: str,
            capsule_path: Path,
            target_wt: str,
            target_cwd: str,
            ids: PortIds,
            tx: Any,
            opts: PortOptions,
        ) -> SessionWriteResult:
            raise NotImplementedError

        def validate_target(
            self,
            session_res: SessionWriteResult,
            env_res: EnvWriteResult,
            capsule_path: Path,
            target_wt: str,
            target_cwd: str,
        ) -> None:
            return None

        def build_launch_command(
            self,
            session_ir: SessionIR,
            session_res: SessionWriteResult,
            env_res: EnvWriteResult,
            capsule_path: Path,
            target_cwd: str,
            ids: PortIds,
            opts: PortOptions,
        ) -> list[str]:
            return []

        def cleanup_target_session(self, journal: RollbackJournalV2, force: bool = False) -> list[DiagnosticWarning]:
            return []

        def dispose_source(
            self, session_id: str, mode: str, archived_sources_root: Path, opts: PortOptions
        ) -> tuple[str | None, list[DiagnosticWarning]]:
            return (None, [])

        def restore_source(
            self, disp: SourceDispositionJournal, strict_db_restore: bool = False
        ) -> list[DiagnosticWarning]:
            return []

    assert isinstance(DummyAdapter(), VendorAdapter)
    assert not isinstance(object(), VendorAdapter)


# ---------------------------------------------------------------------------
# 4. utils/paths.py: Realpath, Git Roots (All 5 Cases), Excludes, Slugs, IDs, SQLite
# ---------------------------------------------------------------------------


def test_canonical_path_resolves_symlinks(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_workspace"
    real_dir.mkdir()
    link_dir = tmp_path / "symlink_workspace"
    link_dir.symlink_to(real_dir)

    assert canonical_path(link_dir) == os.path.realpath(real_dir)
    assert canon_path(str(link_dir)) == os.path.realpath(real_dir)


def test_resolve_git_roots_all_five_topologies(tmp_path: Path) -> None:
    # Case 5: Non-git plain directory
    plain = tmp_path / "plain_dir"
    plain.mkdir()
    plain_roots = resolve_git_roots(str(plain))
    real_plain = os.path.realpath(plain)
    assert plain_roots == GitRoots(
        is_git=False,
        git_dir=None,
        common_dir=None,
        worktree_root=real_plain,
        main_checkout_root=real_plain,
        common_repo_id_path=real_plain,
        case_kind="non_git",
    )

    # Case 1a: Standard repository (and nested subdir)
    repo = tmp_path / "std_repo"
    (repo / "packages" / "api").mkdir(parents=True)
    git_run(repo, "init", "-b", "main")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    git_run(repo, "add", "README.md")
    git_run(repo, "commit", "-m", "init")

    real_repo = os.path.realpath(repo)
    std_roots = resolve_git_roots(str(repo / "packages" / "api"))
    assert std_roots.is_git is True
    assert std_roots.case_kind == "standard_or_linked"
    assert std_roots.worktree_root == real_repo
    assert std_roots.main_checkout_root == real_repo
    assert std_roots.common_repo_id_path == real_repo

    # Case 1b: Linked worktree of non-bare repository (.git is a regular file!)
    linked_wt = tmp_path / "linked_wt"
    git_run(repo, "worktree", "add", "-b", "feat/wt", str(linked_wt))
    assert (linked_wt / ".git").is_file()
    real_linked = os.path.realpath(linked_wt)
    wt_roots = resolve_git_roots(str(linked_wt))
    assert wt_roots.is_git is True
    assert wt_roots.case_kind == "standard_or_linked"
    assert wt_roots.worktree_root == real_linked
    assert wt_roots.main_checkout_root == real_repo
    assert wt_roots.common_repo_id_path == real_repo
    assert wt_roots.git_dir != wt_roots.common_dir

    # Case 2: Git submodule (.git points to <super>/.git/modules/<sub>)
    sub_src = tmp_path / "sub_src"
    sub_src.mkdir()
    git_run(sub_src, "init", "-b", "main")
    (sub_src / "lib.py").write_text("x = 1\n", encoding="utf-8")
    git_run(sub_src, "add", "lib.py")
    git_run(sub_src, "commit", "-m", "sub init")

    git_run(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(sub_src), "vendor/sub")
    sub_checkout = repo / "vendor" / "sub"
    real_sub = os.path.realpath(sub_checkout)
    sub_roots = resolve_git_roots(str(sub_checkout))
    assert sub_roots.is_git is True
    assert sub_roots.case_kind == "submodule"
    assert sub_roots.git_dir == sub_roots.common_dir
    assert sub_roots.worktree_root == real_sub
    assert sub_roots.main_checkout_root == real_sub
    assert sub_roots.common_repo_id_path == real_sub

    # Case 3: Linked worktree of a bare repository
    bare_repo = tmp_path / "srv" / "project.git"
    bare_repo.parent.mkdir(parents=True)
    git_run(tmp_path, "clone", "--bare", str(repo), str(bare_repo))
    bare_wt1 = tmp_path / "srv" / "wt-main"
    bare_wt2 = tmp_path / "srv" / "wt-feature"
    git_run(bare_repo, "worktree", "add", "-b", "wt-main-br", str(bare_wt1))
    git_run(bare_repo, "worktree", "add", "-b", "wt-feat-br", str(bare_wt2))

    real_bare = os.path.realpath(bare_repo)
    real_wt2 = os.path.realpath(bare_wt2)
    bare_roots = resolve_git_roots(str(bare_wt2))
    assert bare_roots.is_git is True
    assert bare_roots.case_kind == "bare_linked"
    assert bare_roots.worktree_root == real_wt2
    assert bare_roots.main_checkout_root == real_wt2
    assert bare_roots.common_repo_id_path == real_bare

    # Case 3b: Non-bare repository with --separate-git-dir + linked worktree
    sep_git = tmp_path / "srv" / "sep_gitdir"
    sep_primary = tmp_path / "srv" / "sep_primary"
    sep_linked = tmp_path / "srv" / "sep_linked"
    sep_primary.mkdir(parents=True)
    git_run(sep_primary, "init", "--separate-git-dir", str(sep_git), "-b", "main")
    (sep_primary / "a.txt").write_text("sep\n", encoding="utf-8")
    git_run(sep_primary, "add", "a.txt")
    git_run(sep_primary, "commit", "-m", "sep init")
    git_run(sep_primary, "worktree", "add", "-b", "sep-feat", str(sep_linked))
    # Without core.worktree, falls back safely to toplevel rather than raw gitdir
    sep_roots_no_cw = resolve_git_roots(str(sep_linked))
    assert sep_roots_no_cw.main_checkout_root == os.path.realpath(sep_linked)
    # With core.worktree configured, resolves primary checkout path
    git_run(sep_primary, "config", "core.worktree", str(sep_primary))
    sep_roots = resolve_git_roots(str(sep_linked))
    assert sep_roots.case_kind == "bare_linked"
    assert sep_roots.worktree_root == os.path.realpath(sep_linked)
    assert sep_roots.main_checkout_root == os.path.realpath(sep_primary)
    assert sep_roots.common_repo_id_path == os.path.realpath(sep_git)


def test_resolve_git_roots_and_subdir_exclude_byte_clean_remove(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    (repo / "packages" / "api").mkdir(parents=True)
    git_run(repo, "init", "-b", "main")
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    git_run(repo, "add", "README.md")
    git_run(repo, "commit", "-m", "init")

    # Seed custom pre-existing info/exclude content
    raw_excl_path = Path(git_run(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    orig_exclude_bytes = "# existing repo exclude comment\n*.local.bak\n"
    raw_excl_path.parent.mkdir(parents=True, exist_ok=True)
    raw_excl_path.write_text(orig_exclude_bytes, encoding="utf-8")

    # Upsert from linked worktree / monorepo subdir
    wt = tmp_path / "wt_linked"
    git_run(repo, "worktree", "add", "-b", "feat/sub", str(wt))
    excl = git_exclude_upsert(
        str(wt / "packages" / "api"),
        "ps-4f2a",
        ["packages/api/.port_session/", "/.worktrees/"],
    )
    assert excl is not None
    content_after_first = Path(excl).read_text(encoding="utf-8")
    assert "# BEGIN PORT-SESSION-EXCLUDE:ps-4f2a" in content_after_first
    assert "/packages/api/.port_session/" in content_after_first
    assert "/.worktrees/" in content_after_first
    assert "# END PORT-SESSION-EXCLUDE:ps-4f2a" in content_after_first

    # Idempotent re-upsert for ps-4f2a + concurrent worktree ps-9b1c
    git_exclude_upsert(str(wt / "packages" / "api"), "ps-4f2a", ["packages/api/.port_session/", "/.worktrees/"])
    assert Path(excl).read_text(encoding="utf-8").count("BEGIN PORT-SESSION-EXCLUDE:ps-4f2a") == 1

    git_exclude_upsert(str(wt), "ps-9b1c", ["/.port_session/"])
    git_exclude_remove(excl, "ps-4f2a")
    mid_content = Path(excl).read_text(encoding="utf-8")
    assert "ps-4f2a" not in mid_content
    assert "# BEGIN PORT-SESSION-EXCLUDE:ps-9b1c" in mid_content

    git_exclude_remove(excl, "ps-9b1c")
    assert Path(excl).read_text(encoding="utf-8") == orig_exclude_bytes

    # Non-git directory returns None cleanly
    non_git = tmp_path / "plain"
    non_git.mkdir()
    assert git_exclude_upsert(str(non_git), "ps-4f2a", ["/.port_session/"]) is None


def test_claude_project_slug_and_long_path_discovery(tmp_path: Path) -> None:
    assert encode_claude_project_slug("/") == "-"
    assert encode_claude_project_slug("/Users/gonzalo.raposo/repo/") == "-Users-gonzalo-raposo-repo"

    claude_dir = tmp_path / "claude_cfg"
    projects = claude_dir / "projects"
    projects.mkdir(parents=True)

    # Short path <= 200 chars
    short_cwd = "/Users/alice/my_project"
    short_slug = encode_claude_project_slug(short_cwd)
    short_dir = projects / short_slug
    short_dir.mkdir()
    assert find_claude_project_dirs(claude_dir, short_cwd) == [short_dir]

    # Long path > 200 chars with two sibling hashed directories sharing the 200-char prefix
    prefix_seg = "/Users/alice/" + ("deep_nested_workspace_segment_" * 8)
    long_cwd_a = prefix_seg + "/service_alpha"
    long_cwd_b = prefix_seg + "/service_bravo"
    slug_a = encode_claude_project_slug(long_cwd_a)
    assert len(slug_a) > 200

    dir_a_idx = projects / f"{slug_a[:200]}-1111aaaa"
    dir_a_jsonl = projects / f"{slug_a[:200]}-2222bbbb"
    dir_b_other = projects / f"{slug_a[:200]}-3333cccc"
    for d in (dir_a_idx, dir_a_jsonl, dir_b_other):
        d.mkdir()

    # Match via sessions-index.json projectPath
    (dir_a_idx / "sessions-index.json").write_text(
        json.dumps({"version": 1, "projectPath": long_cwd_a, "entries": []}),
        encoding="utf-8",
    )
    # Match via last "user" JSONL record cwd when sessions-index.json is absent
    (dir_a_jsonl / "sess-1.jsonl").write_text(
        json.dumps({"type": "user", "cwd": long_cwd_a, "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    # Neighbor project with different cwd MUST be excluded
    (dir_b_other / "sessions-index.json").write_text(
        json.dumps({"version": 1, "projectPath": long_cwd_b, "entries": []}),
        encoding="utf-8",
    )

    matched = find_claude_project_dirs(claude_dir, long_cwd_a)
    assert set(matched) == {dir_a_idx, dir_a_jsonl}


def test_uuid_generators_and_derive_port_ids_collision_widening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    u7_a = generate_uuid7()
    u7_b = uuid7_str()
    u4 = generate_uuid4()
    u4_alias = uuid4_str()

    parsed_u7 = uuid.UUID(u7_a)
    assert parsed_u7.version == 7
    assert parsed_u7.variant == uuid.RFC_4122
    assert u7_a == u7_a.lower()
    assert uuid.UUID(u7_b).version == 7
    assert uuid.UUID(u4).version == 4
    assert uuid.UUID(u4_alias).version == 4

    wt_root = tmp_path / "repo"
    wt_root.mkdir()
    real_wt = os.path.realpath(wt_root)
    roots = GitRoots(
        is_git=True,
        git_dir=f"{real_wt}/.git",
        common_dir=f"{real_wt}/.git",
        worktree_root=real_wt,
        main_checkout_root=real_wt,
        common_repo_id_path=real_wt,
        case_kind="standard_or_linked",
    )
    codex_home = tmp_path / "codex_home"
    agy_cfg = tmp_path / "agy_cfg"
    codex_home.mkdir()
    agy_cfg.mkdir()

    # Deterministic UUIDv7 sequence to verify [20:24] -> [20:25] widening AND target_session_id versions
    fixed_port_uuid = "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1"
    fixed_target_u7 = "0193b5e2-7c41-7000-8000-abcdef012345"
    seq = iter([fixed_port_uuid, fixed_target_u7])
    monkeypatch.setattr("port_session.utils.paths.generate_uuid7", lambda: next(seq))

    ids_codex = derive_port_ids(roots, "codex", None, codex_home, agy_cfg)
    assert ids_codex.port_uuid == fixed_port_uuid
    assert ids_codex.hex_token == "4f2a"
    assert ids_codex.port_id == "ps-4f2a"
    assert ids_codex.agy_pv_id == "pv-4f2a"
    assert ids_codex.agy_pu_id == "pu-4f2a"
    assert ids_codex.target_session_id == fixed_target_u7
    assert uuid.UUID(ids_codex.target_session_id).version == 7

    # Simulate collision on codex_home/ps-4f2a.config.toml and verify widening to 5-hex (<= 8 chars total) + UUIDv4 for claude
    (codex_home / "ps-4f2a.config.toml").write_text("# existing\n", encoding="utf-8")
    monkeypatch.setattr("port_session.utils.paths.generate_uuid7", lambda: fixed_port_uuid)
    ids_claude = derive_port_ids(roots, "claude", None, codex_home, agy_cfg)
    assert ids_claude.hex_token == "4f2a1"
    assert ids_claude.port_id == "ps-4f2a1"
    assert len(ids_claude.port_id) <= 8
    assert len(ids_claude.agy_pv_id) <= 8
    assert len(ids_claude.agy_pu_id) <= 8
    assert uuid.UUID(ids_claude.target_session_id).version == 4


def test_file_modes_0700_0600_and_sqlite_ro_backup(tmp_path: Path) -> None:
    sec_dir = ensure_dir_0700(tmp_path / "nested" / "archive")
    assert stat.S_IMODE(sec_dir.stat().st_mode) == 0o700

    secret_file = sec_dir / "session_ir.json"
    digest = atomic_write_0600(secret_file, '{"ok": true}\n')
    assert digest == hashlib.sha256(b'{"ok": true}\n').hexdigest()
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600

    # Create a real WAL-mode SQLite database with an active open writer connection
    db_path = tmp_path / "state_5.sqlite"
    writer = sqlite3.connect(str(db_path))
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT)")
    writer.execute("INSERT INTO threads VALUES ('t-1', 'Porting session')")
    writer.commit()

    mem_conn = sqlite_ro_backup(db_path)
    rows = mem_conn.execute("SELECT id, title FROM threads").fetchall()
    assert rows == [("t-1", "Porting session")]
    mem_conn.close()
    writer.close()


# ---------------------------------------------------------------------------
# 5. utils/redact.py: Secret Scrubbing, Entropy Classifier, & >16KB / Media Blobs
# ---------------------------------------------------------------------------


def test_scrub_and_blob_externalizer_preserves_ids_and_skips_double_redaction(tmp_path: Path) -> None:
    # Exact Task 1 Step 1 contract: n == 1 (no double redaction of [REDACTED:...]), preserves MAX_TOKENS & toolu_ IDs
    raw_sample = (
        "MAX_TOKENS=4096\n"
        "API_KEY=sk-ant-api03-1234567890abcdefghijkl\n"
        "ID=toolu_01AbCdEfGhIjKlMnOpQrStUv"
    )
    clean, n = scrub_text(raw_sample)
    assert n == 1
    assert "MAX_TOKENS=4096" in clean
    assert "[REDACTED:ANTHROPIC_KEY]" in clean
    assert "toolu_01AbCdEfGhIjKlMnOpQrStUv" in clean

    # Idempotent second pass MUST yield 0 additional redactions
    clean_again, n_again = scrub_text(clean)
    assert n_again == 0
    assert clean_again == clean


def test_scrub_text_positive_and_negative_matrix() -> None:
    secrets_doc = "\n".join(
        [
            "openai: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
            "github: ghp_0123456789abcdefghijklmnopqrstuvwxyzABCD",
            "google: AIzaSyA1234567890abcdefghijklmnopqrstuv",
            "aws_real: AKIA1234567890ABCDEF",
            "aws_example: AKIAIOSFODNN7EXAMPLE",
            "hdr: Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
            "hdr_var: Authorization: Bearer ${MCP_TOKEN}",
            "url: https://admin:s3cr3tP@ssw0rd@db.internal.local:5432/app",
            "  export CLIENT_SECRET=my_custom_secret_val_99",
            "TOKEN_BUDGET=8000",
            "SECRET_PATH=/etc/ssl/cert.pem",
            "API_KEY=${API_KEY}",
            'PASSWORD=""',
            "ACCESS_KEY=os.environ['AWS_KEY']",
            'high_ent: webhookSigningKey = "Xz9!qR4#mK8$vP2&nL7*wB5^jT1@yH6%"',
            "pem:\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n-----END OPENSSH PRIVATE KEY-----",
        ]
    )
    scrubbed, count = scrub_text(secrets_doc)
    assert "[REDACTED:OPENAI_KEY]" in scrubbed
    assert "[REDACTED:GITHUB_TOKEN]" in scrubbed
    assert "[REDACTED:GOOGLE_CREDENTIAL]" in scrubbed
    assert "[REDACTED:AWS_ACCESS_KEY]" in scrubbed
    assert "AKIAIOSFODNN7EXAMPLE" in scrubbed  # AWS docs example preserved!
    assert "Authorization: Bearer [REDACTED:AUTH_SECRET]" in scrubbed
    assert "Authorization: Bearer ${MCP_TOKEN}" in scrubbed  # Template var preserved!
    assert "https://[REDACTED:AUTH_SECRET]db.internal.local:5432/app" in scrubbed
    assert "CLIENT_SECRET=[REDACTED:ENV_SECRET]" in scrubbed
    assert "TOKEN_BUDGET=8000" in scrubbed
    assert "SECRET_PATH=/etc/ssl/cert.pem" in scrubbed
    assert "API_KEY=${API_KEY}" in scrubbed
    assert 'PASSWORD=""' in scrubbed
    assert "ACCESS_KEY=os.environ['AWS_KEY']" in scrubbed
    assert "[REDACTED:HIGH_ENTROPY]" in scrubbed
    assert "[REDACTED:PRIVATE_KEY]" in scrubbed
    assert count == 9

    # Entropy classifier invariants
    assert shannon_entropy("aaaaaa") == 0.0
    assert is_high_entropy_secret_candidate("Xz9!qR4#mK8$vP2&nL7*wB5^jT1@yH6%") is True
    assert is_high_entropy_secret_candidate("toolu_01AbCdEfGhIjKlMnOpQrStUvWxYz") is False
    assert is_high_entropy_secret_candidate("msg_01AbCdEfGhIjKlMnOpQrStUvWxYz") is False
    assert is_high_entropy_secret_candidate("call_01AbCdEfGhIjKlMnOpQrStUvWxYz") is False
    assert is_high_entropy_secret_candidate("req_01AbCdEfGhIjKlMnOpQrStUvWxYz") is False
    assert is_high_entropy_secret_candidate("sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=") is False
    assert is_high_entropy_secret_candidate("0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1") is False
    assert is_high_entropy_secret_candidate("packages/auth/TokenValidatorComponent.tsx") is False
    assert is_high_entropy_secret_candidate("com.example.security.TokenValidatorFactory") is False
    assert is_high_entropy_secret_candidate("v2.14.4-rc.1+build.20261211.abcdef") is False
    assert SEC_ENV_ASSIGN_RE.search("MAX_TOKENS=4096") is None


def test_scrub_text_preserves_valid_stringified_json_and_redacts_json_secrets() -> None:
    payload_obj = {
        "api_key": "sk-ant-api03-1234567890abcdefghijkl",
        "webhookSecret": "Xz9!qR4#mK8$vP2&nL7*wB5^jT1@yH6%",
        "id": "toolu_01AbCdEfGhIjKlMnOpQrStUv",
        "call_id": "call_0123456789abcdef01234567",
        "digest": "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=",
        "env_ref": "${WEBHOOK_SECRET}",
        "max_tokens": 4096,
        "path": "packages/auth/TokenValidator.tsx",
    }
    json_str = json.dumps(payload_obj)
    scrubbed_json, n = scrub_text(json_str)
    assert n == 2
    parsed = json.loads(scrubbed_json)
    assert parsed["api_key"] == "[REDACTED:ANTHROPIC_KEY]"
    assert parsed["webhookSecret"] == "[REDACTED:HIGH_ENTROPY]"
    assert parsed["id"] == "toolu_01AbCdEfGhIjKlMnOpQrStUv"
    assert parsed["call_id"] == "call_0123456789abcdef01234567"
    assert parsed["digest"] == "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU="
    assert parsed["env_ref"] == "${WEBHOOK_SECRET}"
    assert parsed["max_tokens"] == 4096
    assert parsed["path"] == "packages/auth/TokenValidator.tsx"

    # Double-stringified JSON (e.g. agy tool_calls[].args) MUST ALSO remain valid JSON!
    double_json_str = json.dumps(json_str)
    scrubbed_double, n2 = scrub_text(double_json_str)
    assert n2 == 2
    unwrapped = json.loads(json.loads(scrubbed_double))
    assert unwrapped["api_key"] == "[REDACTED:ANTHROPIC_KEY]"
    assert unwrapped["webhookSecret"] == "[REDACTED:HIGH_ENTROPY]"
    assert unwrapped["id"] == "toolu_01AbCdEfGhIjKlMnOpQrStUv"


def test_externalize_and_scrub_ir_large_outputs_and_base64_media(tmp_path: Path) -> None:
    blobs_dir = tmp_path / "archives" / "0193b5e2" / "blobs"
    large_lines = [f"line-{i:04d}: log payload {'x' * 40}" for i in range(400)]
    large_lines[5] = "line-0005: leaked ghp_0123456789abcdefghijklmnopqrstuvwxyzABCD"
    large_output = "\n".join(large_lines)
    assert len(large_output.encode("utf-8")) > 16_384

    png_raw = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    png_data_uri = "data:image/png;base64," + base64.b64encode(png_raw).decode("ascii")

    orig_ir = SessionIR(
        source_vendor="claude",
        source_cli_version="2.1.7",
        session_id="31f3f224-f440-41ac-9244-b27ff054116d",
        source_cwd_realpath="/Users/dev/repo",
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:00:00Z",
                user_kind="human",
                user_text="Deploy with token sk-ant-api03-1234567890abcdefghijkl",
                steps=[
                    IRAssistantStep(
                        thinking=["Checking secret ghp_0123456789abcdefghijklmnopqrstuvwxyzABCD"],
                        text="Running command",
                        tool_pairs=[
                            IRToolPair(
                                call_id="toolu_01Xz9qR4mK8vP2nL7wB5jT1y",
                                tool_name="Bash",
                                arguments={"command": "TOKEN=my_super_secret_val ./run.sh", "timeout": 30},
                                output_text=large_output,
                            ),
                            IRToolPair(
                                call_id="toolu_02MediaScreenshotCallId00",
                                tool_name="Screenshot",
                                arguments={},
                                output_text=png_data_uri,
                            ),
                        ],
                    )
                ],
            )
        ],
    )

    scrubbed_ir, blob_count, redaction_count = externalize_and_scrub_ir(orig_ir, blobs_dir, redact=True)

    # Original IR remains lossless and unmutated!
    assert "sk-ant-api03-" in orig_ir.turns[0].user_text
    assert orig_ir.turns[0].steps[0].tool_pairs[0].blob_sha256 is None

    # Exported IR has 2 externalized blobs (0600) + scrubbed leaves + intact protocol IDs
    assert blob_count == 2
    assert redaction_count >= 4
    step = scrubbed_ir.turns[0].steps[0]
    assert step.tool_pairs[0].call_id == "toolu_01Xz9qR4mK8vP2nL7wB5jT1y"
    assert "[REDACTED:ANTHROPIC_KEY]" in scrubbed_ir.turns[0].user_text
    assert "[REDACTED:GITHUB_TOKEN]" in step.thinking[0]
    assert step.tool_pairs[0].arguments == {"command": "TOKEN=[REDACTED:ENV_SECRET]", "timeout": 30}

    pair0 = step.tool_pairs[0]
    assert pair0.blob_sha256 == hashlib.sha256(large_output.encode("utf-8")).hexdigest()
    assert pair0.blob_bytes == len(large_output.encode("utf-8"))
    assert len(pair0.output_text.encode("utf-8")) <= 2_048
    assert "line-0000:" in pair0.output_text
    assert "line-0399:" in pair0.output_text
    assert "[REDACTED:GITHUB_TOKEN]" in pair0.output_text
    assert "Externalized" in pair0.output_text

    text_blob_file = blobs_dir / f"{pair0.blob_sha256}.txt"
    assert text_blob_file.is_file()
    assert stat.S_IMODE(text_blob_file.stat().st_mode) == 0o600
    # Archive blob preserves raw unredacted bytes per SPEC-03 §3.1 Stage 2!
    assert text_blob_file.read_text(encoding="utf-8") == large_output

    pair1 = step.tool_pairs[1]
    assert pair1.blob_sha256 == hashlib.sha256(png_raw).hexdigest()
    png_blob_file = blobs_dir / f"{pair1.blob_sha256}.png"
    assert png_blob_file.read_bytes() == png_raw
    assert stat.S_IMODE(png_blob_file.stat().st_mode) == 0o600
    assert "image/png" in pair1.output_text

    # Standalone helpers externalize_blobs & scrub_ir_leaves also work directly
    ext_only, b_cnt = externalize_blobs(orig_ir, tmp_path / "blobs2")
    assert b_cnt == 2
    _, r_cnt = scrub_ir_leaves(ext_only)
    assert r_cnt == redaction_count


# ---------------------------------------------------------------------------
# 6. utils/toml_merge.py: Comment-Preserving AST, Dotted Segment Keys, & 4-Layer Merger
# ---------------------------------------------------------------------------


def test_merge_codex_4layer_dotted_cli_overrides_and_dotted_project_keys(tmp_path: Path) -> None:
    u_toml = tmp_path / "u.toml"
    p_toml = tmp_path / "p.toml"
    u_toml.write_text(
        '# User global config comment\nmodel = "gpt-5.4"\n[sandbox_workspace_write]\nwritable_roots = ["/shared"]\n',
        encoding="utf-8",
    )
    p_toml.write_text(
        "# Project Layer-2 comment preserved\n"
        'developer_instructions = "Existing repo rule"\n'
        "[sandbox_workspace_write]\n"
        "network_access = true\n"
        "writable_roots = []\n",
        encoding="utf-8",
    )

    l2, l3, cli_c = merge_codex_4layer_config(
        u_toml,
        p_toml,
        repo_patch={"developer_instructions": "Ported repo rule", "project_doc_fallback_filenames": ["CLAUDE.md"]},
        private_patch={
            "developer_instructions": "Private MEMORY.md",
            "network_access": False,
            "writable_roots": ["/a"],
        },
        port_id="ps-4f2a",
        trusted=True,
    )
    assert l2 is not None
    assert "# Project Layer-2 comment preserved" in l2
    assert "Ported repo rule" in l2
    assert "Private MEMORY.md" not in l2  # Private memory NEVER leaks to workspace Layer 2!
    assert "Private MEMORY.md" in l3

    # Layer 2 shadows Layer 3 on developer_instructions, network_access, and writable_roots -> must emit dotted -c!
    assert cli_c[0::2] == ["-c"] * (len(cli_c) // 2)
    assert "sandbox_workspace_write.network_access=false" in cli_c
    assert any(arg.startswith("sandbox_workspace_write.writable_roots=") and '"/a"' in arg for arg in cli_c)
    assert any(arg.startswith("developer_instructions=") and "Private MEMORY.md" in arg for arg in cli_c)

    # Alias merge_codex_4layer also works identically when untrusted
    l2_untrusted, l3_untrusted, _ = merge_codex_4layer(
        u_toml, p_toml, {"project_doc_max_bytes": 65536}, {}, "ps-4f2a", trusted=False
    )
    assert l2_untrusted is None
    assert "65536" in l3_untrusted

    # Dotted filesystem path inside [projects."/Users/gonzalo.raposo/..."] MUST NOT split on '.'
    wt_path = "/Users/gonzalo.raposo/repo/.worktrees/port-ps-4f2a"
    txt, segs = upsert_codex_project_trust(u_toml, [wt_path])
    assert segs == [["projects", wt_path]]
    assert "# User global config comment" in txt
    parsed_trust = tomlkit.parse(txt)
    assert parsed_trust["projects"][wt_path]["trust_level"] == "trusted"

    # Surgical rollback via remove_ported_toml_keys restores original state and preserves comments
    reverted = remove_ported_toml_keys(txt, "ps-4f2a", segs, backup_toml_text=u_toml.read_text(encoding="utf-8"))
    assert "# User global config comment" in reverted
    reverted_doc = tomlkit.parse(reverted)
    assert "projects" not in reverted_doc or wt_path not in reverted_doc["projects"]

    # Overwritten pre-existing key restores backup value on rollback
    backup_l2 = p_toml.read_text(encoding="utf-8")
    reverted_l2 = remove_ported_toml_keys(
        l2,
        "ps-4f2a",
        [["project_doc_fallback_filenames"], ["developer_instructions"]],
        backup_toml_text=backup_l2,
    )
    reverted_l2_doc = tomlkit.parse(reverted_l2)
    assert "project_doc_fallback_filenames" not in reverted_l2_doc
    assert reverted_l2_doc["developer_instructions"] == "Existing repo rule"


# ---------------------------------------------------------------------------
# 7. utils/frontmatter.py: YAML Frontmatter, Quoted Globs, & Tier-3 Markdown Fences
# ---------------------------------------------------------------------------


def test_frontmatter_parse_emit_double_quoted_paths_and_agy_globs() -> None:
    # Missing frontmatter
    meta_none, body_none = parse_frontmatter("# Heading\nSome body\n")
    assert meta_none == {}
    assert body_none == "# Heading\nSome body\n"

    # Claude rule with paths globs containing leading '*' and '{' MUST be double-quoted on emit!
    claude_meta = {
        "paths": ["src/**/*.ts", "*{a,b}*.tsx", "packages/api/*.py"],
        "description": "TypeScript & Python API rule",
    }
    emitted = emit_frontmatter(claude_meta, "Always validate inputs.\n")
    assert '- "src/**/*.ts"' in emitted
    assert '- "*{a,b}*.tsx"' in emitted
    assert render_frontmatter(claude_meta, "Always validate inputs.\n") == emitted

    parsed_meta, parsed_body = parse_frontmatter(emitted)
    assert parsed_meta == claude_meta
    assert parsed_body == "Always validate inputs.\n"

    # Antigravity rule frontmatter with recursive brace-expanded comma-separated globs
    expanded = [
        p if p.startswith(("**/", "/", "*")) else f"**/{p}"
        for raw_g in ("src/**/*.{ts,tsx}", "{a,b}/{c,d}.py")
        for p in expand_brace_globs(raw_g)
    ]
    assert expanded == [
        "**/src/**/*.ts",
        "**/src/**/*.tsx",
        "**/a/c.py",
        "**/a/d.py",
        "**/b/c.py",
        "**/b/d.py",
    ]
    agy_emitted = emit_frontmatter(
        {"trigger": "glob", "globs": ", ".join(expanded), "description": "Ported rule"},
        "Use strict types.\n",
    )
    agy_meta, agy_body = parse_frontmatter(agy_emitted)
    assert agy_meta["trigger"] == "glob"
    assert agy_meta["globs"] == ", ".join(expanded)
    assert agy_body == "Use strict types.\n"


def test_markdown_fence_idempotent_upsert_before_heading_and_surgical_strip() -> None:
    orig = "# Workspace Instructions\nKeep commits small.\n\n## Gemini Added Memories\n- User prefers terse output.\n"

    # Insert above "## Gemini Added Memories"
    fenced1 = upsert_markdown_fence(
        orig,
        "ps-4f2a",
        "source=claude session=31f3f224",
        "Ported memory v1",
        before_heading="## Gemini Added Memories",
    )
    assert fenced1.index("<!-- BEGIN PORT-SESSION:ps-4f2a source=claude session=31f3f224 -->") < fenced1.index(
        "## Gemini Added Memories"
    )

    # Re-port with same source+session replaces in-place without duplicating
    fenced2 = upsert_markdown_fence(
        fenced1,
        "ps-9999",
        "source=claude session=31f3f224",
        "Ported memory v2",
        before_heading="## Gemini Added Memories",
    )
    assert "Ported memory v1" not in fenced2
    assert "Ported memory v2" in fenced2
    assert fenced2.count("BEGIN PORT-SESSION:") == 1

    # Add second independent port fence, then strip only ps-9999
    fenced_both = upsert_markdown_fence(fenced2, "ps-abcd", "source=codex session=8888", "Codex note")
    after_strip_one = strip_markdown_fence(fenced_both, "ps-9999")
    assert "ps-9999" not in after_strip_one
    assert "ps-abcd" in after_strip_one

    # Stripping a newly created file that held only one fence yields empty/whitespace string
    only_fence = upsert_markdown_fence("", "ps-4f2a", "", "Standalone ported block")
    assert strip_markdown_fence(only_fence, "ps-4f2a").strip() == ""


def test_acyclic_imports_and_runtime_type_hints() -> None:
    import sys
    import typing

    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, port_session.models, port_session.adapters.base, "
                "port_session.utils.paths, port_session.utils.redact, "
                "port_session.utils.toml_merge, port_session.utils.frontmatter; "
                "assert 'port_session.transactions' not in sys.modules"
            ),
        ],
        check=True,
    )
    for fn in (
        canonical_path,
        resolve_git_roots,
        git_exclude_upsert,
        git_exclude_remove,
        encode_claude_project_slug,
        find_claude_project_dirs,
        generate_uuid7,
        generate_uuid4,
        derive_port_ids,
        ensure_dir_0700,
        atomic_write_0600,
        sqlite_ro_backup,
        shannon_entropy,
        is_high_entropy_secret_candidate,
        scrub_text,
        externalize_and_scrub_ir,
        merge_codex_4layer_config,
        upsert_codex_project_trust,
        remove_ported_toml_keys,
        parse_frontmatter,
        emit_frontmatter,
        upsert_markdown_fence,
        strip_markdown_fence,
    ):
        hints = typing.get_type_hints(fn)
        assert "return" in hints


# ---------------------------------------------------------------------------
# 8. Pair Review Regression Tests (C-1, C-2, I-1, I-2, M-1..M-3)
# ---------------------------------------------------------------------------


def test_c1_codex_4layer_never_leaks_layer4_into_layer2_and_noop_returns_none(tmp_path: Path) -> None:
    u_toml = tmp_path / "global_config.toml"
    p_toml = tmp_path / "workspace_config.toml"
    u_toml.write_text(
        'developer_instructions = "My global ~/.codex private instruction"\n'
        "project_doc_max_bytes = 65536\n"
        'project_doc_fallback_filenames = ["GLOBAL_NOTES.md"]\n'
        "[sandbox_workspace_write]\n"
        'writable_roots = ["/Users/me/other-private-repo"]\n'
        "network_access = false\n",
        encoding="utf-8",
    )

    # 1. p_toml does not exist before port; repo_patch writes developer_instructions
    l2, l3, cli_c = merge_codex_4layer_config(
        u_toml,
        p_toml,
        repo_patch={"developer_instructions": "Repo rule"},
        private_patch={},
        port_id="ps-4f2a",
        trusted=True,
    )
    assert l2 is not None
    assert "My global ~/.codex private instruction" not in l2
    assert "/Users/me/other-private-repo" not in l2
    assert "GLOBAL_NOTES.md" not in l2

    # Layer 3 profile retains full 4-layer merged state
    assert "My global ~/.codex private instruction" in l3
    assert "Repo rule" in l3
    assert "/Users/me/other-private-repo" in l3
    assert "GLOBAL_NOTES.md" in l3
    # Because Layer 2 defines developer_instructions without Layer 4's global instruction, cli_c protects Layer 4!
    assert any(
        arg.startswith("developer_instructions=") and "My global ~/.codex private instruction" in arg
        for arg in cli_c
    )

    # Rollback on newly created p_toml (backup_toml_text=None) leaves 0 non-whitespace bytes!
    reverted_new_l2 = remove_ported_toml_keys(l2, "ps-4f2a", [["developer_instructions"]], backup_toml_text=None)
    assert reverted_new_l2.strip() == ""

    # 2. When repo_patch == {} on an existing p_toml, layer2_out MUST be None (zero no-op mutation!)
    p_toml.write_text("[sandbox_workspace_write]\nwritable_roots = []\n", encoding="utf-8")
    l2_noop, l3_noop, cli_c_noop = merge_codex_4layer_config(
        u_toml,
        p_toml,
        repo_patch={},
        private_patch={"writable_roots": ["/extra"]},
        port_id="ps-4f2a",
        trusted=True,
    )
    assert l2_noop is None
    assert "/Users/me/other-private-repo" in l3_noop
    assert any(arg.startswith("sandbox_workspace_write.writable_roots=") for arg in cli_c_noop)


def test_c2_scrub_text_preserves_compact_host_port_email_json_and_escaped_bearer() -> None:
    # Compact JSON with host:port followed by an email address MUST NOT match as URL basic-auth!
    compact_json = json.dumps(
        {"urls": ["http://localhost:5432"], "user": "alice@example.com"},
        separators=(",", ":"),
    )
    scrubbed_compact, n_compact = scrub_text(compact_json)
    assert n_compact == 0
    assert scrubbed_compact == compact_json
    assert json.loads(scrubbed_compact) == {"urls": ["http://localhost:5432"], "user": "alice@example.com"}

    # Double-stringified JSON with Authorization: Bearer header MUST NOT swallow \" escape!
    double_hdr = json.dumps(json.dumps({"hdr": "Authorization: Bearer my_secret_bearer_tok_123"}))
    scrubbed_hdr, n_hdr = scrub_text(double_hdr)
    assert n_hdr == 1
    inner_obj = json.loads(json.loads(scrubbed_hdr))
    assert inner_obj == {"hdr": "Authorization: Bearer [REDACTED:AUTH_SECRET]"}


def test_i1_i2_nested_brace_globs_and_horizontal_rule_markdown() -> None:
    # I-1: Nested braces expand recursively to all 6 patterns
    nested = expand_brace_globs("src/{a,{b,c}}/*.{ts,tsx}")
    assert nested == [
        "src/a/*.ts",
        "src/a/*.tsx",
        "src/b/*.ts",
        "src/b/*.tsx",
        "src/c/*.ts",
        "src/c/*.tsx",
    ]

    # I-2: Markdown starting with horizontal rule --- followed by prose + --- preserves entire document
    hr_md = "---\n\nParagraph between horizontal rules\n\n---\n\nBottom section\n"
    meta, body = parse_frontmatter(hr_md)
    assert meta == {}
    assert body == hr_md

    # Empty / comment-only frontmatter still strips cleanly
    empty_fm = "---\n# comment only\n---\nActual body\n"
    meta_empty, body_empty = parse_frontmatter(empty_fm)
    assert meta_empty == {}
    assert body_empty == "Actual body\n"


def test_m1_m2_m3_git_env_override_clean_fence_strip_and_non_overlapping_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M-1: _git_env unconditionally overrides inherited GIT_CONFIG_GLOBAL / GIT_CONFIG_NOSYSTEM
    from port_session.utils.paths import _git_env

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/nonexistent/blocked/.gitconfig-personal")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    ge = _git_env()
    assert ge["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert ge["GIT_CONFIG_NOSYSTEM"] == "1"

    # M-2: Byte-clean leading & trailing newline cleanup in strip_markdown_fence
    doc = "## Gemini Added Memories\n- Fact 1\n"
    fenced_top = upsert_markdown_fence(doc, "ps-4f2a", "", "Injected above", before_heading="## Gemini Added Memories")
    assert fenced_top.startswith("<!-- BEGIN PORT-SESSION:ps-4f2a -->")
    assert strip_markdown_fence(fenced_top, "ps-4f2a") == doc

    doc_eof = "# Title\nBody line.\n"
    fenced_eof = upsert_markdown_fence(doc_eof, "ps-4f2a", "", "Injected at EOF")
    assert strip_markdown_fence(fenced_eof, "ps-4f2a") == doc_eof

    # M-3: 25-line >16 KB output does not duplicate lines 5..19 in tail_lines
    twenty_five_lines = [f"L{idx:02d}:" + ("Z" * 800) for idx in range(25)]
    big_25 = "\n".join(twenty_five_lines)
    assert len(big_25.encode("utf-8")) > 16_384
    ir = SessionIR(
        source_vendor="codex",
        source_cli_version="0.174.0",
        session_id="0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
        source_cwd_realpath=str(tmp_path),
        turns=[
            IRTurn(
                turn_index=0,
                timestamp="2026-12-11T19:00:00Z",
                user_kind="human",
                user_text="hi",
                steps=[
                    IRAssistantStep(
                        tool_pairs=[IRToolPair(call_id="call_1", tool_name="exec_command", output_text=big_25)]
                    )
                ],
            )
        ],
    )
    ext_ir, _ = externalize_blobs(ir, tmp_path / "blobs")
    stub = ext_ir.turns[0].steps[0].tool_pairs[0].output_text
    _, after_marker = stub.split("] ...\n", 1)
    for early_idx in range(5, 20):
        assert f"L{early_idx:02d}:" not in after_marker

