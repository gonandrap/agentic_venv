"""Comprehensive TDD tests for git_ops.py (Steps 0-7 dirty worktree engine) and transactions.py (2PC & rollback)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from conftest import git_run
from agentic_venv.models import (
    DiagnosticWarning,
    ExitCode,
    GitWorktreeState,
    LivenessReport,
    PortIds,
    PortOptions,
    PortSessionError,
    RollbackJournalV2,
    SourceDispositionJournal,
    WorktreeJournal,
)
from agentic_venv.utils.frontmatter import upsert_markdown_fence
from agentic_venv.utils.paths import (
    canonical_path,
    derive_port_ids,
    git_exclude_upsert,
    resolve_git_roots,
)
from agentic_venv.utils.toml_merge import upsert_codex_project_trust

from agentic_venv.git_ops import (
    clone_dirty_worktree,
    clone_plain_dir_cow,
    compute_porcelain_v2_digest,
    detect_active_sequencer,
    inspect_git_state,
    resolve_worktree_plan,
    teardown_worktree_on_rollback,
)
from agentic_venv.transactions import TransactionManager


def _make_ids(
    port_uuid: str = "0193b5e2-7c40-7a11-9b88-4f2a1c90e3d1",
    hex_tok: str = "4f2a",
    target_session_id: str = "0193b5e2-7c55-7000-8000-91a2b3c4d5e6",
) -> PortIds:
    return PortIds(
        port_uuid=port_uuid,
        hex_token=hex_tok,
        port_id=f"ps-{hex_tok}",
        agy_pv_id=f"pv-{hex_tok}",
        agy_pu_id=f"pu-{hex_tok}",
        target_session_id=target_session_id,
    )


def _init_repo_with_commit(repo: Path, branch: str = "feat") -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init", "-b", branch)
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    git_run(repo, "add", "README.md")
    git_run(repo, "commit", "-m", "initial commit")
    return Path(canonical_path(repo))


class _RecordingAdapter:
    """Real protocol-compatible stub adapter recording rollback hooks without mocks."""

    def __init__(
        self,
        vendor: str,
        cleanup_warnings: list[DiagnosticWarning] | None = None,
        restore_warnings: list[DiagnosticWarning] | None = None,
    ) -> None:
        self.vendor = vendor
        self.cleanup_calls: list[tuple[str, bool]] = []
        self.restore_calls: list[tuple[str, bool]] = []
        self._cleanup_warnings = cleanup_warnings or []
        self._restore_warnings = restore_warnings or []

    def cleanup_target_session(self, journal: RollbackJournalV2, force: bool = False) -> list[DiagnosticWarning]:
        self.cleanup_calls.append((journal.source_disposition.target_session_id, force))
        return list(self._cleanup_warnings)

    def restore_source(
        self, disp: SourceDispositionJournal, strict_db_restore: bool = False
    ) -> list[DiagnosticWarning]:
        self.restore_calls.append((disp.session_id, strict_db_restore))
        return list(self._restore_warnings)


# ---------------------------------------------------------------------------
# 1. inspect_git_state, detect_active_sequencer, & resolve_worktree_plan
# ---------------------------------------------------------------------------


def test_inspect_git_state_normal_rename_unborn_detached_ephemeral_and_non_git(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    # 1. Standard repo with staged rename (2 RM) + untracked file (verifies NUL pair parsing)
    repo = _init_repo_with_commit(tmp_path / "repo", branch="feat/login")
    (repo / "orig.py").write_text("x = 1\n", encoding="utf-8")
    git_run(repo, "add", "orig.py")
    git_run(repo, "commit", "-m", "add orig")

    git_run(repo, "mv", "orig.py", "renamed.py")
    (repo / "renamed.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("hello\n", encoding="utf-8")

    st = inspect_git_state(str(repo))
    assert st.roots.is_git is True
    assert st.is_unborn is False
    assert st.branch == "feat/login"
    assert st.head_sha is not None and len(st.head_sha) == 40
    assert "renamed.py" in st.staged_files
    assert "renamed.py" in st.unstaged_files
    assert st.untracked_files == ["untracked.txt"]
    assert st.is_agy_ephemeral_worktree is False

    # 2. Detached HEAD state
    det_repo = _init_repo_with_commit(tmp_path / "det_repo", branch="main")
    git_run(det_repo, "checkout", "--detach", "HEAD")
    det_st = inspect_git_state(str(det_repo))
    assert det_st.branch is None
    assert det_st.head_sha is not None
    assert det_st.is_unborn is False

    # 3. Unborn / orphan 0-commit repo
    orphan_repo = tmp_path / "orphan_repo"
    orphan_repo.mkdir()
    git_run(orphan_repo, "init", "-b", "main")
    orphan_st = inspect_git_state(str(orphan_repo))
    assert orphan_st.roots.is_git is True
    assert orphan_st.is_unborn is True
    assert orphan_st.head_sha is None
    assert orphan_st.branch == "main"

    # 4. Plain non-git directory
    plain_dir = tmp_path / "plain_dir"
    plain_dir.mkdir()
    plain_st = inspect_git_state(str(plain_dir))
    assert plain_st.roots.is_git is False
    assert plain_st.roots.case_kind == "non_git"

    # 5. Antigravity ephemeral worktrees (~/.gemini/antigravity-cli/worktrees/* & brain/*/.system_generated/worktrees/*)
    agy_wt1 = hermetic_env["gemini_dir"] / "antigravity-cli" / "worktrees" / "wt-alpha"
    _init_repo_with_commit(agy_wt1)
    assert inspect_git_state(str(agy_wt1)).is_agy_ephemeral_worktree is True

    agy_wt2 = hermetic_env["gemini_dir"] / "antigravity-cli" / "brain" / "conv-123" / ".system_generated" / "worktrees" / "wt-beta"
    _init_repo_with_commit(agy_wt2)
    assert inspect_git_state(str(agy_wt2)).is_agy_ephemeral_worktree is True


def test_detect_active_sequencer_merge_conflict_and_unmerged_index(tmp_path: Path) -> None:
    repo = _init_repo_with_commit(tmp_path / "seq_repo", branch="main")
    (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
    git_run(repo, "add", "conflict.txt")
    git_run(repo, "commit", "-m", "base")

    git_run(repo, "checkout", "-b", "other")
    (repo / "conflict.txt").write_text("other side\n", encoding="utf-8")
    git_run(repo, "commit", "-am", "other")

    git_run(repo, "checkout", "main")
    (repo / "conflict.txt").write_text("main side\n", encoding="utf-8")
    git_run(repo, "commit", "-am", "main")

    # Trigger real merge conflict (sets MERGE_HEAD + unmerged ls-files -u stages 1/2/3)
    with pytest.raises( Exception ):
        git_run(repo, "merge", "other")

    seq = detect_active_sequencer(str(repo))
    assert seq == "merge"
    st = inspect_git_state(str(repo))
    assert st.active_sequencer == "merge"

    # Abort merge, then test cherry-pick sequencer file detection
    git_run(repo, "merge", "--abort")
    assert detect_active_sequencer(str(repo)) is None

    with pytest.raises(Exception):
        git_run(repo, "cherry-pick", "other")
    assert detect_active_sequencer(str(repo)) == "cherry-pick"
    git_run(repo, "cherry-pick", "--abort")

    # Pure unmerged index stages via git update-index --index-info (no MERGE_HEAD file)
    blob_sha = git_run(repo, "hash-object", "-w", "conflict.txt")
    index_info = (
        f"100644 {blob_sha} 1\tunmerged_only.txt\n"
        f"100644 {blob_sha} 2\tunmerged_only.txt\n"
    )
    import subprocess
    subprocess.run(
        ["git", "-C", str(repo), "update-index", "--index-info"],
        input=index_info,
        text=True,
        check=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert detect_active_sequencer(str(repo)) is not None


def test_resolve_worktree_plan_conflict_matrix_and_subdir_offset(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    repo = _init_repo_with_commit(tmp_path / "matrix_repo", branch="main")
    sub_cwd = repo / "packages" / "api"
    sub_cwd.mkdir(parents=True)
    ids = _make_ids()
    git_state = inspect_git_state(str(sub_cwd))
    idle = LivenessReport(status="IDLE")
    live = LivenessReport(status="LIVE_FOREGROUND", signals=["pid=1234"])

    # 1. keep + IDLE + auto -> new worktree at <main>/.worktrees/port-<id> preserving packages/api offset
    mode, target_wt, target_cwd, warns = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(sub_cwd), on_source="keep", worktree_mode="auto"),
        git_state,
        idle,
        ids,
    )
    assert mode == "new"
    assert target_wt == canonical_path(repo / ".worktrees" / f"port-{ids.port_id}")
    assert target_cwd == canonical_path(Path(target_wt) / "packages" / "api")
    assert warns == []

    # 2. archive | delete + IDLE + auto -> in-place
    for disp in ("archive", "delete"):
        m_ip, wt_ip, cwd_ip, w_ip = resolve_worktree_plan(
            PortOptions(cwd_realpath=str(sub_cwd), on_source=disp, worktree_mode="auto"),  # type: ignore[arg-type]
            git_state,
            idle,
            ids,
        )
        assert m_ip == "in-place"
        assert wt_ip == str(repo)
        assert cwd_ip == canonical_path(sub_cwd)
        assert w_ip == []

    # 3. keep + IDLE + in-place -> requires force_inplace_with_keep in headless mode, emits WARN_SHARED_WORKTREE_CONFLICT_RISK
    with pytest.raises(PortSessionError) as exc_keep_ip:
        resolve_worktree_plan(
            PortOptions(cwd_realpath=str(repo), on_source="keep", worktree_mode="in-place"),
            git_state,
            idle,
            ids,
        )
    assert exc_keep_ip.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    m_force_ip, _, _, w_force_ip = resolve_worktree_plan(
        PortOptions(
            cwd_realpath=str(repo),
            on_source="keep",
            worktree_mode="in-place",
            force_inplace_with_keep=True,
        ),
        git_state,
        idle,
        ids,
    )
    assert m_force_ip == "in-place"
    assert any(w.code == "WARN_SHARED_WORKTREE_CONFLICT_RISK" for w in w_force_ip)

    # 4. Active session gates: ERR_SOURCE_SESSION_ACTIVE, ERR_ACTIVE_INPLACE_FORBIDDEN, ERR_ACTIVE_DISPOSITION_FORBIDDEN
    with pytest.raises(PortSessionError) as exc_active_block:
        resolve_worktree_plan(
            PortOptions(cwd_realpath=str(repo), on_source="keep", worktree_mode="auto", allow_active=False),
            git_state,
            live,
            ids,
        )
    assert exc_active_block.value.code == "ERR_SOURCE_SESSION_ACTIVE"
    assert exc_active_block.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    with pytest.raises(PortSessionError) as exc_active_ip:
        resolve_worktree_plan(
            PortOptions(cwd_realpath=str(repo), on_source="keep", worktree_mode="in-place", allow_active=True),
            git_state,
            live,
            ids,
        )
    assert exc_active_ip.value.code == "ERR_ACTIVE_INPLACE_FORBIDDEN"
    assert exc_active_ip.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    for bad_disp in ("archive", "delete"):
        with pytest.raises(PortSessionError) as exc_active_disp:
            resolve_worktree_plan(
                PortOptions(cwd_realpath=str(repo), on_source=bad_disp, worktree_mode="auto", allow_active=True),  # type: ignore[arg-type]
                git_state,
                live,
                ids,
            )
        assert exc_active_disp.value.code == "ERR_ACTIVE_DISPOSITION_FORBIDDEN"
        assert exc_active_disp.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    m_live_ok, _, _, _ = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(repo), on_source="keep", worktree_mode="auto", allow_active=True),
        git_state,
        live,
        ids,
    )
    assert m_live_ok == "new"

    # 5. agy ephemeral worktree + archive|delete -> auto forces new evacuation; in-place raises ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED
    agy_ephem = hermetic_env["gemini_dir"] / "antigravity-cli" / "worktrees" / "ephem-1"
    _init_repo_with_commit(agy_ephem)
    agy_st = inspect_git_state(str(agy_ephem))

    m_evac, wt_evac, _, _ = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(agy_ephem), on_source="delete", worktree_mode="auto"),
        agy_st,
        idle,
        ids,
    )
    assert m_evac == "new"
    assert wt_evac != canonical_path(agy_ephem)

    with pytest.raises(PortSessionError) as exc_ephem_ip:
        resolve_worktree_plan(
            PortOptions(cwd_realpath=str(agy_ephem), on_source="archive", worktree_mode="in-place"),
            agy_st,
            idle,
            ids,
        )
    assert exc_ephem_ip.value.code == "ERR_EPHEMERAL_SOURCE_WORKTREE_DELETED"
    assert exc_ephem_ip.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    # 6. Mid-merge sequencer blocks `new` with ERR_GIT_SEQUENCER_IN_PROGRESS, allows `in-place` with `archive`
    seq_st = git_state.model_copy(update={"active_sequencer": "merge"})
    with pytest.raises(PortSessionError) as exc_seq:
        resolve_worktree_plan(
            PortOptions(cwd_realpath=str(repo), on_source="keep", worktree_mode="new"),
            seq_st,
            idle,
            ids,
        )
    assert exc_seq.value.code == "ERR_GIT_SEQUENCER_IN_PROGRESS"
    assert exc_seq.value.exit_code == ExitCode.PREFLIGHT_BLOCKED

    m_seq_ip, _, _, _ = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(repo), on_source="archive", worktree_mode="in-place"),
        seq_st,
        idle,
        ids,
    )
    assert m_seq_ip == "in-place"

    # 7. Non-git directory: sibling path on `new`, WARN_NON_GIT_UNTRACKED_ARTIFACTS on `in-place`
    plain = tmp_path / "my_plain_ws"
    plain.mkdir()
    plain_st = inspect_git_state(str(plain))
    m_ng_ip, _, _, w_ng_ip = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(plain), on_source="archive", worktree_mode="in-place"),
        plain_st,
        idle,
        ids,
    )
    assert m_ng_ip == "in-place"
    assert any(w.code == "WARN_NON_GIT_UNTRACKED_ARTIFACTS" for w in w_ng_ip)

    m_ng_new, wt_ng_new, _, _ = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(plain), on_source="keep", worktree_mode="auto"),
        plain_st,
        idle,
        ids,
    )
    assert m_ng_new == "new"
    assert wt_ng_new == canonical_path(tmp_path / f"my_plain_ws-{ids.port_id}")


# ---------------------------------------------------------------------------
# 2. clone_dirty_worktree Steps 0-7, Orphan/Detached/Submodules, & CoW Plain Clone
# ---------------------------------------------------------------------------


def test_clone_dirty_worktree_full_dirty_matrix_nested_exclude_and_df_branch_safety(
    tmp_path: Path,
) -> None:
    repo = _init_repo_with_commit(tmp_path / "dirty_repo", branch="feat")
    # Seed baseline tracked files for every dirty transition
    (repo / "orig.py").write_text("def greet():\n    return 'v1'\n", encoding="utf-8")
    (repo / "both_mm.txt").write_text("base line\n", encoding="utf-8")
    (repo / "staged_del_replaced.txt").write_text("tracked old\n", encoding="utf-8")
    (repo / "unstaged_del.txt").write_text("will delete unstaged\n", encoding="utf-8")
    (repo / "mode_exec.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (repo / "bin.dat").write_bytes(b"\x00\x89PNG\r\n\x1a\n\x01\x02\x03")
    (repo / ".gitignore").write_text(
        ".env*\nCLAUDE.local.md\n.claude/settings.local.json\nnode_modules/\n*.secret\nbig.bin\n",
        encoding="utf-8",
    )
    (repo / ".worktreeinclude").write_text("custom.secret\nbig.bin\nnode_modules/**\n", encoding="utf-8")
    git_run(
        repo,
        "add",
        "orig.py",
        "both_mm.txt",
        "staged_del_replaced.txt",
        "unstaged_del.txt",
        "mode_exec.sh",
        "bin.dat",
        ".gitignore",
        ".worktreeinclude",
    )
    git_run(repo, "commit", "-m", "seed tracked files")

    # Pre-create branch `port/feat` to prove `port/<port-id>/<src_branch>` avoids refs/heads D/F collision!
    git_run(repo, "branch", "port/feat")

    # Mutate working tree & index into every tricky dirty state:
    # 1) Staged rename + unstaged edit (2 RM)
    git_run(repo, "mv", "orig.py", "renamed.py")
    (repo / "renamed.py").write_text("def greet():\n    return 'v2_unstaged'\n", encoding="utf-8")

    # 2) Intent-to-add (git add -N -> 1 .A)
    (repo / "ita.txt").write_text("intent to add content\n", encoding="utf-8")
    git_run(repo, "add", "-N", "ita.txt")

    # 3) Staged + unstaged modification (1 MM)
    (repo / "both_mm.txt").write_text("staged line\n", encoding="utf-8")
    git_run(repo, "add", "both_mm.txt")
    (repo / "both_mm.txt").write_text("staged line\nunstaged line\n", encoding="utf-8")

    # 4) Staged-new + unstaged edit (1 AM)
    (repo / "added_mod.txt").write_text("staged v1\n", encoding="utf-8")
    git_run(repo, "add", "added_mod.txt")
    (repo / "added_mod.txt").write_text("staged v1 + unstaged v2\n", encoding="utf-8")

    # 5) Staged-new + unstaged delete (1 AD)
    (repo / "added_deleted.txt").write_text("ephemeral staged\n", encoding="utf-8")
    git_run(repo, "add", "added_deleted.txt")
    (repo / "added_deleted.txt").unlink()

    # 6) Staged-delete + untracked file at same path (1 D. + ?)
    git_run(repo, "rm", "-f", "staged_del_replaced.txt")
    (repo / "staged_del_replaced.txt").write_text("brand new untracked replacement\n", encoding="utf-8")

    # 7) Unstaged delete (1 .D)
    (repo / "unstaged_del.txt").unlink()

    # 8) Binary file staged + unstaged (1 MM binary)
    (repo / "bin.dat").write_bytes(b"\x00\x89PNG\r\n\x1a\n\xaa\xbb\xcc\x00")
    git_run(repo, "add", "bin.dat")
    (repo / "bin.dat").write_bytes(b"\x00\x89PNG\r\n\x1a\n\xdd\xee\xff\x00\x99")

    # 9) Executable mode 100644 -> 100755 staged
    (repo / "mode_exec.sh").chmod(0o755)
    git_run(repo, "add", "mode_exec.sh")

    # 10) Untracked dangling/relative symlink (follow_symlinks=False)
    os.symlink("../nonexistent_target_xyz", repo / "untracked_link")

    # 11) Gitignored local files: allowlisted (.env.local, CLAUDE.local.md, .claude/settings.local.json, custom.secret)
    #     vs hard-denylisted (node_modules/pkg/index.js) vs oversized (> 1 MiB cap in test)
    (repo / ".env.local").write_text("API_URL=http://localhost:8080\n", encoding="utf-8")
    (repo / "CLAUDE.local.md").write_text("local instructions\n", encoding="utf-8")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.local.json").write_text('{"env": {}}\n', encoding="utf-8")
    (repo / "custom.secret").write_text("worktreeinclude-matched\n", encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (repo / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))  # 2 MiB > max_ignored_file_mb=1

    ids = _make_ids()
    # Nested target worktree inside source checkout (<repo>/.worktrees/port-<port-id>)!
    dst_wt = repo / ".worktrees" / f"port-{ids.port_id}"
    stage_dir = tmp_path / "patches"
    opts = PortOptions(cwd_realpath=str(repo), max_ignored_file_mb=1)

    pre_src_digest = compute_porcelain_v2_digest(str(repo))
    branch, post_digest, copied_ign, warns = clone_dirty_worktree(
        str(repo), str(dst_wt), ids, stage_dir, opts
    )

    # Verify branch naming avoided D/F collision with pre-existing `port/feat`
    assert branch == f"port/{ids.port_id}/feat"
    # Verify Step 0 fenced exclude prevented `.worktrees/` from polluting source repo untracked status!
    excl_file = Path(git_run(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    excl_text = excl_file.read_text(encoding="utf-8")
    assert f"# BEGIN PORT-SESSION-EXCLUDE:{ids.port_id}" in excl_text
    assert "/.worktrees/" in excl_text
    assert compute_porcelain_v2_digest(str(repo)) == pre_src_digest

    # Verify Step 7 0-byte porcelain-v2 equivalence
    assert post_digest == pre_src_digest
    assert compute_porcelain_v2_digest(str(dst_wt)) == pre_src_digest

    # Verify exact filesystem & index state in dst_wt
    assert not (dst_wt / "orig.py").exists()
    assert (dst_wt / "renamed.py").read_text(encoding="utf-8") == "def greet():\n    return 'v2_unstaged'\n"
    assert (dst_wt / "ita.txt").read_text(encoding="utf-8") == "intent to add content\n"
    assert b"1 .A " in git_run(dst_wt, "status", "--porcelain=v2").encode("utf-8")
    assert (dst_wt / "both_mm.txt").read_text(encoding="utf-8") == "staged line\nunstaged line\n"
    assert (dst_wt / "added_mod.txt").read_text(encoding="utf-8") == "staged v1 + unstaged v2\n"
    assert not (dst_wt / "added_deleted.txt").exists()
    assert git_run(dst_wt, "show", ":added_deleted.txt") == "ephemeral staged"
    assert (dst_wt / "staged_del_replaced.txt").read_text(encoding="utf-8") == "brand new untracked replacement\n"
    assert not (dst_wt / "unstaged_del.txt").exists()
    assert (dst_wt / "bin.dat").read_bytes() == b"\x00\x89PNG\r\n\x1a\n\xdd\xee\xff\x00\x99"
    assert stat.S_IMODE((dst_wt / "mode_exec.sh").stat().st_mode) & 0o111 != 0
    assert os.path.islink(dst_wt / "untracked_link")
    assert os.readlink(dst_wt / "untracked_link") == "../nonexistent_target_xyz"

    # Verify Step 5 allowlist vs denylist & size cap
    assert set(copied_ign) == {
        ".env.local",
        "CLAUDE.local.md",
        ".claude/settings.local.json",
        "custom.secret",
    }
    assert (dst_wt / ".env.local").is_file()
    assert (dst_wt / "CLAUDE.local.md").is_file()
    assert (dst_wt / ".claude" / "settings.local.json").is_file()
    assert (dst_wt / "custom.secret").is_file()
    assert not (dst_wt / "node_modules").exists()
    assert not (dst_wt / "big.bin").exists()
    assert any(w.code == "WARN_IGNORED_LARGE_FILE_SKIPPED" for w in warns)


def test_clone_dirty_worktree_unborn_orphan_detached_head_and_submodules(tmp_path: Path) -> None:
    ids = _make_ids(hex_tok="8a1b")

    # 1. Unborn / Orphan HEAD (0 commits) with staged, AM, AD, intent-to-add, untracked, and .env.local
    orphan = tmp_path / "orphan_src"
    orphan.mkdir()
    git_run(orphan, "init", "-b", "main")
    (orphan / ".gitignore").write_text(".env.local\n", encoding="utf-8")
    (orphan / "staged_only.txt").write_text("orphan staged\n", encoding="utf-8")
    (orphan / "am_file.txt").write_text("v1\n", encoding="utf-8")
    (orphan / "ad_file.txt").write_text("will vanish\n", encoding="utf-8")
    git_run(orphan, "add", ".gitignore", "staged_only.txt", "am_file.txt", "ad_file.txt")
    (orphan / "am_file.txt").write_text("v1 + unstaged\n", encoding="utf-8")
    (orphan / "ad_file.txt").unlink()
    (orphan / "ita_orphan.txt").write_text("orphan ita\n", encoding="utf-8")
    git_run(orphan, "add", "-N", "ita_orphan.txt")
    (orphan / "untracked_orphan.txt").write_text("orphan untracked\n", encoding="utf-8")
    (orphan / ".env.local").write_text("SECRET=1\n", encoding="utf-8")

    orphan_dst = orphan / ".worktrees" / f"port-{ids.port_id}"
    o_branch, o_digest, o_ign, o_warns = clone_dirty_worktree(
        str(orphan),
        str(orphan_dst),
        ids,
        tmp_path / "orphan_patches",
        PortOptions(cwd_realpath=str(orphan)),
    )
    assert o_branch == f"port/{ids.port_id}/main"
    assert o_digest == compute_porcelain_v2_digest(str(orphan))
    assert any(w.code == "INFO_ORPHAN_BRANCH_CLONED" for w in o_warns)
    assert (orphan_dst / "staged_only.txt").read_text(encoding="utf-8") == "orphan staged\n"
    assert (orphan_dst / "am_file.txt").read_text(encoding="utf-8") == "v1 + unstaged\n"
    assert not (orphan_dst / "ad_file.txt").exists()
    assert (orphan_dst / "ita_orphan.txt").read_text(encoding="utf-8") == "orphan ita\n"
    assert (orphan_dst / ".env.local").is_file() and o_ign == [".env.local"]

    # 2. Detached HEAD repo
    det = _init_repo_with_commit(tmp_path / "det_src", branch="main")
    head_sha = git_run(det, "rev-parse", "HEAD")
    git_run(det, "checkout", "--detach", head_sha)
    (det / "README.md").write_text("# Edited on detached HEAD\n", encoding="utf-8")
    det_ids = _make_ids(hex_tok="9c2d")
    det_dst = det / ".worktrees" / f"port-{det_ids.port_id}"
    d_branch, d_digest, _, d_warns = clone_dirty_worktree(
        str(det),
        str(det_dst),
        det_ids,
        tmp_path / "det_patches",
        PortOptions(cwd_realpath=str(det)),
    )
    assert d_branch is None
    assert git_run(det_dst, "rev-parse", "HEAD") == head_sha
    assert inspect_git_state(str(det_dst)).branch is None
    assert d_digest == compute_porcelain_v2_digest(str(det))
    assert any(w.code == "INFO_DETACHED_HEAD_PORTED" for w in d_warns)

    # 3. Superproject with initialized dirty/drifted submodule + uninitialized submodule
    sub1_remote = _init_repo_with_commit(tmp_path / "sub1_remote", branch="main")
    (sub1_remote / "lib.py").write_text("v = 1\n", encoding="utf-8")
    git_run(sub1_remote, "add", "lib.py")
    git_run(sub1_remote, "commit", "-m", "sub v1")
    c1 = git_run(sub1_remote, "rev-parse", "HEAD")
    (sub1_remote / "lib.py").write_text("v = 2\n", encoding="utf-8")
    git_run(sub1_remote, "commit", "-am", "sub v2")
    c2 = git_run(sub1_remote, "rev-parse", "HEAD")

    sub2_remote = _init_repo_with_commit(tmp_path / "sub2_remote", branch="main")

    sup = _init_repo_with_commit(tmp_path / "sup_src", branch="main")
    git_run(sup, "-c", "protocol.file.allow=always", "submodule", "add", str(sub1_remote), "libs/sub1")
    git_run(sup, "-c", "protocol.file.allow=always", "submodule", "add", str(sub2_remote), "libs/sub2")
    git_run(sup / "libs" / "sub1", "checkout", c1)
    git_run(sup, "add", ".gitmodules", "libs/sub1", "libs/sub2")
    git_run(sup, "commit", "-m", "add submodules")

    # Deinit libs/sub2 so it starts uninitialized (`-`), and drift + dirty libs/sub1 (`+` + rename + untracked)
    git_run(sup, "submodule", "deinit", "-f", "libs/sub2")
    git_run(sup / "libs" / "sub1", "checkout", c2)
    git_run(sup / "libs" / "sub1", "mv", "lib.py", "lib_renamed.py")
    (sup / "libs" / "sub1" / "lib_renamed.py").write_text("v = 3\n", encoding="utf-8")
    (sup / "libs" / "sub1" / "sub_untracked.txt").write_text("hello sub\n", encoding="utf-8")

    sm_ids = _make_ids(hex_tok="7e3f")
    sup_dst = sup / ".worktrees" / f"port-{sm_ids.port_id}"
    sm_branch, sm_digest, _, sm_warns = clone_dirty_worktree(
        str(sup),
        str(sup_dst),
        sm_ids,
        tmp_path / "sm_patches",
        PortOptions(cwd_realpath=str(sup)),
    )
    assert sm_branch == f"port/{sm_ids.port_id}/main"
    assert sm_digest == compute_porcelain_v2_digest(str(sup))
    assert not (sup_dst / "libs" / "sub1" / "lib.py").exists()
    assert (sup_dst / "libs" / "sub1" / "lib_renamed.py").read_text(encoding="utf-8") == "v = 3\n"
    assert (sup_dst / "libs" / "sub1" / "sub_untracked.txt").read_text(encoding="utf-8") == "hello sub\n"
    assert inspect_git_state(str(sup_dst)).submodule_statuses.get("libs/sub2") == "-"
    warn_codes = {w.code for w in sm_warns}
    assert "WARN_SUBMODULE_SYNCED" in warn_codes
    assert "INFO_SUBMODULE_UNINITIALIZED_PRESERVED" in warn_codes


def test_clone_dirty_worktree_mismatch_aborts_and_cleans_up_worktree_and_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentic_venv.git_ops as git_ops_mod

    repo = _init_repo_with_commit(tmp_path / "mismatch_repo", branch="main")
    (repo / "README.md").write_text("dirty edit\n", encoding="utf-8")
    ids = _make_ids(hex_tok="bad1")
    dst_wt = repo / ".worktrees" / f"port-{ids.port_id}"

    real_digest_fn = git_ops_mod.compute_porcelain_v2_digest
    calls = 0

    def _skewed_digest(wt_root: str) -> str:
        nonlocal calls
        calls += 1
        if canonical_path(wt_root) == canonical_path(dst_wt):
            return "0" * 64
        return real_digest_fn(wt_root)

    monkeypatch.setattr(git_ops_mod, "compute_porcelain_v2_digest", _skewed_digest)

    with pytest.raises(PortSessionError) as exc_mm:
        clone_dirty_worktree(
            str(repo),
            str(dst_wt),
            ids,
            tmp_path / "mm_patches",
            PortOptions(cwd_realpath=str(repo)),
        )
    assert exc_mm.value.code == "ERR_WORKTREE_CLONE_MISMATCH"
    assert exc_mm.value.exit_code == ExitCode.AUTO_ROLLED_BACK
    assert not dst_wt.exists()
    branches = git_run(repo, "branch", "--list", f"port/{ids.port_id}/*")
    assert branches == ""
    excl_file = Path(git_run(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    if excl_file.is_file():
        assert ids.port_id not in excl_file.read_text(encoding="utf-8")


def test_clone_plain_dir_cow_preserves_symlinks_and_respects_shallow(tmp_path: Path) -> None:
    src = tmp_path / "plain_src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (src / ".port_session" / "ps-old").mkdir(parents=True)
    (src / ".port_session" / "ps-old" / "capsule.md").write_text("skip me\n", encoding="utf-8")
    (src / "node_modules" / "dep").mkdir(parents=True)
    (src / "node_modules" / "dep" / "idx.js").write_text("1\n", encoding="utf-8")
    os.symlink("sub/app.py", src / "app_link.py")

    dst = tmp_path / "plain_dst"
    warn = clone_plain_dir_cow(str(src), str(dst), shallow=True)
    assert warn.code == "INFO_PLAIN_DIR_COW_CLONED"
    assert (dst / "sub" / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert os.path.islink(dst / "app_link.py")
    assert os.readlink(dst / "app_link.py") == "sub/app.py"
    assert not (dst / ".port_session").exists()
    assert not (dst / "node_modules").exists()


# ---------------------------------------------------------------------------
# 3. TransactionManager & Deterministic Rollback Engine
# ---------------------------------------------------------------------------


def _make_journal(
    ids: PortIds,
    workdir: Path,
    backup_dir: Path,
    git_exclude_path: str | None = None,
    wt_journal: WorktreeJournal | None = None,
    disp_mode: str = "keep",
) -> RollbackJournalV2:
    return RollbackJournalV2(
        port_uuid=ids.port_uuid,
        port_id=ids.port_id,
        lifecycle_state="INIT",
        created_at="2026-12-11T21:30:00Z",
        agy_plugin_ids=[ids.port_id, ids.agy_pv_id, ids.agy_pu_id],
        source_vendor="claude",
        target_vendor="codex",
        workdir_realpath=canonical_path(workdir),
        git_exclude_path=git_exclude_path,
        git_worktree=wt_journal or WorktreeJournal(mode="in-place", is_git=False),
        source_disposition=SourceDispositionJournal(
            session_id="31f3f224-f440-41ac-9244-b27ff054116d",
            source_cwd_realpath=canonical_path(workdir),
            mode=disp_mode,  # type: ignore[arg-type]
            backup_dir=str(backup_dir),
            target_session_id=ids.target_session_id,
        ),
    )


def test_transactions_acyclic_import_and_archive_0700_0600_modes(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    # Verify transactions.py never imports concrete adapters at runtime (in a clean interpreter)
    chk = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, agentic_venv.transactions; "
            "assert not any(m in sys.modules for m in ("
            "'agentic_venv.adapters.claude', 'agentic_venv.adapters.codex', 'agentic_venv.adapters.agy'))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert chk.returncode == 0, chk.stderr

    archive_base = hermetic_env["port_home"]
    ids = _make_ids()
    archive_root = archive_base / "archives" / ids.port_uuid
    ws = tmp_path / "ws"
    ws.mkdir()

    tx = TransactionManager(archive_root, ids)
    tx.initialize(_make_journal(ids, ws, archive_root / "backup" / "source"))

    assert stat.S_IMODE(archive_root.stat().st_mode) == 0o700
    rb_file = archive_root / "rollback.json"
    assert rb_file.is_file()
    assert stat.S_IMODE(rb_file.stat().st_mode) == 0o600

    # Transition through 2PC states -> creates ~/.port_session/by-id/<port-id> symlink on SOURCE_DISPOSED / COMPLETED
    tx.transition("BACKED_UP")
    tx.transition("TARGET_MATERIALIZED")
    tx.transition("TARGET_VALIDATED")
    assert not (archive_base / "by-id" / ids.port_id).exists()

    tx.transition("COMPLETED")
    by_id_link = archive_base / "by-id" / ids.port_id
    assert by_id_link.is_symlink()
    assert canonical_path(by_id_link) == canonical_path(archive_root)


def test_write_file_tracked_and_fenced_block_zero_byte_unlink_and_user_mod_guard(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    archive_base = hermetic_env["port_home"]
    ids = _make_ids()
    archive_root = archive_base / "archives" / ids.port_uuid
    ws = tmp_path / "ws_files"
    ws.mkdir()

    existing_file = ws / "existing.txt"
    existing_file.write_bytes(b"original\x00bytes\n")
    existing_file.chmod(0o644)

    existing_md = ws / "AGENTS.md"
    existing_md.write_text(
        "# Project Rules\n\n"
        "<!-- BEGIN PORT-SESSION:ps-9999 source=agy session=other -->\n"
        "Other active port\n"
        "<!-- END PORT-SESSION:ps-9999 -->\n",
        encoding="utf-8",
    )

    tx = TransactionManager(archive_root, ids)
    tx.initialize(_make_journal(ids, ws, archive_root / "backup" / "source"))

    # 1. Created non-empty file, 0-byte created file, and overwritten existing file via write_file_tracked / write_created_file
    created_rule = ws / ".claude" / "rules" / f"{ids.port_id}-rule.md"
    tx.write_created_file(created_rule, "rule body\n")
    zero_byte_created = ws / ".port_session" / ids.port_id / "empty.marker"
    tx.write_file_tracked(zero_byte_created, b"")
    tx.write_file_tracked(existing_file, b"temporary ported bytes\n")

    # 2. Fenced edit on non-existent AGENTS.override.md (MUST unlink on rollback, never leave 0 bytes!)
    override_md = ws / "AGENTS.override.md"
    tx.apply_fenced_edit(
        override_md,
        ids.port_id,
        f"<!-- BEGIN PORT-SESSION:{ids.port_id} -->\noverride instructions\n<!-- END PORT-SESSION:{ids.port_id} -->\n",
    )

    # 3. Fenced block on existing AGENTS.md + concurrent user edit outside fence!
    tx.write_fenced_block(existing_md, ids.port_id, "Ported memory index", meta_kv="source=claude session=123")
    existing_md.write_text(
        existing_md.read_text(encoding="utf-8") + "\n## User Added Section\nKeep this!\n",
        encoding="utf-8",
    )

    # 4. Simulate user modifying created_rule -> rollback without --force MUST block with zero destructive changes!
    created_rule.write_text("user customized rule\n", encoding="utf-8")
    with pytest.raises(PortSessionError) as exc_mod:
        TransactionManager.execute_rollback(ids.port_id, adapters={}, archive_base=archive_base, force=False)
    assert exc_mod.value.code == "ERR_ROLLBACK_MODIFIED_BY_USER"
    assert exc_mod.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    # Zero destructive changes occurred on block:
    assert override_md.exists()
    assert zero_byte_created.exists()

    # 5. Rollback with force=True (note: by-id symlink wasn't created yet -> exercises fallback archives/* scan!)
    journal_rb, warns = TransactionManager.execute_rollback(
        ids.port_id, adapters={}, archive_base=archive_base, force=True, restore_source=False
    )
    assert journal_rb.lifecycle_state == "ROLLED_BACK"
    assert warns == []
    assert not created_rule.exists()
    assert not (ws / ".claude" / "rules").exists()  # created_dirs pruned cleanly!
    assert not zero_byte_created.exists()
    assert not override_md.exists()  # 0-byte trap prevented!
    assert existing_file.read_bytes() == b"original\x00bytes\n"
    assert stat.S_IMODE(existing_file.stat().st_mode) == 0o644

    restored_md = existing_md.read_text(encoding="utf-8")
    assert f"PORT-SESSION:{ids.port_id}" not in restored_md
    assert "PORT-SESSION:ps-9999" in restored_md
    assert "## User Added Section\nKeep this!" in restored_md


def test_apply_json_and_toml_merge_preserve_dotted_keys_comments_and_restore_backups(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    archive_base = hermetic_env["port_home"]
    ids = _make_ids(hex_tok="c0de")
    archive_root = archive_base / "archives" / ids.port_uuid
    ws = tmp_path / "ws_ast"
    ws.mkdir()

    # Seed ~/.claude.json with dotted repo path `/Users/gonzalo.raposo/repo` and pre-existing MCP `gh`
    claude_json = ws / ".claude.json"
    dotted_proj = "/Users/gonzalo.raposo/contribution/repo.v2"
    claude_json.write_text(
        json.dumps(
            {
                "projects": {
                    dotted_proj: {
                        "mcpServers": {
                            "gh": {"command": "gh-mcp", "args": ["--orig"]},
                        }
                    }
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Seed hooks.json with a pre-existing user hook alongside where we will inject a ps-c0de hook
    hooks_json = ws / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-guard"}]}
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Seed Codex config.toml with user comments + pre-existing untrusted entry for one path
    codex_toml = ws / "config.toml"
    existing_wt_key = "/Users/gonzalo.raposo/repo.existing"
    new_wt_key = f"/Users/gonzalo.raposo/repo/.worktrees/port-{ids.port_id}"
    codex_toml.write_text(
        '# Keep my top-level comment!\nmodel = "gpt-5.4"\n\n'
        f'[projects."{existing_wt_key}"]\ntrust_level = "untrusted"\n',
        encoding="utf-8",
    )

    tx = TransactionManager(archive_root, ids)
    tx.initialize(_make_journal(ids, ws, archive_root / "backup" / "source"))

    # 1. JSON merge on dotted project keys (overwriting `gh` and adding `sentry`)
    def _mutate_claude(doc: dict[str, Any]) -> dict[str, Any]:
        mcps = doc["projects"][dotted_proj]["mcpServers"]
        mcps["gh"] = {"command": "gh-mcp", "args": ["--ported-override"]}
        mcps["sentry"] = {"command": "sentry-mcp", "args": []}
        return doc

    tx.apply_json_merge(
        claude_json,
        tracked_key_paths=[
            ["projects", dotted_proj, "mcpServers", "gh"],
            ["projects", dotted_proj, "mcpServers", "sentry"],
        ],
        mutator=_mutate_claude,
    )
    # Concurrent user edit on claude_json after port!
    c_after = json.loads(claude_json.read_text(encoding="utf-8"))
    c_after["projects"][dotted_proj]["mcpServers"]["user_added"] = {"command": "custom"}
    claude_json.write_text(json.dumps(c_after, indent=2) + "\n", encoding="utf-8")

    # 2. JSON merge with array_match_substr on hooks.json
    def _mutate_hooks(doc: dict[str, Any]) -> dict[str, Any]:
        doc["hooks"]["PreToolUse"][0]["hooks"].append(
            {"type": "command", "command": f"/path/.port_session/{ids.port_id}/shim.py"}
        )
        doc["hooks"]["SessionStart"] = [
            {"matcher": ".*", "hooks": [{"type": "command", "command": f"/gate/{ids.port_id}/run.py"}]}
        ]
        return doc

    tx.apply_json_merge(
        hooks_json,
        tracked_key_paths=[],
        mutator=_mutate_hooks,
        array_match_substr=ids.port_id,
    )
    # Force surgical branch on hooks.json via concurrent user top-level key
    h_after = json.loads(hooks_json.read_text(encoding="utf-8"))
    h_after["userNote"] = "keep"
    hooks_json.write_text(json.dumps(h_after, indent=2) + "\n", encoding="utf-8")

    # 3. TOML merge via upsert_codex_project_trust + concurrent user comment/key/table
    merged_toml, segs = upsert_codex_project_trust(codex_toml, [existing_wt_key, new_wt_key])
    tx.apply_toml_merge(codex_toml, tracked_key_paths=segs, new_toml=merged_toml)
    cur_t = codex_toml.read_text(encoding="utf-8").replace(
        'model = "gpt-5.4"\n',
        'model = "gpt-5.4"\napproval_policy = "on-request"\n',
        1,
    )
    codex_toml.write_text(
        cur_t + '\n[mcp_servers.user_srv]\n# Concurrent user trailing comment\ncommand = "uvx"\n',
        encoding="utf-8",
    )

    tx.transition("COMPLETED")

    # Execute rollback via <port-uuid> lookup!
    journal_rb, _ = TransactionManager.execute_rollback(
        ids.port_uuid, adapters={}, archive_base=archive_base, restore_source=False
    )
    assert journal_rb.lifecycle_state == "ROLLED_BACK"

    # Check claude.json: `gh` restored to `--orig`, `sentry` deleted, `user_added` preserved, dotted key intact!
    c_final = json.loads(claude_json.read_text(encoding="utf-8"))
    mcps_final = c_final["projects"][dotted_proj]["mcpServers"]
    assert mcps_final["gh"] == {"command": "gh-mcp", "args": ["--orig"]}
    assert "sentry" not in mcps_final
    assert mcps_final["user_added"] == {"command": "custom"}

    # Check hooks.json: ps-c0de hooks and empty SessionStart pruned, user-guard & userNote preserved!
    h_final = json.loads(hooks_json.read_text(encoding="utf-8"))
    assert ids.port_id not in json.dumps(h_final)
    assert h_final["userNote"] == "keep"
    assert h_final["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-guard"}]}
    ]
    assert "SessionStart" not in h_final["hooks"]

    # Check config.toml: comments + concurrent key preserved, existing_wt_key restored to "untrusted", new_wt_key removed!
    t_raw = codex_toml.read_text(encoding="utf-8")
    assert "# Keep my top-level comment!" in t_raw
    assert "# Concurrent user trailing comment" in t_raw
    t_doc = tomlkit.parse(t_raw)
    assert t_doc["approval_policy"] == "on-request"
    assert t_doc["mcp_servers"]["user_srv"]["command"] == "uvx"
    assert t_doc["projects"][existing_wt_key]["trust_level"] == "untrusted"
    assert new_wt_key not in t_doc["projects"]


def test_execute_rollback_end_to_end_worktree_teardown_exclude_clean_and_adapter_hooks(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    repo = _init_repo_with_commit(tmp_path / "e2e_rb_repo", branch="feat/rb")
    (repo / "tracked.txt").write_text("dirty unstaged\n", encoding="utf-8")

    # Seed pre-existing info/exclude content + another active port's exclude block!
    excl_path = Path(git_run(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    excl_path.parent.mkdir(parents=True, exist_ok=True)
    excl_path.write_text("# Global repo exclude\n*.bak\n", encoding="utf-8")
    git_exclude_upsert(str(repo), "ps-keep", ["/.agents/plugins/ps-keep/"])
    baseline_exclude_bytes = excl_path.read_bytes()

    ids = _make_ids(hex_tok="f00d")
    dst_wt = repo / ".worktrees" / f"port-{ids.port_id}"
    archive_base = hermetic_env["port_home"]
    archive_root = archive_base / "archives" / ids.port_uuid

    branch, post_sha, _, _ = clone_dirty_worktree(
        str(repo),
        str(dst_wt),
        ids,
        archive_root / "patches",
        PortOptions(cwd_realpath=str(repo)),
    )
    assert branch == f"port/{ids.port_id}/feat/rb"

    tx = TransactionManager(archive_root, ids)
    wt_journal = WorktreeJournal(
        mode="new",
        is_git=True,
        main_checkout_root=str(repo),
        created_worktree_path=str(dst_wt),
        created_branch=branch,
        post_clone_porcelain_sha256=post_sha,
    )
    tx.initialize(
        _make_journal(
            ids,
            dst_wt,
            archive_root / "backup" / "source",
            git_exclude_path=str(excl_path),
            wt_journal=wt_journal,
            disp_mode="archive",
        )
    )
    # Materialize tracked fence edit + capsule inside dst_wt, plus ephemeral pu-<hex> plugin & codex profile
    tx.write_fenced_block(dst_wt / "README.md", ids.port_id, "Ported README note")
    tx.write_created_file(dst_wt / ".port_session" / ids.port_id / "capsule.md", "# Capsule\n")
    pu_dir = hermetic_env["gemini_dir"] / "config" / "plugins" / ids.agy_pu_id
    pu_dir.mkdir(parents=True, exist_ok=True)
    (pu_dir / "plugin.json").write_text('{"name": "pu-f00d"}\n', encoding="utf-8")
    codex_prof = hermetic_env["codex_dir"] / f"{ids.port_id}.config.toml"
    codex_prof.write_text('model = "gpt-5.4"\n', encoding="utf-8")

    # Seed manifest.json in archive_root to verify rolled_back=True update
    manifest_file = archive_root / "manifest.json"
    manifest_file.write_text(json.dumps({"schema_version": 2, "rolled_back": False}) + "\n", encoding="utf-8")

    tx.transition("SOURCE_DISPOSED")
    tx.transition("COMPLETED")

    # Dirty the new worktree with an extra user file -> rollback without --force MUST raise ERR_ROLLBACK_WORKTREE_DIRTY!
    user_extra = dst_wt / "user_work_in_progress.py"
    user_extra.write_text("important = True\n", encoding="utf-8")
    src_stub = _RecordingAdapter(
        "claude",
        restore_warnings=[DiagnosticWarning(code="WARN_RESTORE_NOTE", severity="info", message="restored")],
    )
    dst_stub = _RecordingAdapter(
        "codex",
        cleanup_warnings=[DiagnosticWarning(code="WARN_CLEANUP_NOTE", severity="info", message="cleaned")],
    )
    adapters: dict[Any, Any] = {"claude": src_stub, "codex": dst_stub}

    with pytest.raises(PortSessionError) as exc_dirty_wt:
        TransactionManager.execute_rollback(ids.port_id, adapters=adapters, archive_base=archive_base, force=False)
    assert exc_dirty_wt.value.code == "ERR_ROLLBACK_WORKTREE_DIRTY"
    assert exc_dirty_wt.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert dst_wt.exists() and user_extra.exists()

    # Remove user's extra file so worktree matches post_clone_porcelain_sha256 -> clean rollback via <port-id> symlink!
    user_extra.unlink()
    rb_journal, rb_warns = TransactionManager.execute_rollback(
        ids.port_id,
        adapters=adapters,
        archive_base=archive_base,
        force=False,
        restore_source=True,
        strict_db_restore=True,
    )
    assert rb_journal.lifecycle_state == "ROLLED_BACK"
    assert {w.code for w in rb_warns} == {"WARN_CLEANUP_NOTE", "WARN_RESTORE_NOTE"}
    assert dst_stub.cleanup_calls == [(ids.target_session_id, False)]
    assert src_stub.restore_calls == [("31f3f224-f440-41ac-9244-b27ff054116d", True)]

    # Worktree, branch, pu-<hex>, codex profile, and info/exclude fence are all 100% gone & byte-clean!
    assert not dst_wt.exists()
    assert git_run(repo, "branch", "--list", branch) == ""
    assert excl_path.read_bytes() == baseline_exclude_bytes
    assert not pu_dir.exists()
    assert not codex_prof.exists()
    assert json.loads(manifest_file.read_text(encoding="utf-8"))["rolled_back"] is True


def test_bare_linked_submodule_placement_env_skip_flags_and_empty_merge_unlink(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    ids = _make_ids(hex_tok="b47e")
    idle = LivenessReport(status="IDLE")

    # 1. Bare repository linked worktree -> places `new` worktree as sibling `<dirname>/<basename>-<port-id>`
    src_seed = _init_repo_with_commit(tmp_path / "seed_for_bare", branch="main")
    bare_repo = tmp_path / "srv" / "repo.git"
    bare_repo.parent.mkdir(parents=True)
    git_run(tmp_path, "clone", "--bare", str(src_seed), str(bare_repo))
    linked_wt = tmp_path / "srv" / "wt-main"
    git_run(bare_repo, "worktree", "add", "-b", "work", str(linked_wt), "main")

    bare_st = inspect_git_state(str(linked_wt))
    assert bare_st.roots.case_kind == "bare_linked"
    m_bare, wt_bare, _, _ = resolve_worktree_plan(
        PortOptions(cwd_realpath=str(linked_wt), on_source="keep", worktree_mode="auto"),
        bare_st,
        idle,
        ids,
    )
    assert m_bare == "new"
    assert wt_bare == canonical_path(tmp_path / "srv" / f"wt-main-{ids.port_id}")

    # 2. `--skip-env-files`, `--no-copy-ignored-local`, and 0-byte `git add -N` file
    (linked_wt / ".gitignore").write_text(".env\nCLAUDE.local.md\n", encoding="utf-8")
    git_run(linked_wt, "add", ".gitignore")
    git_run(linked_wt, "commit", "-m", "ignore")
    (linked_wt / ".env").write_text("SECRET=abc\n", encoding="utf-8")
    (linked_wt / "CLAUDE.local.md").write_text("keep local md\n", encoding="utf-8")
    (linked_wt / "empty_ita.txt").write_bytes(b"")
    git_run(linked_wt, "add", "-N", "empty_ita.txt")

    _, dig_skip_env, ign_skip_env, _ = clone_dirty_worktree(
        str(linked_wt),
        wt_bare,
        ids,
        tmp_path / "p_skip_env",
        PortOptions(cwd_realpath=str(linked_wt), skip_env_files=True),
    )
    assert dig_skip_env == compute_porcelain_v2_digest(str(linked_wt))
    assert ign_skip_env == ["CLAUDE.local.md"]
    assert not (Path(wt_bare) / ".env").exists()
    assert (Path(wt_bare) / "CLAUDE.local.md").is_file()
    assert (Path(wt_bare) / "empty_ita.txt").is_file()

    # 3. Newly created JSON and TOML files (`existed_before=False`) unlinked when surgical rollback empties them
    archive_base = hermetic_env["port_home"]
    archive_root = archive_base / "archives" / ids.port_uuid
    ws = tmp_path / "ws_new_merge"
    ws.mkdir()
    tx = TransactionManager(archive_root, ids)
    tx.initialize(_make_journal(ids, ws, archive_root / "backup" / "source"))

    new_mcp_json = ws / ".mcp.json"
    tx.apply_json_merge(
        new_mcp_json,
        tracked_key_paths=[["mcpServers", "gh"]],
        mutator=lambda d: {"mcpServers": {"gh": {"command": "gh-mcp"}}},
    )
    # Reformat whitespace so sha256 != post_sha256 -> exercises surgical empty-dict unlink branch!
    new_mcp_json.write_text('{"mcpServers":{"gh":{"command":"gh-mcp"}}}\n', encoding="utf-8")

    new_codex_toml = ws / ".codex" / "config.toml"
    tx.apply_toml_merge(
        new_codex_toml,
        tracked_key_paths=[["mcp_servers", "gh"]],
        new_toml='[mcp_servers.gh]\ncommand = "gh-mcp"\n',
    )
    new_codex_toml.write_text('# comment only after removal\n[mcp_servers.gh]\ncommand = "gh-mcp"\n', encoding="utf-8")

    rb_j, _ = TransactionManager.execute_rollback(
        ids.port_id, adapters={}, archive_base=archive_base, restore_source=False
    )
    assert rb_j.lifecycle_state == "ROLLED_BACK"
    assert not new_mcp_json.exists()
    assert not new_codex_toml.exists()


# ---------------------------------------------------------------------------
# 4. Pair Review Regression Tests (C-1, C-2, I-1, I-2, I-3, M-1)
# ---------------------------------------------------------------------------


def test_c1_clone_dirty_worktree_rejects_existing_target_dir_without_data_loss(tmp_path: Path) -> None:
    repo = _init_repo_with_commit(tmp_path / "c1_repo", branch="main")
    existing_dst = tmp_path / "pre_existing_user_dir"
    existing_dst.mkdir()
    precious = existing_dst / "precious_notes.txt"
    precious.write_text("DO NOT DELETE ME\n", encoding="utf-8")

    ids = _make_ids(hex_tok="c100")
    with pytest.raises(PortSessionError) as exc:
        clone_dirty_worktree(
            str(repo),
            str(existing_dst),
            ids,
            tmp_path / "c1_patches",
            PortOptions(cwd_realpath=str(repo), worktree_dir=str(existing_dst)),
        )

    assert exc.value.code == "ERR_TARGET_DIR_EXISTS"
    assert exc.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert existing_dst.is_dir()
    assert precious.is_file()
    assert precious.read_text(encoding="utf-8") == "DO NOT DELETE ME\n"


def test_c2_multi_mutation_same_path_rollback_and_user_edit_protection(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    archive_base = hermetic_env["port_home"]

    # Repro 1: Strategy C re-renders and overwrites capsule.md via two `write_created_file` calls
    ids1 = _make_ids(port_uuid="0193b5e2-7c40-7a11-9b88-c2011c90e3d1", hex_tok="c201")
    arch1 = archive_base / "archives" / ids1.port_uuid
    ws1 = tmp_path / "ws_c2_1"
    ws1.mkdir()
    tx1 = TransactionManager(arch1, ids1)
    tx1.initialize(_make_journal(ids1, ws1, arch1 / "backup" / "source"))

    capsule = ws1 / ".port_session" / ids1.port_id / "capsule.md"
    tx1.write_created_file(capsule, "# Capsule v1 (hybrid)\n")
    tx1.write_created_file(capsule, "# Capsule v2 (downgraded to capsule + warning)\n")
    tx1.transition("COMPLETED")

    # Untouched v2 MUST roll back cleanly with force=False and unlink capsule!
    rb1, _ = TransactionManager.execute_rollback(
        ids1.port_id, adapters={}, archive_base=archive_base, force=False, restore_source=False
    )
    assert rb1.lifecycle_state == "ROLLED_BACK"
    assert not capsule.exists()

    # Repro 2: `write_created_file` followed by `apply_json_merge`, then user adds a custom key
    ids2 = _make_ids(port_uuid="0193b5e2-7c40-7a11-9b88-c2021c90e3d1", hex_tok="c202")
    arch2 = archive_base / "archives" / ids2.port_uuid
    ws2 = tmp_path / "ws_c2_2"
    ws2.mkdir()
    tx2 = TransactionManager(arch2, ids2)
    tx2.initialize(_make_journal(ids2, ws2, arch2 / "backup" / "source"))

    cfg = ws2 / "settings.json"
    tx2.write_created_file(cfg, json.dumps({"base": 1}, indent=2) + "\n")
    tx2.apply_json_merge(
        cfg,
        tracked_key_paths=[["ported"]],
        mutator=lambda d: {**d, "ported": True},
    )
    tx2.transition("COMPLETED")

    # User edits settings.json after port
    user_payload = json.dumps({"base": 1, "ported": True, "userKey": "precious"}, indent=2) + "\n"
    cfg.write_text(user_payload, encoding="utf-8")

    # Rollback with force=False MUST raise ERR_ROLLBACK_MODIFIED_BY_USER with ZERO disk changes!
    with pytest.raises(PortSessionError) as exc_mod:
        TransactionManager.execute_rollback(
            ids2.port_id, adapters={}, archive_base=archive_base, force=False, restore_source=False
        )
    assert exc_mod.value.code == "ERR_ROLLBACK_MODIFIED_BY_USER"
    assert exc_mod.value.exit_code == ExitCode.PREFLIGHT_BLOCKED
    assert cfg.is_file()
    assert cfg.read_text(encoding="utf-8") == user_payload

    # Rollback with force=True succeeds and unlinks cfg
    rb2, _ = TransactionManager.execute_rollback(
        ids2.port_id, adapters={}, archive_base=archive_base, force=True, restore_source=False
    )
    assert rb2.lifecycle_state == "ROLLED_BACK"
    assert not cfg.exists()


def test_i1_rollback_survives_permission_error_on_vendor_config_dirs(
    tmp_path: Path, hermetic_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_base = hermetic_env["port_home"]
    ids = _make_ids(port_uuid="0193b5e2-7c40-7a11-9b88-11011c90e3d1", hex_tok="1101")
    arch = archive_base / "archives" / ids.port_uuid
    ws = tmp_path / "ws_i1"
    ws.mkdir()

    tx = TransactionManager(arch, ids)
    tx.initialize(_make_journal(ids, ws, arch / "backup" / "source"))
    f = ws / "ported_note.md"
    tx.write_created_file(f, "note\n")
    tx.transition("COMPLETED")

    gemini_cfg_str = str(hermetic_env["gemini_dir"] / "config")
    codex_dir_str = str(hermetic_env["codex_dir"])
    real_stat = Path.stat
    real_lstat = os.lstat

    def _sandbox_stat(self_p: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        s = os.fspath(self_p)
        if s.startswith(gemini_cfg_str) or s.startswith(codex_dir_str):
            raise PermissionError(1, "Operation not permitted", s)
        return real_stat(self_p, *args, **kwargs)

    def _sandbox_lstat(path_arg: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        s = os.fspath(path_arg)
        if s.startswith(gemini_cfg_str) or s.startswith(codex_dir_str):
            raise PermissionError(1, "Operation not permitted", s)
        return real_lstat(path_arg, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _sandbox_stat)
    monkeypatch.setattr(os, "lstat", _sandbox_lstat)

    rb, _ = TransactionManager.execute_rollback(
        ids.port_id, adapters={}, archive_base=archive_base, restore_source=False
    )
    assert rb.lifecycle_state == "ROLLED_BACK"
    assert not f.exists()


def test_i2_multi_port_out_of_order_rollback_unlinks_zero_byte_agents_override(
    tmp_path: Path, hermetic_env: dict[str, Path]
) -> None:
    archive_base = hermetic_env["port_home"]
    ws = tmp_path / "ws_i2"
    ws.mkdir()
    override_md = ws / "AGENTS.override.md"
    assert not override_md.exists()

    ids1 = _make_ids(port_uuid="0193b5e2-7c40-7a11-9b88-11111c90e3d1", hex_tok="1111")
    arch1 = archive_base / "archives" / ids1.port_uuid
    tx1 = TransactionManager(arch1, ids1)
    tx1.initialize(_make_journal(ids1, ws, arch1 / "backup" / "source"))
    tx1.write_fenced_block(override_md, ids1.port_id, "First port instructions")
    tx1.transition("COMPLETED")

    ids2 = _make_ids(port_uuid="0193b5e2-7c40-7a11-9b88-22221c90e3d1", hex_tok="2222")
    arch2 = archive_base / "archives" / ids2.port_uuid
    tx2 = TransactionManager(arch2, ids2)
    tx2.initialize(_make_journal(ids2, ws, arch2 / "backup" / "source"))
    tx2.write_fenced_block(override_md, ids2.port_id, "Second port instructions")
    tx2.transition("COMPLETED")

    # Roll back ps-1111 FIRST (keeps ps-2222 fence)
    TransactionManager.execute_rollback(ids1.port_id, adapters={}, archive_base=archive_base, restore_source=False)
    assert override_md.is_file()
    assert "Second port instructions" in override_md.read_text(encoding="utf-8")

    # Roll back ps-2222 SECOND -> MUST unlink AGENTS.override.md rather than writing a 0-byte mute trap!
    TransactionManager.execute_rollback(ids2.port_id, adapters={}, archive_base=archive_base, restore_source=False)
    assert not override_md.exists()


def test_i3_and_m1_untracked_nested_git_dir_custom_in_repo_worktree_and_case_rename(
    tmp_path: Path,
) -> None:
    repo = _init_repo_with_commit(tmp_path / "i3_repo", branch="main")
    (repo / "FooCase.py").write_text("case_v = 1\n", encoding="utf-8")
    git_run(repo, "add", "FooCase.py")
    git_run(repo, "commit", "-m", "add FooCase")

    # M-1: Case-only staged rename (git mv -f FooCase.py foocase.py) on APFS
    git_run(repo, "mv", "-f", "FooCase.py", "foocase.py")

    # I-3 Repro 1: Untracked nested Git repository directory (not in .gitmodules -> `nested_git/`)
    nested_git = repo / "vendor_scratch_repo"
    _init_repo_with_commit(nested_git, branch="main")
    (nested_git / "extra.txt").write_text("inside nested git\n", encoding="utf-8")

    # I-3 Repro 2: Custom `--worktree-dir` nested inside `repo` outside `.worktrees/`
    ids = _make_ids(hex_tok="1300")
    custom_in_repo_wt = repo / "custom-wt-dir"

    pre_digest = compute_porcelain_v2_digest(str(repo))
    branch, post_digest, _, _ = clone_dirty_worktree(
        str(repo),
        str(custom_in_repo_wt),
        ids,
        tmp_path / "i3_patches",
        PortOptions(cwd_realpath=str(repo), worktree_dir=str(custom_in_repo_wt)),
    )

    assert branch == f"port/{ids.port_id}/main"
    assert post_digest == pre_digest
    assert compute_porcelain_v2_digest(str(repo)) == pre_digest
    assert compute_porcelain_v2_digest(str(custom_in_repo_wt)) == pre_digest
    assert (custom_in_repo_wt / "vendor_scratch_repo" / "extra.txt").read_text(encoding="utf-8") == "inside nested git\n"
    assert (custom_in_repo_wt / "vendor_scratch_repo" / ".git").exists()
    assert (custom_in_repo_wt / "foocase.py").read_text(encoding="utf-8") == "case_v = 1\n"
