#!/usr/bin/env bash
# install.sh — zero-trace one-command installer for agentic-venv
# (https://github.com/gonandrap/agentic_venv).
#
#   curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash
#
# When piped through bash, pass flags after `-s --`:
#   curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash -s -- --tag agentic-venv-0.2.0
#
# What it does:
#   1. Checks prerequisites (git plus uv, pipx, or Python >= 3.12).
#   2. Resolves the newest `agentic-venv-X.Y.Z` release tag numerically (0.2.10 > 0.2.9).
#   3. Shallow-clones that tag into a mode-0700 temp dir removed unconditionally on exit.
#   4. Installs a non-editable wheel into an isolated tool environment and puts
#      `agentic-venv` in `$BIN_DIR` (default `~/.local/bin`).
#   5. Verifies `AGENTIC_VENV_NO_UPDATE_CHECK=1 "$BIN_DIR/agentic-venv" --version`.
#
# Re-running upgrades `agentic-venv` cleanly without touching `$HOME/.agentic-venv` or
# any vendor host configs (`~/.claude`, `~/.codex`, `~/.gemini`).
set -euo pipefail

SRC=""
cleanup() {
  if [ -n "${SRC:-}" ] && [ -d "$SRC" ]; then
    rm -rf "$SRC"
  fi
  return 0
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

usage() {
  cat <<'USAGE'
install.sh — zero-trace one-command installer for agentic-venv.

  curl -fsSL https://raw.githubusercontent.com/gonandrap/agentic_venv/main/install.sh | bash

Installs the newest release tag (agentic-venv-X.Y.Z) into an isolated tool environment
and places `agentic-venv` in ~/.local/bin. Downloaded source files are removed before exit,
and ~/.agentic-venv is never created or modified during installation.

When piped through bash, pass flags after `-s --`:
  curl -fsSL <url> | bash -s -- --tag agentic-venv-0.2.0

Options:
  --tag <agentic-venv-X.Y.Z|X.Y.Z>  Install this exact release tag instead of newest
  --repo <url>                      Git repository URL (default: https://github.com/gonandrap/agentic_venv.git)
  --bin-dir <dir>                   Target executable directory (default: ~/.local/bin)
  --prefix <dir>                    Isolated venv prefix for venv method (default: ~/.local/share/agentic-venv)
  --method <auto|uv|pipx|venv>      Installer backend (default: auto)
  --dry-run                         Print planned steps without modifying disk
  -h, --help                        Show this help message and exit

Environment variable equivalents:
  AGENTIC_VENV_TAG, AGENTIC_VENV_REPO, AGENTIC_VENV_BIN_DIR,
  AGENTIC_VENV_PREFIX, AGENTIC_VENV_INSTALL_METHOD.
USAGE
}

if [ -t 1 ]; then
  C_HL=$'\033[1;36m'
  C_OK=$'\033[1;32m'
  C_WARN=$'\033[1;33m'
  C_ERR=$'\033[1;31m'
  C_DIM=$'\033[2m'
  C_OFF=$'\033[0m'
else
  C_HL=""
  C_OK=""
  C_WARN=""
  C_ERR=""
  C_DIM=""
  C_OFF=""
fi

say()     { printf '%s▶ %s%s\n' "$C_HL" "$*" "$C_OFF"; }
ok()      { printf '%s✓ %s%s\n' "$C_OK" "$*" "$C_OFF"; }
warn()    { printf '%s⚠ %s%s\n' "$C_WARN" "$*" "$C_OFF" >&2; }
die()     { printf '%s✗ %s%s\n' "$C_ERR" "$*" "$C_OFF" >&2; exit 1; }
arg_die() { printf '%s✗ %s%s\n' "$C_ERR" "$*" "$C_OFF" >&2; exit 2; }
have()    { command -v "$1" >/dev/null 2>&1; }

abs_path_lex() {
  local p="${1%/}"
  case "$p" in
    "")   printf '/' ;;
    .)    printf '%s' "$PWD" ;;
    \~)   printf '%s' "$HOME" ;;
    \~/*) printf '%s/%s' "${HOME%/}" "${p#\~/}" ;;
    /*)   printf '%s' "$p" ;;
    *)    printf '%s/%s' "${PWD%/}" "${p#./}" ;;
  esac
}

python_ge_312() {
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' </dev/null >/dev/null 2>&1
}

resolve_python() {
  local override="${1:-}" cand
  if [ -n "$override" ]; then
    if ( [ -x "$override" ] || have "$override" ) && python_ge_312 "$override"; then
      if [ -x "$override" ]; then
        printf '%s' "$override"
      else
        command -v "$override"
      fi
      return 0
    fi
    return 1
  fi
  for cand in python3.14 python3.13 python3.12 python3 python; do
    if have "$cand" && python_ge_312 "$cand"; then
      command -v "$cand"
      return 0
    fi
  done
  return 1
}

version_gt() {
  local IFS=. a b i av bv
  read -r -a a <<<"$1"
  read -r -a b <<<"$2"
  for i in 0 1 2; do
    av=$((10#${a[$i]:-0}))
    bv=$((10#${b[$i]:-0}))
    if [ "$av" -gt "$bv" ]; then return 0; fi
    if [ "$av" -lt "$bv" ]; then return 1; fi
  done
  return 1
}

latest_tag() {
  local repo="$1" out _sha ref v best="" bestv=""
  if ! out="$(git ls-remote --tags --refs "$repo" 'refs/tags/agentic-venv-*' </dev/null 2>/dev/null)"; then
    return 1
  fi
  if [ -n "$out" ]; then
    while read -r _sha ref; do
      [ -n "${ref:-}" ] || continue
      v="${ref#refs/tags/agentic-venv-}"
      [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
      if [ -z "$bestv" ] || version_gt "$v" "$bestv"; then
        bestv="$v"
        best="agentic-venv-$v"
      fi
    done <<<"$out"
  fi
  printf '%s' "$best"
}

main() {
  local repo="${AGENTIC_VENV_REPO:-https://github.com/gonandrap/agentic_venv.git}"
  local tag="${AGENTIC_VENV_TAG:-}"
  local bin_dir="${AGENTIC_VENV_BIN_DIR:-$HOME/.local/bin}"
  local prefix="${AGENTIC_VENV_PREFIX:-$HOME/.local/share/agentic-venv}"
  local method="${AGENTIC_VENV_INSTALL_METHOD:-auto}"
  local python_override="${AGENTIC_VENV_PYTHON:-}"
  local pip_args_raw="${AGENTIC_VENV_PIP_ARGS:-}"
  local dry_run=0
  local version=""
  local python_bin=""
  local selected_method=""
  local uninstall_hint=""
  local tmp_base=""
  local reported=""

  while [ $# -gt 0 ]; do
    case "$1" in
      --tag)
        [ $# -ge 2 ] && [ -n "${2:-}" ] || arg_die "--tag requires a value"
        tag="$2"
        shift 2
        ;;
      --tag=*)
        tag="${1#--tag=}"
        [ -n "$tag" ] || arg_die "--tag requires a value"
        shift
        ;;
      --repo)
        [ $# -ge 2 ] && [ -n "${2:-}" ] || arg_die "--repo requires a value"
        repo="$2"
        shift 2
        ;;
      --repo=*)
        repo="${1#--repo=}"
        [ -n "$repo" ] || arg_die "--repo requires a value"
        shift
        ;;
      --bin-dir)
        [ $# -ge 2 ] && [ -n "${2:-}" ] || arg_die "--bin-dir requires a value"
        bin_dir="$2"
        shift 2
        ;;
      --bin-dir=*)
        bin_dir="${1#--bin-dir=}"
        [ -n "$bin_dir" ] || arg_die "--bin-dir requires a value"
        shift
        ;;
      --prefix)
        [ $# -ge 2 ] && [ -n "${2:-}" ] || arg_die "--prefix requires a value"
        prefix="$2"
        shift 2
        ;;
      --prefix=*)
        prefix="${1#--prefix=}"
        [ -n "$prefix" ] || arg_die "--prefix requires a value"
        shift
        ;;
      --method)
        [ $# -ge 2 ] && [ -n "${2:-}" ] || arg_die "--method requires a value"
        method="$2"
        shift 2
        ;;
      --method=*)
        method="${1#--method=}"
        [ -n "$method" ] || arg_die "--method requires a value"
        shift
        ;;
      --dry-run)
        dry_run=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        arg_die "unknown option: $1 (try --help)"
        ;;
    esac
  done

  case "$method" in
    auto|uv|pipx|venv) ;;
    *) arg_die "invalid --method '$method' (expected auto, uv, pipx, or venv)" ;;
  esac

  bin_dir="$(abs_path_lex "$bin_dir")"
  prefix="$(abs_path_lex "$prefix")"

  if [ -n "$tag" ]; then
    case "$tag" in
      v*)
        arg_die "invalid --tag '$tag': drop leading 'v' (use '${tag#v}' or 'agentic-venv-${tag#v}')"
        ;;
      agentic-venv-v*)
        arg_die "invalid --tag '$tag': drop leading 'v' (use 'agentic-venv-${tag#agentic-venv-v}')"
        ;;
      agentic-venv-*)
        version="${tag#agentic-venv-}"
        [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
          || arg_die "invalid --tag '$tag': expected semver agentic-venv-X.Y.Z or X.Y.Z"
        ;;
      *)
        [[ "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
          || arg_die "invalid --tag '$tag': expected semver agentic-venv-X.Y.Z or X.Y.Z"
        version="$tag"
        tag="agentic-venv-$tag"
        ;;
    esac
  fi

  # --- 1. Prerequisites & backend selection ------------------------------------
  say "checking prerequisites"
  have git || die "git is required to install agentic-venv — install git and re-run"
  ok "git $(git --version </dev/null 2>/dev/null | awk '{print $3}')"

  case "$method" in
    uv)
      have uv || die "--method uv requested, but 'uv' is not on PATH"
      selected_method="uv"
      ok "uv $(uv --version </dev/null 2>/dev/null | awk '{print $2}')"
      ;;
    pipx)
      have pipx || die "--method pipx requested, but 'pipx' is not on PATH"
      selected_method="pipx"
      ok "pipx ($(command -v pipx))"
      ;;
    venv)
      python_bin="$(resolve_python "$python_override")" \
        || die "--method venv requires Python 3.12+ (not found${python_override:+ at $python_override})"
      selected_method="venv"
      ok "python $("$python_bin" -c 'import platform; print(platform.python_version())' </dev/null) ($python_bin)"
      ;;
    auto)
      if have uv; then
        selected_method="uv"
        ok "uv $(uv --version </dev/null 2>/dev/null | awk '{print $2}')"
      elif have pipx; then
        selected_method="pipx"
        ok "pipx ($(command -v pipx))"
      elif python_bin="$(resolve_python "$python_override")"; then
        selected_method="venv"
        ok "python $("$python_bin" -c 'import platform; print(platform.python_version())' </dev/null) ($python_bin)"
      else
        die "need uv, pipx, or Python 3.12+ to install agentic-venv"
      fi
      ;;
  esac

  # --- 2. Resolve release tag --------------------------------------------------
  if [ -n "$tag" ]; then
    say "installing pinned release $tag"
  else
    say "resolving newest release on $repo"
    tag="$(latest_tag "$repo")" || die "could not query release tags from $repo"
    [ -n "$tag" ] || die "no agentic-venv-X.Y.Z release tags found on $repo (pass --tag <agentic-venv-X.Y.Z> or --repo <url>)"
    version="${tag#agentic-venv-}"
    ok "newest release: $tag"
  fi

  tmp_base="${TMPDIR:-/tmp}"
  tmp_base="${tmp_base%/}"
  [ -n "$tmp_base" ] || tmp_base="/tmp"

  # --- 3. Dry-run preview (zero disk writes) -----------------------------------
  if [ "$dry_run" = 1 ]; then
    say "planned installation (dry-run)"
    printf '  %s[dry-run] mktemp -d %s/agentic-venv-src.XXXXXX%s\n' "$C_DIM" "$tmp_base" "$C_OFF"
    printf '  %s[dry-run] git -c advice.detachedHead=false clone --quiet --depth 1 --branch %s %s <tmp-clone>/agentic_venv%s\n' \
      "$C_DIM" "$tag" "$repo" "$C_OFF"
    printf '  %s[dry-run] mkdir -p %s%s\n' "$C_DIM" "$bin_dir" "$C_OFF"
    case "$selected_method" in
      uv)
        printf "  %s[dry-run] UV_TOOL_BIN_DIR=%s uv tool install --force --python '>=3.12' <tmp-clone>/agentic_venv%s\n" \
          "$C_DIM" "$bin_dir" "$C_OFF"
        ;;
      pipx)
        printf '  %s[dry-run] PIPX_BIN_DIR=%s pipx install --force <tmp-clone>/agentic_venv%s\n' \
          "$C_DIM" "$bin_dir" "$C_OFF"
        ;;
      venv)
        printf '  %s[dry-run] %s -m venv %s/venv%s\n' "$C_DIM" "$python_bin" "$prefix" "$C_OFF"
        printf '  %s[dry-run] %s/venv/bin/python -m pip install --quiet --upgrade <tmp-clone>/agentic_venv%s\n' \
          "$C_DIM" "$prefix" "$C_OFF"
        [ "$bin_dir" = "$prefix/venv/bin" ] \
          || printf '  %s[dry-run] ln -sf %s/venv/bin/agentic-venv %s/agentic-venv%s\n' \
            "$C_DIM" "$prefix" "$bin_dir" "$C_OFF"
        ;;
    esac
    printf '  %s[dry-run] AGENTIC_VENV_NO_UPDATE_CHECK=1 %s/agentic-venv --version%s\n' "$C_DIM" "$bin_dir" "$C_OFF"
    say "(dry-run: nothing was changed on disk)"
    return 0
  fi

  # --- 4. Ephemeral shallow clone ----------------------------------------------
  SRC="$(umask 077; mktemp -d "$tmp_base/agentic-venv-src.XXXXXX")"
  say "downloading $tag"
  git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$tag" "$repo" "$SRC/agentic_venv" </dev/null \
    || die "could not clone $tag from $repo"

  # --- 5. Non-editable isolated install ----------------------------------------
  mkdir -p "$bin_dir"
  bin_dir="$(cd "$bin_dir" && pwd)"
  case "$selected_method" in
    uv)
      uninstall_hint="uv tool uninstall agentic-venv"
      say "installing with uv into an isolated environment"
      UV_TOOL_BIN_DIR="$bin_dir" uv tool install --force --python '>=3.12' "$SRC/agentic_venv" </dev/null \
        || die "uv could not install $tag"
      ;;
    pipx)
      uninstall_hint="pipx uninstall agentic-venv"
      say "installing with pipx into an isolated environment"
      PIPX_BIN_DIR="$bin_dir" pipx install --force "$SRC/agentic_venv" </dev/null \
        || die "pipx could not install $tag"
      ;;
    venv)
      mkdir -p "$prefix"
      prefix="$(cd "$prefix" && pwd)"
      uninstall_hint="rm -rf '$prefix' '$bin_dir/agentic-venv'"
      say "installing into isolated venv at $prefix/venv"
      if ! python_ge_312 "$prefix/venv/bin/python" \
        || ! "$prefix/venv/bin/python" -m pip --version </dev/null >/dev/null 2>&1; then
        "$python_bin" -m venv --clear "$prefix/venv" </dev/null \
          || die "could not create a virtualenv at $prefix/venv"
      fi
      if [ -z "$pip_args_raw" ]; then
        "$prefix/venv/bin/python" -m pip install --quiet --upgrade pip </dev/null \
          || die "could not upgrade pip in $prefix/venv"
        "$prefix/venv/bin/python" -m pip install --quiet --upgrade "$SRC/agentic_venv" </dev/null \
          || die "pip could not install $tag"
      else
        local pip_extra=()
        read -r -a pip_extra <<<"$pip_args_raw"
        "$prefix/venv/bin/python" -m pip install --quiet --upgrade ${pip_extra[@]+"${pip_extra[@]}"} "$SRC/agentic_venv" </dev/null \
          || die "pip could not install $tag"
      fi
      [ "$bin_dir" = "$prefix/venv/bin" ] || ln -sf "$prefix/venv/bin/agentic-venv" "$bin_dir/agentic-venv"
      ;;
  esac
  ok "installed agentic-venv $version -> $bin_dir/agentic-venv"

  # Remove ephemeral clone immediately (also guarded by trap cleanup EXIT)
  rm -rf "$SRC"
  SRC=""

  # --- 6. Verify installed executable ------------------------------------------
  say "verifying"
  [ -x "$bin_dir/agentic-venv" ] || die "no executable at $bin_dir/agentic-venv — install failed"
  reported="$(AGENTIC_VENV_NO_UPDATE_CHECK=1 "$bin_dir/agentic-venv" --version </dev/null 2>&1)" \
    || die "$bin_dir/agentic-venv --version failed: $reported"
  case "$reported" in
    "agentic-venv $version"|*" $version"|"$version")
      ok "agentic-venv --version -> $reported"
      ;;
    *)
      die "agentic-venv reported '$reported', expected '$version' ($tag)"
      ;;
  esac

  case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *)
      warn "$bin_dir is not on your PATH. Add it to your shell profile:
    export PATH=\"$bin_dir:\$PATH\""
      ;;
  esac

  cat <<EOF

${C_OK}agentic-venv $version is installed.${C_OFF}

Quick start:
  agentic-venv create my-env --vendor claude
  agentic-venv activate my-env
  agentic-venv doctor

Upgrade: re-run this installer.  Uninstall: $uninstall_hint
EOF
}

main "$@"
