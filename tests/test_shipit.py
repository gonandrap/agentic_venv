"""Hermetic TDD tests for Task 1: scripts/shipit.sh and /shipit skills."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from conftest import git_run

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIPIT_SCRIPT = REPO_ROOT / "scripts" / "shipit.sh"
AGENTS_SKILL = REPO_ROOT / ".agents" / "skills" / "shipit" / "SKILL.md"
CLAUDE_SKILL = REPO_ROOT / ".claude" / "skills" / "shipit" / "SKILL.md"


def _setup_release_repo(tmp_path: Path, initial_version: str = "0.2.0") -> tuple[Path, Path]:
    """Create a hermetic bare origin.git + local main clone seeded with pyproject & __init__.py."""
    origin = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    origin.mkdir(parents=True, exist_ok=True)
    git_run(origin, "init", "--bare", "-b", "main")

    git_run(tmp_path, "clone", str(origin), str(clone))
    git_run(clone, "checkout", "-B", "main")

    (clone / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = ["hatchling"]\n'
        'build-backend = "hatchling.build"\n\n'
        '[project]\n'
        'name = "agentic-venv"\n'
        f'version = "{initial_version}"\n'
        'requires-python = ">=3.12"\n\n'
        '[project.urls]\n'
        'Repository = "https://github.com/gonandrap/agentic_venv"\n',
        encoding="utf-8",
    )
    pkg_dir = clone / "src" / "agentic_venv"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(
        '"""agentic-venv package."""\n\n'
        "from __future__ import annotations\n\n"
        f'__version__ = "{initial_version}"\n',
        encoding="utf-8",
    )
    (clone / "README.md").write_text("# agentic-venv\n", encoding="utf-8")

    git_run(clone, "add", "pyproject.toml", "src/agentic_venv/__init__.py", "README.md")
    git_run(clone, "commit", "-m", "feat: initial repository seed (#1)")
    git_run(clone, "push", "-u", "origin", "main")
    return origin, clone


def _run_shipit(
    cwd: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
    tmpdir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke scripts/shipit.sh hermetically with zero dependency on ~/.gitconfig."""
    assert SHIPIT_SCRIPT.is_file(), f"Missing {SHIPIT_SCRIPT}"
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_AUTHOR_NAME"] = "Shipit Test"
    env["GIT_AUTHOR_EMAIL"] = "shipit@test.local"
    env["GIT_COMMITTER_NAME"] = "Shipit Test"
    env["GIT_COMMITTER_EMAIL"] = "shipit@test.local"
    env["AGENTIC_VENV_SKIP_GH_RELEASE"] = "1"
    env["AGENTIC_VENV_SHIPIT_RETRY_DELAY"] = "0"
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        [str(SHIPIT_SCRIPT), *args],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_shipit_script_exists_and_is_executable() -> None:
    assert SHIPIT_SCRIPT.is_file(), "scripts/shipit.sh must exist"
    mode = SHIPIT_SCRIPT.stat().st_mode
    assert bool(mode & stat.S_IXUSR), "scripts/shipit.sh must be executable (0755)"


def test_help_flag_prints_usage_and_exits_zero(tmp_path: Path) -> None:
    _, clone = _setup_release_repo(tmp_path)
    for flag in ("-h", "--help"):
        res = _run_shipit(clone, flag)
        assert res.returncode == 0, res.stderr
        assert "--dry-run" in res.stdout
        assert "--base" in res.stdout
        assert "major|minor|patch" in res.stdout


def test_rejects_leading_v_and_malformed_arguments(tmp_path: Path) -> None:
    _, clone = _setup_release_repo(tmp_path)

    res_v = _run_shipit(clone, "v0.3.0")
    assert res_v.returncode == 1
    assert "drop the v — did you mean 0.3.0?" in res_v.stderr

    res_bad_ver = _run_shipit(clone, "0.3")
    assert res_bad_ver.returncode == 1

    res_unknown_opt = _run_shipit(clone, "--unknown-flag")
    assert res_unknown_opt.returncode == 1

    res_two_vers = _run_shipit(clone, "0.3.0", "0.4.0")
    assert res_two_vers.returncode == 1


def test_rejects_invalid_base_sha(tmp_path: Path) -> None:
    _, clone = _setup_release_repo(tmp_path)

    # Abbreviated SHA
    res_short = _run_shipit(clone, "0.3.0", "--base", "abcdef1")
    assert res_short.returncode == 1
    assert "40-character" in res_short.stderr

    # Uppercase hex SHA
    res_upper = _run_shipit(clone, "0.3.0", "--base", "A" * 40)
    assert res_upper.returncode == 1

    # Missing commit SHA
    res_missing = _run_shipit(clone, "0.3.0", "--base", "deadbeef" * 5)
    assert res_missing.returncode == 1

    # Commit exists locally on side branch, not an ancestor of origin/main
    git_run(clone, "checkout", "-b", "side")
    (clone / "README.md").write_text("# unmerged\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "wip: unmerged change")
    side_sha = git_run(clone, "rev-parse", "HEAD").strip()

    res_unmerged = _run_shipit(clone, "0.3.0", "--base", side_sha)
    assert res_unmerged.returncode == 1
    assert "ancestor" in res_unmerged.stderr or "origin/main" in res_unmerged.stderr


def test_rejects_dirty_working_tree_and_staged_changes(tmp_path: Path) -> None:
    _, clone = _setup_release_repo(tmp_path)

    # Unstaged tracked modification
    (clone / "README.md").write_text("# dirty\n", encoding="utf-8")
    res_unstaged = _run_shipit(clone, "0.2.0")
    assert res_unstaged.returncode == 1
    assert "README.md" in res_unstaged.stderr

    # Staged tracked modification
    git_run(clone, "add", "README.md")
    res_staged = _run_shipit(clone, "0.2.0")
    assert res_staged.returncode == 1
    assert "README.md" in res_staged.stderr


def test_rejects_head_mismatch_and_missing_origin(tmp_path: Path) -> None:
    _, clone = _setup_release_repo(tmp_path)
    origin_sha_short = git_run(clone, "rev-parse", "--short", "origin/main").strip()

    # Advance local main ahead of origin/main without pushing
    (clone / "README.md").write_text("# local ahead\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "feat: unpushed commit")
    local_sha_short = git_run(clone, "rev-parse", "--short", "HEAD").strip()

    res_ahead = _run_shipit(clone, "0.2.0")
    assert res_ahead.returncode == 1
    assert local_sha_short in res_ahead.stderr
    assert origin_sha_short in res_ahead.stderr

    # Remove origin remote
    git_run(clone, "remote", "remove", "origin")
    res_no_origin = _run_shipit(clone, "0.2.0")
    assert res_no_origin.returncode == 1
    assert "origin" in res_no_origin.stderr


def test_dry_run_produces_zero_mutations(tmp_path: Path) -> None:
    origin, clone = _setup_release_repo(tmp_path)
    wt_tmp = tmp_path / "wt_tmp"
    wt_tmp.mkdir()

    clone_refs_before = git_run(clone, "show-ref").strip()
    origin_refs_before = git_run(origin, "show-ref").strip()

    res = _run_shipit(clone, "--dry-run", "0.3.0", tmpdir=wt_tmp)
    assert res.returncode == 0, res.stderr
    assert "release/agentic-venv-0.3.0" in res.stdout
    assert "agentic-venv-0.3.0" in res.stdout
    assert "## What's changed" in res.stdout

    assert git_run(clone, "show-ref").strip() == clone_refs_before
    assert git_run(origin, "show-ref").strip() == origin_refs_before
    assert git_run(clone, "status", "--porcelain").strip() == ""
    assert list(wt_tmp.iterdir()) == []


def test_initial_release_default_and_explicit_same_version_keeps_main_untouched(tmp_path: Path) -> None:
    # Subcase A: no-arg initial release on brand-new repo with 0.2.0 in pyproject.toml
    origin_a, clone_a = _setup_release_repo(tmp_path / "a", initial_version="0.2.0")
    wt_tmp = tmp_path / "wt_tmp"
    wt_tmp.mkdir()
    main_sha_a = git_run(clone_a, "rev-parse", "main").strip()

    res_a = _run_shipit(clone_a, tmpdir=wt_tmp)
    assert res_a.returncode == 0, res_a.stderr

    # main and origin/main remain untouched
    assert git_run(clone_a, "rev-parse", "main").strip() == main_sha_a
    assert git_run(origin_a, "rev-parse", "refs/heads/main").strip() == main_sha_a

    # Annotated tag and release branch pushed to origin
    assert git_run(origin_a, "cat-file", "-t", "refs/tags/agentic-venv-0.2.0").strip() == "tag"
    rel_sha_a = git_run(origin_a, "rev-parse", "refs/heads/release/agentic-venv-0.2.0").strip()
    tag_commit_a = git_run(origin_a, "rev-parse", "refs/tags/agentic-venv-0.2.0^{commit}").strip()
    assert rel_sha_a == tag_commit_a
    assert git_run(origin_a, "rev-parse", f"{rel_sha_a}^").strip() == main_sha_a
    assert list(wt_tmp.iterdir()) == []

    # Subcase B: explicit "0.2.0" initial release when pyproject & __init__.py already equal "0.2.0"
    origin_b, clone_b = _setup_release_repo(tmp_path / "b", initial_version="0.2.0")
    res_b = _run_shipit(clone_b, "0.2.0", tmpdir=wt_tmp)
    assert res_b.returncode == 0, res_b.stderr
    assert git_run(origin_b, "cat-file", "-t", "refs/tags/agentic-venv-0.2.0").strip() == "tag"


def test_numeric_semver_bump_0_2_9_to_0_2_10_to_0_2_11_bumps_both_files(tmp_path: Path) -> None:
    origin, clone = _setup_release_repo(tmp_path, initial_version="0.2.0")
    wt_tmp = tmp_path / "wt_tmp"
    wt_tmp.mkdir()

    # Cut explicit 0.2.9 first
    res_9 = _run_shipit(clone, "0.2.9", tmpdir=wt_tmp)
    assert res_9.returncode == 0, res_9.stderr

    # Land a new PR commit on main and push to origin/main
    (clone / "README.md").write_text("# agentic-venv\n\nNew feature.\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "feat: add numeric semver support (#10)")
    git_run(clone, "push", "origin", "main")
    main_sha_10 = git_run(clone, "rev-parse", "main").strip()

    # Explicit 'patch' bump from 0.2.9 -> 0.2.10
    res_10 = _run_shipit(clone, "patch", tmpdir=wt_tmp)
    assert res_10.returncode == 0, res_10.stderr

    # Verify main stayed untouched at 0.2.0
    assert git_run(clone, "rev-parse", "main").strip() == main_sha_10
    assert 'version = "0.2.0"' in (clone / "pyproject.toml").read_text(encoding="utf-8")
    assert '__version__ = "0.2.0"' in (clone / "src" / "agentic_venv" / "__init__.py").read_text(encoding="utf-8")

    # Verify origin received release/agentic-venv-0.2.10 and annotated tag agentic-venv-0.2.10
    assert git_run(origin, "cat-file", "-t", "refs/tags/agentic-venv-0.2.10").strip() == "tag"
    rel_sha_10 = git_run(origin, "rev-parse", "refs/heads/release/agentic-venv-0.2.10").strip()
    assert git_run(origin, "rev-parse", "refs/tags/agentic-venv-0.2.10^{commit}").strip() == rel_sha_10
    assert git_run(origin, "rev-parse", f"{rel_sha_10}^").strip() == main_sha_10

    # Verify ONLY pyproject.toml and src/agentic_venv/__init__.py changed, both bumped to 0.2.10
    changed_files = sorted(
        git_run(origin, "diff", "--name-only", main_sha_10, rel_sha_10).strip().splitlines()
    )
    assert changed_files == ["pyproject.toml", "src/agentic_venv/__init__.py"]
    assert 'version = "0.2.10"' in git_run(origin, "show", f"{rel_sha_10}:pyproject.toml")
    assert '__version__ = "0.2.10"' in git_run(
        origin, "show", f"{rel_sha_10}:src/agentic_venv/__init__.py"
    )

    # Now origin has BOTH 0.2.9 and 0.2.10!
    # Lexicographical sort would erroneously pick "0.2.9" > "0.2.10".
    # Verify default bump picks 0.2.10 -> 0.2.11!
    (clone / "README.md").write_text("# agentic-venv\n\nAnother feature.\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "feat: follow-up improvement (#11)")
    git_run(clone, "push", "origin", "main")

    res_11 = _run_shipit(clone, tmpdir=wt_tmp)
    assert res_11.returncode == 0, res_11.stderr
    assert git_run(origin, "cat-file", "-t", "refs/tags/agentic-venv-0.2.11").strip() == "tag"
    assert 'version = "0.2.11"' in git_run(
        origin, "show", "refs/tags/agentic-venv-0.2.11:pyproject.toml"
    )
    assert '__version__ = "0.2.11"' in git_run(
        origin, "show", "refs/tags/agentic-venv-0.2.11:src/agentic_venv/__init__.py"
    )
    assert list(wt_tmp.iterdir()) == []


def test_base_sha_cuts_from_specified_main_ancestor_regardless_of_head(tmp_path: Path) -> None:
    origin, clone = _setup_release_repo(tmp_path, initial_version="0.2.0")
    green_sha = git_run(clone, "rev-parse", "main").strip()

    # Push a newer commit to origin/main
    (clone / "README.md").write_text("# newer untested main commit\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "feat: newer commit (#2)")
    git_run(clone, "push", "origin", "main")

    # Switch local checkout to an unrelated branch
    git_run(clone, "checkout", "-b", "worktree-branch")

    res = _run_shipit(clone, "0.3.0", "--base", green_sha)
    assert res.returncode == 0, res.stderr

    rel_sha = git_run(origin, "rev-parse", "refs/heads/release/agentic-venv-0.3.0").strip()
    assert git_run(origin, "rev-parse", f"{rel_sha}^").strip() == green_sha
    assert 'version = "0.3.0"' in git_run(origin, "show", f"{rel_sha}:pyproject.toml")
    assert '__version__ = "0.3.0"' in git_run(
        origin, "show", f"{rel_sha}:src/agentic_venv/__init__.py"
    )
    assert git_run(clone, "rev-parse", "--abbrev-ref", "HEAD").strip() == "worktree-branch"


def test_resume_commit_idempotency_and_tamper_rejection(tmp_path: Path) -> None:
    origin, clone = _setup_release_repo(tmp_path, initial_version="0.2.0")

    # Install a pre-receive hook on origin that rejects pushes so the first run fails at push
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'transient remote outage' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    res_fail = _run_shipit(clone, "0.4.0")
    assert res_fail.returncode == 1
    assert "origin" in res_fail.stderr

    # Local branch & annotated tag were already cut
    cut_sha = git_run(clone, "rev-parse", "refs/heads/release/agentic-venv-0.4.0").strip()
    assert git_run(clone, "rev-parse", "refs/tags/agentic-venv-0.4.0^{commit}").strip() == cut_sha

    # Remove outage hook and re-run exact same shipit command -> reuses cut_sha cleanly!
    hook.unlink()
    res_resume = _run_shipit(clone, "0.4.0")
    assert res_resume.returncode == 0, res_resume.stderr
    assert (
        git_run(origin, "rev-parse", "refs/heads/release/agentic-venv-0.4.0").strip() == cut_sha
    )
    assert (
        git_run(origin, "rev-parse", "refs/tags/agentic-venv-0.4.0^{commit}").strip() == cut_sha
    )

    # Tamper check: manually create release/agentic-venv-0.5.0 touching README.md -> must fail closed!
    main_sha = git_run(clone, "rev-parse", "main").strip()
    git_run(clone, "checkout", "-b", "release/agentic-venv-0.5.0", main_sha)
    (clone / "README.md").write_text("# sneaky unreviewed edit\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "sneaky edit")
    git_run(clone, "checkout", "main")

    res_tampered = _run_shipit(clone, "0.5.0")
    assert res_tampered.returncode == 1


def test_gh_release_notes_and_nonfatal_fallback(tmp_path: Path) -> None:
    _, clone = _setup_release_repo(tmp_path, initial_version="0.2.0")

    # Initial 0.2.0 release
    assert _run_shipit(clone, "0.2.0").returncode == 0

    # Land two commits on main
    (clone / "README.md").write_text("# v2\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "feat: add zero-trace installer (#21)")
    git_run(clone, "push", "origin", "main")

    # Stub gh binary to capture arguments and notes file content
    gh_bin_dir = tmp_path / "gh_bin"
    gh_bin_dir.mkdir()
    captured_args = tmp_path / "gh_args.txt"
    captured_notes = tmp_path / "gh_notes.md"
    gh_stub = gh_bin_dir / "gh"
    gh_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{captured_args}"\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "--notes-file" ]; then\n'
        f'    cp "$2" "{captured_notes}"\n'
        "  fi\n"
        "  shift\n"
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)

    orig_path = os.environ.get("PATH", "/usr/bin:/bin")
    res_ok = _run_shipit(
        clone,
        "0.2.1",
        extra_env={
            "AGENTIC_VENV_SKIP_GH_RELEASE": "0",
            "PATH": f"{gh_bin_dir}{os.pathsep}{orig_path}",
        },
    )
    assert res_ok.returncode == 0, res_ok.stderr
    args_lines = captured_args.read_text(encoding="utf-8").splitlines()
    assert args_lines[:3] == ["release", "create", "agentic-venv-0.2.1"]
    assert "--title" in args_lines
    assert "agentic-venv 0.2.1" in args_lines
    assert "--verify-tag" in args_lines

    notes_text = captured_notes.read_text(encoding="utf-8")
    assert "## What's changed" in notes_text
    assert "feat: add zero-trace installer (#21)" in notes_text
    assert (
        "**Full changelog**: https://github.com/gonandrap/agentic_venv/compare/"
        "agentic-venv-0.2.0...agentic-venv-0.2.1"
    ) in notes_text

    # Stub gh binary failing (offline / expired token) -> shipit still succeeds (non-fatal)!
    (clone / "README.md").write_text("# v3\n", encoding="utf-8")
    git_run(clone, "add", "README.md")
    git_run(clone, "commit", "-m", "fix: offline resilience (#22)")
    git_run(clone, "push", "origin", "main")

    gh_stub.write_text("#!/bin/sh\necho 'gh: offline' >&2\nexit 1\n", encoding="utf-8")
    gh_stub.chmod(0o755)
    res_offline = _run_shipit(
        clone,
        "0.2.2",
        extra_env={
            "AGENTIC_VENV_SKIP_GH_RELEASE": "0",
            "PATH": f"{gh_bin_dir}{os.pathsep}{orig_path}",
        },
    )
    assert res_offline.returncode == 0, res_offline.stderr


def _parse_skill_frontmatter(path: Path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} must start with YAML frontmatter"
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1, f"{path} missing closing frontmatter delimiter"
    fm_raw = text[4:end_idx]
    assert len(fm_raw) <= 1024, "Frontmatter must be <= 1024 chars"
    fm = yaml.safe_load(fm_raw)
    body = text[end_idx + 5 :]
    assert isinstance(fm, dict)
    return fm, body


def test_shipit_skills_exist_and_follow_discovery_guidelines() -> None:
    assert AGENTS_SKILL.is_file(), ".agents/skills/shipit/SKILL.md must exist"
    assert CLAUDE_SKILL.is_file(), ".claude/skills/shipit/SKILL.md must exist"
    assert AGENTS_SKILL.read_text(encoding="utf-8") == CLAUDE_SKILL.read_text(encoding="utf-8")

    for skill_path in (AGENTS_SKILL, CLAUDE_SKILL):
        fm, body = _parse_skill_frontmatter(skill_path)
        assert fm.get("name") == "shipit"
        desc = fm.get("description", "")
        assert desc.startswith("Use when ")
        assert len(desc) < 500
        # Discovery SDO check: description must NOT leak workflow summary
        for forbidden_workflow_term in ("worktree", "pyproject.toml", "gh run list", "pytest"):
            assert forbidden_workflow_term not in desc.lower()

        # Body checks
        assert "gh run list --workflow ci.yml --branch main --status success --limit 1 --json headSha,url" in body
        assert "pytest" in body
        assert "--dry-run" in body
        assert "--base" in body
        assert "release/agentic-venv-" in body
        assert "scripts/shipit.sh" in body
