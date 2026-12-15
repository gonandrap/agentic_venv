---
name: shipit
description: Use when the user asks to cut a release, ship a new version, tag a release, or publish agentic-venv from main.
---

# shipit — Release `agentic-venv`

## Overview

`shipit` cuts a new `agentic-venv-X.Y.Z` release from already-merged `origin/main` onto a dedicated `release/agentic-venv-X.Y.Z` branch inside a throwaway `git worktree` (`main` is never modified), bumps both `pyproject.toml` and `src/agentic_venv/__init__.py`, pushes the branch and annotated tag to `origin`, and publishes the GitHub Release changelog.

## Pre-Flight Gate: Read CI Status, Never Re-Run Tests

Releases never bypass code review and **never run local test suites** (do not run `pytest`, smoke checks, or ad-hoc verification during a release). Shipping promotes a commit that GitHub Actions already verified on `main`.

1. Ensure your working tree is clean and synced with `origin/main`:
   ```bash
   git status --short
   git fetch origin --tags --prune
   ```
2. If `.github/workflows/ci.yml` is present on `origin/main`, read the latest passing `ci.yml` run on `main`:
   ```bash
   gh run list --workflow ci.yml --branch main --status success --limit 1 --json headSha,url
   ```
3. Compare `headSha` against `git rev-parse origin/main` (when `ci.yml` is enabled):
   - If `.github/workflows/ci.yml` is not present on `origin/main`, ship directly once `HEAD == origin/main` and `git status --short` is clean.
   - If `headSha` equals `origin/main` (and local `HEAD == origin/main` after `git pull --ff-only`), ship directly.
   - If `origin/main` has newer commits not yet covered by a green run, either ship `headSha` explicitly via `--base <40-char-sha>` (after confirming `git merge-base --is-ancestor <fix-sha> <headSha>`) or wait/trigger CI (`gh workflow run ci.yml --ref main`) and stop.
   - If `ci.yml` on `main` is configured and red, **stop and report to the user** — never substitute a local `pytest` run for CI.

## Running the Release

If the version bump is ambiguous or the user wants to inspect the changelog first, run `--dry-run` (mutates nothing) and confirm the plan:

```bash
bash scripts/shipit.sh --dry-run
bash scripts/shipit.sh --dry-run minor
bash scripts/shipit.sh --dry-run 0.3.0
```

Then cut and publish the release:

```bash
bash scripts/shipit.sh                        # patch bump from latest agentic-venv-* tag (or initial pyproject version)
bash scripts/shipit.sh patch|minor|major      # semver bump from latest agentic-venv-* tag on origin
bash scripts/shipit.sh 0.3.0                  # explicit X.Y.Z version (never prefix with 'v')
bash scripts/shipit.sh 0.3.0 --base <40-sha>  # cut from a specific green 40-char commit SHA on origin/main
```

If `origin` transiently rejects a push, re-run the exact same `scripts/shipit.sh` command — `resume_commit` verifies and reuses the already-cut release commit idempotently.

## Required Release Report

After `scripts/shipit.sh` finishes, report:
- **Tag:** `agentic-venv-X.Y.Z`
- **Release branch:** `release/agentic-venv-X.Y.Z`
- **Shipped commit:** `<sha>` (with the green `ci.yml` run URL)
- **GitHub Release URL:** `https://github.com/gonandrap/agentic_venv/releases/tag/agentic-venv-X.Y.Z`

## Common Mistakes

| Mistake | Fix |
|---|---|
| Running `pytest` locally before shipping | Stop. Read `gh run list --workflow ci.yml --branch main --status success --limit 1 --json headSha,url` instead. |
| Passing a leading `v` (`v0.3.0`) | Drop the `v`: pass `0.3.0` (tags are `agentic-venv-0.3.0`). |
| Bumping `pyproject.toml` or `__init__.py` on `main` | Never commit version bumps to `main`; `scripts/shipit.sh` bumps both files exclusively on `release/agentic-venv-X.Y.Z`. |
| Passing a short SHA to `--base` | Always pass the full 40-character lowercase hex SHA from `origin/main`. |
