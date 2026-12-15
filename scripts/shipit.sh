#!/usr/bin/env bash
# shipit.sh — cut an agentic-venv release from already-merged origin/main.
#
# Usage:
#   scripts/shipit.sh [--dry-run] [X.Y.Z|major|minor|patch] [--base <40-char-sha>] [-h|--help]
#
# Cuts branch release/agentic-venv-X.Y.Z from origin/main (or --base) inside a
# throwaway git worktree (main is never modified), bumps both pyproject.toml and
# src/agentic_venv/__init__.py, creates annotated tag agentic-venv-X.Y.Z, pushes
# branch + tag to origin, and publishes a GitHub release (best-effort).
set -euo pipefail

DRY_RUN=0
BASE_SHA=""
BUMP_OR_VERSION=""

usage() {
  cat <<'USAGE'
usage: scripts/shipit.sh [--dry-run] [X.Y.Z|major|minor|patch] [--base <40-char-sha>] [-h|--help]

  Cut an agentic-venv release from already-merged origin/main onto
  release/agentic-venv-X.Y.Z (main is never modified), bump pyproject.toml
  and src/agentic_venv/__init__.py in a throwaway worktree, create annotated
  tag agentic-venv-X.Y.Z, push branch + tag to origin, and publish a GitHub
  release changelog.

  Options:
    --dry-run            Preview version, branch, tag, and release notes; mutate nothing
    --base <40-char-sha> Cut release from a specific full 40-char commit SHA on origin/main
    -h, --help           Show this help message and exit
USAGE
}

say() { printf '\033[1;36m▶ %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
usage_die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; usage >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      ;;
    --base)
      shift
      [ $# -gt 0 ] && [ -n "${1:-}" ] || usage_die "--base requires a 40-character lowercase hex sha"
      BASE_SHA="$1"
      ;;
    --base=*)
      BASE_SHA="${1#--base=}"
      [ -n "$BASE_SHA" ] || usage_die "--base requires a 40-character lowercase hex sha"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      usage_die "unknown option: $1"
      ;;
    *)
      [ -z "$BUMP_OR_VERSION" ] || usage_die "one version only, got '$BUMP_OR_VERSION' and '$1'"
      BUMP_OR_VERSION="$1"
      ;;
  esac
  shift
done

case "$BUMP_OR_VERSION" in
  v[0-9]*)
    die "version '$BUMP_OR_VERSION': drop the v — did you mean ${BUMP_OR_VERSION#v}?"
    ;;
  ""|major|minor|patch)
    ;;
  *)
    printf '%s\n' "$BUMP_OR_VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' \
      || die "invalid version/bump: '$BUMP_OR_VERSION' (want X.Y.Z or major|minor|patch)"
    ;;
esac

if [ -n "$BASE_SHA" ]; then
  printf '%s\n' "$BASE_SHA" | grep -Eq '^[0-9a-f]{40}$' \
    || die "--base takes a full 40-character lowercase hex sha, not '$BASE_SHA'"
fi

if REPO="$(git rev-parse --show-toplevel 2>/dev/null)"; then
  :
else
  REPO="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"
fi
cd "$REPO"

TMP_BASE="${TMPDIR:-/tmp}"
TMP_BASE="${TMP_BASE%/}"
[ -n "$TMP_BASE" ] || TMP_BASE="/tmp"

WT=""
NOTES_FILE=""
cleanup() {
  if [ "$DRY_RUN" != 1 ] && [ -n "${WT:-}" ] && [ -d "$WT" ]; then
    git worktree remove --force "$WT" >/dev/null 2>&1 || rm -rf "$WT" 2>/dev/null || true
  fi
  if [ -n "${NOTES_FILE:-}" ] && [ -f "$NOTES_FILE" ]; then
    rm -f "$NOTES_FILE" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

# --- 1. Preconditions -----------------------------------------------------------
BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo HEAD)"
if [ -z "$BASE_SHA" ] && [ "$BRANCH" != "main" ]; then
  say "warning: shipping from '$BRANCH', not 'main' (releases cut from merged main)"
fi

DIRTY="$({ git -c core.quotePath=false diff --name-only
           git -c core.quotePath=false diff --cached --name-only; } | LC_ALL=C sort -u)"
if [ -n "$DIRTY" ]; then
  die "tracked changes present — releases are cut from a clean, already-merged main:
$(printf '%s\n' "$DIRTY" | sed 's/^/     /')"
fi

ORIGIN_URL="$(git remote get-url origin 2>/dev/null)" \
  || die "no 'origin' remote — git is the source of truth for releases"
say "syncing with origin ($ORIGIN_URL)"
if [ "$DRY_RUN" = 1 ]; then
  ORIGIN_MAIN_LINE="$(git ls-remote origin refs/heads/main)" \
    || die "cannot fetch origin — releases require the remote"
  ORIGIN_MAIN_SHA="$(printf '%s\n' "$ORIGIN_MAIN_LINE" | awk '{ print $1; exit }')"
  [ -n "$ORIGIN_MAIN_SHA" ] || die "origin/main not found on $ORIGIN_URL"
else
  git fetch origin --tags --prune --quiet \
    || die "cannot fetch origin — releases require the remote"
  ORIGIN_MAIN_SHA="$(git rev-parse -q --verify refs/remotes/origin/main 2>/dev/null)" \
    || die "origin/main not found on $ORIGIN_URL"
fi

if [ -n "$BASE_SHA" ]; then
  git cat-file -e "$BASE_SHA^{commit}" 2>/dev/null \
    || die "--base $BASE_SHA is not a commit in this checkout — fetch origin and pass a sha from origin/main"
  ANCESTOR_REF="$ORIGIN_MAIN_SHA"
  git cat-file -e "$ANCESTOR_REF^{commit}" 2>/dev/null || ANCESTOR_REF="refs/remotes/origin/main"
  git merge-base --is-ancestor "$BASE_SHA" "$ANCESTOR_REF" \
    || die "--base $BASE_SHA is not an ancestor of origin/main (origin/main is at ${ORIGIN_MAIN_SHA:0:7})"
else
  HEAD_SHA="$(git rev-parse HEAD)"
  if [ "$HEAD_SHA" != "$ORIGIN_MAIN_SHA" ]; then
    LOCAL_SHORT="$(git rev-parse --short HEAD)"
    ORIGIN_SHORT="$(git rev-parse --short "$ORIGIN_MAIN_SHA" 2>/dev/null || printf '%s' "${ORIGIN_MAIN_SHA:0:7}")"
    die "HEAD is not origin/main — land the code on main via a merged PR and pull first (local $LOCAL_SHORT vs origin/main $ORIGIN_SHORT)"
  fi
fi

SHIP_SHA="$(git rev-parse "${BASE_SHA:-HEAD}")"

# --- 2. Version & tag resolution (portable numeric semver) ----------------------
semver_sort() {
  awk -F. '/^[0-9]+\.[0-9]+\.[0-9]+$/ { printf "%010d.%010d.%010d %s\n", $1, $2, $3, $0 }' \
    | LC_ALL=C sort -u \
    | awk '{ print $2 }'
}

prev_version_below() {
  awk -F. -v target="$1" '
    BEGIN {
      split(target, t, ".")
      tkey = sprintf("%010d.%010d.%010d", t[1], t[2], t[3])
    }
    /^[0-9]+\.[0-9]+\.[0-9]+$/ {
      key = sprintf("%010d.%010d.%010d", $1, $2, $3)
      if (key < tkey) {
        printf "%s %s\n", key, $0
      }
    }
  ' | LC_ALL=C sort -u | tail -n 1 | awk '{ print $2 }'
}

bump_semver() {
  local IFS=. ma mi pa
  read -r ma mi pa <<<"$1"
  case "$2" in
    major) printf '%s.0.0\n' "$((10#$ma + 1))" ;;
    minor) printf '%s.%s.0\n' "$((10#$ma))" "$((10#$mi + 1))" ;;
    patch) printf '%s.%s.%s\n' "$((10#$ma))" "$((10#$mi))" "$((10#$pa + 1))" ;;
  esac
}

ORIGIN_TAGS="$(git ls-remote --tags --refs origin 'refs/tags/agentic-venv-*')" \
  || die "cannot list origin's release tags"

ORIGIN_VERSIONS="$(printf '%s\n' "$ORIGIN_TAGS" \
  | awk '{ sub(/^.*refs\/tags\/agentic-venv-/, ""); print }' \
  | semver_sort)"

LATEST_ORIGIN="$(printf '%s\n' "$ORIGIN_VERSIONS" | tail -n 1)"

CUR_PYPROJECT="$(git show "$SHIP_SHA:pyproject.toml" 2>/dev/null \
  | awk -F'"' '/^version *= *"[^"]+"/ { print $2; exit }')"
[ -n "$CUR_PYPROJECT" ] || die "cannot read version from pyproject.toml at ${SHIP_SHA:0:9}"

if printf '%s\n' "$BUMP_OR_VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  VERSION="$BUMP_OR_VERSION"
elif [ -z "$LATEST_ORIGIN" ] && [ -z "$BUMP_OR_VERSION" ]; then
  VERSION="$CUR_PYPROJECT"
else
  VERSION="$(bump_semver "${LATEST_ORIGIN:-$CUR_PYPROJECT}" "${BUMP_OR_VERSION:-patch}")"
fi

TAG="agentic-venv-$VERSION"
REL_BRANCH="release/agentic-venv-$VERSION"
PREV="$(printf '%s\n' "$ORIGIN_VERSIONS" | prev_version_below "$VERSION")"
PREV_TAG="${PREV:+agentic-venv-$PREV}"

bump_pyproject_stream() {
  awk -v v="$1" '!done && /^version *= *"[^"]+"/ { sub(/"[^"]+"/, "\"" v "\""); done = 1 } { print }'
}

bump_init_stream() {
  awk -v v="$1" '!done && /^__version__ *= *"[^"]+"/ { sub(/"[^"]+"/, "\"" v "\""); done = 1 } { print }'
}

# --- 3. Idempotent resume check or throwaway worktree bump ----------------------
resume_commit() {
  local tag="$1" branch="$2" base="$3" version="$4"
  local ref c found="" exp_py exp_init act_py act_init py_ver init_ver
  local not_bump="$tag / $branch already exist, which is not a clean release bump from ${base:0:9} to $version — release a new version"

  for ref in "refs/tags/$tag" "refs/heads/$branch" "refs/remotes/origin/$branch"; do
    c="$(git rev-parse -q --verify "$ref^{commit}" 2>/dev/null)" || continue
    if [ -n "$found" ] && [ "$c" != "$found" ]; then
      die "$ref is at ${c:0:9} but another ref of $tag is at ${found:0:9} — remove stale refs by hand"
    fi
    found="$c"
  done
  [ -n "$found" ] || return 0

  [ "$(git rev-list --parents -n 1 "$found" | wc -w | tr -d ' ')" = "2" ] || die "$not_bump"
  [ "$(git rev-parse -q --verify "$found^" 2>/dev/null)" = "$base" ] || die "$not_bump"

  if git diff --name-only "$base" "$found" | grep -qvxE 'pyproject\.toml|src/agentic_venv/__init__\.py'; then
    die "$not_bump"
  fi

  exp_py="$(git show "$base:pyproject.toml" 2>/dev/null | bump_pyproject_stream "$version")" || die "$not_bump"
  act_py="$(git show "$found:pyproject.toml" 2>/dev/null)" || die "$not_bump"
  [ "$exp_py" = "$act_py" ] || die "$not_bump"
  py_ver="$(printf '%s\n' "$act_py" | awk -F'"' '/^version *= *"[^"]+"/ { print $2; exit }')"
  [ "$py_ver" = "$version" ] || die "$not_bump"

  exp_init="$(git show "$base:src/agentic_venv/__init__.py" 2>/dev/null | bump_init_stream "$version")" || die "$not_bump"
  act_init="$(git show "$found:src/agentic_venv/__init__.py" 2>/dev/null)" || die "$not_bump"
  [ "$exp_init" = "$act_init" ] || die "$not_bump"
  init_ver="$(printf '%s\n' "$act_init" | awk -F'"' '/^__version__ *= *"[^"]+"/ { print $2; exit }')"
  [ "$init_ver" = "$version" ] || die "$not_bump"

  printf '%s\n' "$found"
}

RESUME_SHA="$(resume_commit "$TAG" "$REL_BRANCH" "$SHIP_SHA" "$VERSION")" || exit 1

say "Releasing agentic-venv $VERSION (prev tag: ${PREV_TAG:-none}, base: ${SHIP_SHA:0:9})"
say "  branch: $REL_BRANCH   tag: $TAG"

if [ -n "$RESUME_SHA" ]; then
  say "resuming $TAG: reusing bump commit ${RESUME_SHA:0:9} cut from ${SHIP_SHA:0:9}"
  if ! git rev-parse -q --verify "refs/heads/$REL_BRANCH" >/dev/null; then
    if [ "$DRY_RUN" = 1 ]; then
      printf "  [dry-run] git branch '%s' '%s'\n" "$REL_BRANCH" "$RESUME_SHA"
    else
      git branch "$REL_BRANCH" "$RESUME_SHA"
    fi
  fi
  if ! git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
    if [ "$DRY_RUN" = 1 ]; then
      printf "  [dry-run] git tag -a '%s' -m 'agentic-venv %s' '%s'\n" "$TAG" "$VERSION" "$RESUME_SHA"
    else
      git tag -a "$TAG" -m "agentic-venv $VERSION" "$RESUME_SHA"
    fi
  fi
else
  say "cutting release branch $REL_BRANCH from ${SHIP_SHA:0:9} (main untouched)"
  if [ "$DRY_RUN" = 1 ]; then
    printf "  [dry-run] git branch '%s' '%s'\n" "$REL_BRANCH" "$SHIP_SHA"
    printf "  [dry-run] git worktree add --quiet '<tmp-worktree>' '%s'\n" "$REL_BRANCH"
    printf "  [dry-run] bump pyproject.toml and src/agentic_venv/__init__.py -> %s\n" "$VERSION"
    printf "  [dry-run] git commit -m 'Release agentic-venv-%s'\n" "$VERSION"
    printf "  [dry-run] git tag -a '%s' -m 'agentic-venv %s'\n" "$TAG" "$VERSION"
    printf "  [dry-run] git worktree remove --force '<tmp-worktree>'\n"
  else
    git branch "$REL_BRANCH" "$SHIP_SHA"
    WT="$(mktemp -d "$TMP_BASE/agentic-venv-shipit.XXXXXX")"
    git worktree add --quiet "$WT" "$REL_BRANCH"

    [ -f "$WT/pyproject.toml" ] || die "missing pyproject.toml in $WT"
    [ -f "$WT/src/agentic_venv/__init__.py" ] || die "missing src/agentic_venv/__init__.py in $WT"

    bump_pyproject_stream "$VERSION" < "$WT/pyproject.toml" > "$WT/pyproject.toml.bumped"
    mv "$WT/pyproject.toml.bumped" "$WT/pyproject.toml"

    bump_init_stream "$VERSION" < "$WT/src/agentic_venv/__init__.py" > "$WT/src/agentic_venv/__init__.py.bumped"
    mv "$WT/src/agentic_venv/__init__.py.bumped" "$WT/src/agentic_venv/__init__.py"

    WT_PY_VER="$(awk -F'"' '/^version *= *"[^"]+"/ { print $2; exit }' "$WT/pyproject.toml")"
    [ "$WT_PY_VER" = "$VERSION" ] \
      || die "failed to bump version in pyproject.toml (got '$WT_PY_VER', expected '$VERSION')"

    WT_INIT_VER="$(awk -F'"' '/^__version__ *= *"[^"]+"/ { print $2; exit }' "$WT/src/agentic_venv/__init__.py")"
    [ "$WT_INIT_VER" = "$VERSION" ] \
      || die "failed to bump __version__ in src/agentic_venv/__init__.py (got '$WT_INIT_VER', expected '$VERSION')"

    if git -C "$WT" diff --name-only | grep -qvxE 'pyproject\.toml|src/agentic_venv/__init__\.py'; then
      die "unexpected modified files in release worktree: $(git -C "$WT" diff --name-only | tr '\n' ' ')"
    fi

    if [ -z "$(git -C "$WT" status --porcelain)" ]; then
      [ "$VERSION" = "$CUR_PYPROJECT" ] \
        || die "release worktree is clean despite target version $VERSION != base version $CUR_PYPROJECT"
      git -C "$WT" commit --allow-empty --quiet -m "Release agentic-venv-$VERSION"
    else
      git -C "$WT" add pyproject.toml src/agentic_venv/__init__.py
      git -C "$WT" commit --quiet -m "Release agentic-venv-$VERSION"
    fi

    say "tagging $TAG on $REL_BRANCH"
    git -C "$WT" tag -a "$TAG" -m "agentic-venv $VERSION"
    git worktree remove --force "$WT"
    WT=""
  fi
fi

# --- 4. Push branch + tag to origin (3-attempt retry) ---------------------------
RETRY_DELAY="${AGENTIC_VENV_SHIPIT_RETRY_DELAY:-5}"
push_ref() {
  local refspec="$1" attempt=1
  if [ "$DRY_RUN" = 1 ]; then
    printf "  [dry-run] git push origin '%s'\n" "$refspec"
    return 0
  fi
  until git push --quiet origin "$refspec"; do
    if [ "$attempt" -ge 3 ]; then
      die "origin refused $refspec $attempt times — re-run the same shipit command to resume from the refs already cut"
    fi
    say "origin refused $refspec (attempt $attempt/3) — retrying in $((attempt * RETRY_DELAY))s"
    sleep "$((attempt * RETRY_DELAY))"
    attempt=$((attempt + 1))
  done
}

say "pushing $REL_BRANCH and $TAG to origin"
push_ref "refs/heads/$REL_BRANCH:refs/heads/$REL_BRANCH"
push_ref "refs/tags/$TAG"

# --- 5. Publish GitHub Release (best-effort, non-fatal) -------------------------
github_repo_base_url() {
  local url
  url="$(printf '%s\n' "$ORIGIN_URL" \
    | sed -E 's#^ssh://git@github\.com/#https://github.com/#; s#^git@github\.com:#https://github.com/#; s#\.git$##')"
  case "$url" in
    https://github.com/*)
      printf '%s\n' "$url"
      return 0
      ;;
  esac
  url="$(git show "$SHIP_SHA:pyproject.toml" 2>/dev/null \
    | awk -F'"' '/^Repository *= *"https:\/\/github\.com\/[^"]+"/ { print $2; exit }' \
    | sed -E 's#\.git$##')"
  if [ -n "$url" ]; then
    printf '%s\n' "$url"
  fi
}

release_notes() {
  local range="$SHIP_SHA" have_prev=0 base_url
  if [ -n "$PREV_TAG" ] && git rev-parse -q --verify "refs/tags/$PREV_TAG" >/dev/null 2>&1; then
    have_prev=1
    range="$PREV_TAG..$SHIP_SHA"
  fi
  printf "## What's changed\n\n"
  git log --first-parent --format='- %s (%h)' "$range" \
    || printf -- '- (could not read git log for %s)\n' "$range"
  if [ "$have_prev" = 1 ]; then
    base_url="$(github_repo_base_url)"
    if [ -n "$base_url" ]; then
      printf '\n**Full changelog**: %s/compare/%s...%s\n' "$base_url" "$PREV_TAG" "$TAG"
    fi
  fi
}

GH_TITLE="agentic-venv $VERSION"
NOTES_FILE="$(mktemp "$TMP_BASE/agentic-venv-notes.XXXXXX")"
release_notes > "$NOTES_FILE"
say "release notes:"
sed 's/^/    /' "$NOTES_FILE"

if [ "$DRY_RUN" = 1 ]; then
  printf "  [dry-run] gh release create '%s' --title '%s' --notes-file '%s' --verify-tag\n" \
    "$TAG" "$GH_TITLE" "$NOTES_FILE"
elif [ "${AGENTIC_VENV_SKIP_GH_RELEASE:-0}" = "1" ]; then
  say "skipping GitHub release creation (AGENTIC_VENV_SKIP_GH_RELEASE=1)"
elif ! command -v gh >/dev/null 2>&1; then
  say "gh not found on PATH (non-fatal) — $TAG is on origin; publish later with:"
  say "  gh release create '$TAG' --title '$GH_TITLE' --generate-notes --verify-tag"
else
  say "publishing GitHub release $TAG"
  GH_CMD=(gh release create "$TAG" --title "$GH_TITLE" --notes-file "$NOTES_FILE" --verify-tag)
  if command -v timeout >/dev/null 2>&1; then
    GH_CMD=(timeout 60 "${GH_CMD[@]}")
  fi
  if "${GH_CMD[@]}"; then
    say "release published for $TAG"
  else
    say "gh release create failed (non-fatal) — $TAG is on origin; publish later with:"
    say "  gh release create '$TAG' --title '$GH_TITLE' --generate-notes --verify-tag"
  fi
fi

rm -f "$NOTES_FILE"
NOTES_FILE=""
say "shipped $TAG ($REL_BRANCH)"
