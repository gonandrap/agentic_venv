"""Stdlib-only release version checker and zero-trace self-updater for `agentic-venv`."""

from __future__ import annotations

from collections.abc import Callable
import http.client
import importlib.metadata
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

from agentic_venv import __version__
from agentic_venv.models import AgenticVenvError, ExitCode
from agentic_venv.utils.paths import atomic_write_0600, ensure_dir_0700

DEFAULT_REPO_GIT_URL = "https://github.com/gonandrap/agentic_venv.git"
DEFAULT_RELEASE_API_URL = "https://api.github.com/repos/gonandrap/agentic_venv/releases/latest"
DEFAULT_RAW_TAG_INSTALL_URL_TPL = (
    "https://raw.githubusercontent.com/gonandrap/agentic_venv/refs/tags/agentic-venv-{version}/install.sh"
)

CHECK_TTL_SECONDS = 3600
DECLINE_SNOOZE_SECONDS = 86400

_SEMVER_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")
_SKIP_AUTO_UPDATE_SUBCOMMANDS = frozenset({"_shim-exec", "update", "deactivate"})
_SKIP_AUTO_UPDATE_FLAGS = frozenset({"--json", "-h", "--help", "--version"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})


def parse_semver(ver_or_tag: str) -> tuple[int, int, int] | None:
    """Parse `X.Y.Z`, `agentic-venv-X.Y.Z`, or `refs/tags/agentic-venv-X.Y.Z` into `(major, minor, patch)`."""
    if not isinstance(ver_or_tag, str):
        return None
    s = ver_or_tag.strip()
    if not s:
        return None
    if s.startswith("refs/tags/agentic-venv-"):
        s = s[len("refs/tags/agentic-venv-") :]
    elif s.startswith("agentic-venv-"):
        s = s[len("agentic-venv-") :]
    match = _SEMVER_RE.match(s)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_editable_install() -> bool:
    """Return True when `agentic-venv` is installed in PEP 610 editable mode (`dir_info.editable == True`)."""
    for dist_name in ("agentic-venv", "port-session"):
        try:
            dist = importlib.metadata.Distribution.from_name(dist_name)
        except importlib.metadata.PackageNotFoundError:
            continue
        except (OSError, TypeError, ValueError):
            return False

        try:
            raw = dist.read_text("direct_url.json")
            if not raw:
                return False
            doc = json.loads(raw)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return False
        if not isinstance(doc, dict):
            return False
        dir_info = doc.get("dir_info")
        return isinstance(dir_info, dict) and dir_info.get("editable") is True
    return False


def fetch_latest_remote_version(timeout_sec: float = 1.5) -> str | None:
    """Query GitHub `/releases/latest` JSON with `git ls-remote` tag fallback; swallows all errors."""
    deadline = time.monotonic() + float(timeout_sec)
    api_override = os.environ.get("AGENTIC_VENV_RELEASE_API_URL", "").strip()
    repo_override = os.environ.get("AGENTIC_VENV_REPO", "").strip()
    repo_url = repo_override or DEFAULT_REPO_GIT_URL

    if api_override or not repo_override or repo_override == DEFAULT_REPO_GIT_URL:
        api_url = api_override or DEFAULT_RELEASE_API_URL
        rem = deadline - time.monotonic()
        if rem > 0.05:
            try:
                req = urllib.request.Request(
                    api_url,
                    headers={
                        "Accept": "application/vnd.github+json",
                        "User-Agent": f"agentic-venv/{__version__}",
                    },
                )
                with urllib.request.urlopen(req, timeout=rem) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                doc = json.loads(body)
                if isinstance(doc, dict) and not bool(doc.get("draft")) and not bool(doc.get("prerelease")):
                    tag_name = doc.get("tag_name")
                    if isinstance(tag_name, str) and tag_name.strip().startswith("agentic-venv-"):
                        sv = parse_semver(tag_name)
                        if sv is not None:
                            return f"{sv[0]}.{sv[1]}.{sv[2]}"
            except (
                OSError,
                urllib.error.URLError,
                http.client.HTTPException,
                json.JSONDecodeError,
                ValueError,
                TimeoutError,
            ):
                pass

    rem = deadline - time.monotonic()
    if rem <= 0.05:
        return None

    try:
        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"
        git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        proc = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", repo_url, "refs/tags/agentic-venv-*"],
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=rem,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            candidates: list[tuple[tuple[int, int, int], str]] = []
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                ref = parts[1].strip()
                if not ref.startswith("refs/tags/agentic-venv-"):
                    continue
                sv = parse_semver(ref)
                if sv is not None:
                    candidates.append((sv, f"{sv[0]}.{sv[1]}.{sv[2]}"))
            if candidates:
                return max(candidates, key=lambda item: item[0])[1]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    return None


def _cache_file_path() -> Path:
    env_h = os.environ.get("AGENTIC_VENV_HOME", "").strip()
    base = Path(env_h).expanduser() if env_h else (Path.home() / ".agentic-venv")
    return base / "cache" / "update_check.json"


def _read_cache_doc(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _write_cache_doc(path: Path, doc: dict[str, Any]) -> None:
    try:
        ensure_dir_0700(path.parent)
        atomic_write_0600(path, json.dumps(doc, indent=2) + "\n")
    except OSError:
        pass


def record_checked_version(version: str) -> None:
    """Persist fresh `checked_at` and normalized `latest_version` in `0600` `cache/update_check.json`."""
    sv = parse_semver(version)
    if sv is None:
        return
    norm_ver = f"{sv[0]}.{sv[1]}.{sv[2]}"
    cache_path = _cache_file_path()
    doc = _read_cache_doc(cache_path)
    doc["checked_at"] = time.time()
    doc["latest_version"] = norm_ver
    _write_cache_doc(cache_path, doc)


def check_for_update(
    current_version: str = __version__,
    use_cache: bool = True,
    force_network: bool = False,
    respect_snooze: bool = True,
    timeout_sec: float = 1.5,
) -> str | None:
    """Return newer `X.Y.Z` release when available (honoring 1h TTL cache and 24h decline snooze)."""
    cur_sv = parse_semver(current_version)
    if cur_sv is None:
        return None

    cache_path = _cache_file_path()
    cache_doc = _read_cache_doc(cache_path)
    now = time.time()

    latest_version: str | None = None
    if use_cache and not force_network:
        checked_at = cache_doc.get("checked_at")
        cached_latest = cache_doc.get("latest_version")
        if (
            isinstance(checked_at, (int, float))
            and not isinstance(checked_at, bool)
            and (now - float(checked_at)) < CHECK_TTL_SECONDS
            and isinstance(cached_latest, str)
            and parse_semver(cached_latest) is not None
        ):
            latest_version = cached_latest

    if latest_version is None:
        fetched = fetch_latest_remote_version(timeout_sec=timeout_sec)
        if fetched is None or parse_semver(fetched) is None:
            return None
        latest_version = fetched
        now = time.time()
        cache_doc = {
            **cache_doc,
            "checked_at": now,
            "latest_version": latest_version,
        }
        _write_cache_doc(cache_path, cache_doc)

    latest_sv = parse_semver(latest_version)
    if latest_sv is None or latest_sv <= cur_sv:
        return None

    if respect_snooze:
        declined_ver = cache_doc.get("declined_version")
        declined_at = cache_doc.get("declined_at")
        if (
            isinstance(declined_ver, str)
            and parse_semver(declined_ver) == latest_sv
            and isinstance(declined_at, (int, float))
            and not isinstance(declined_at, bool)
            and (now - float(declined_at)) < DECLINE_SNOOZE_SECONDS
        ):
            return None

    return f"{latest_sv[0]}.{latest_sv[1]}.{latest_sv[2]}"


def record_declined_update(version: str) -> None:
    """Record a 24-hour decline snooze for `version` in `0600` `cache/update_check.json`."""
    sv = parse_semver(version)
    if sv is None:
        return
    norm_ver = f"{sv[0]}.{sv[1]}.{sv[2]}"
    cache_path = _cache_file_path()
    doc = _read_cache_doc(cache_path)
    doc["declined_version"] = norm_ver
    doc["declined_at"] = time.time()
    _write_cache_doc(cache_path, doc)


def perform_self_update(
    target_version: str,
    bin_dir: Path | None = None,
    force_editable: bool = False,
    runner_fn: Callable[..., int] | None = None,
) -> int:
    """Download tag-pinned `install.sh` into a `0700` temp file, execute it, and clean up unconditionally."""
    if is_editable_install() and not force_editable and os.environ.get("AGENTIC_VENV_FORCE_SELF_UPDATE") != "1":
        raise AgenticVenvError(
            "ERR_EDITABLE_INSTALL",
            "Current agentic-venv is an editable development checkout; pull git changes directly or pass --force.",
            ExitCode.PREFLIGHT_BLOCKED,
        )

    sv = parse_semver(target_version)
    if sv is None:
        raise AgenticVenvError(
            "ERR_INVALID_ARGUMENTS",
            f"Invalid release version or tag '{target_version}' (expected X.Y.Z or agentic-venv-X.Y.Z).",
            ExitCode.PREFLIGHT_BLOCKED,
        )
    ver = f"{sv[0]}.{sv[1]}.{sv[2]}"

    script_url = os.environ.get("AGENTIC_VENV_INSTALL_SCRIPT_URL", "").strip() or DEFAULT_RAW_TAG_INSTALL_URL_TPL.format(
        version=ver
    )

    eff_bin_dir: Path | None = None
    if bin_dir is not None:
        eff_bin_dir = Path(bin_dir).expanduser()
    elif not os.environ.get("AGENTIC_VENV_BIN_DIR", "").strip() and sys.argv and os.path.sep in sys.argv[0]:
        abs_argv0 = Path(os.path.abspath(sys.argv[0]))
        if (
            abs_argv0.name == "agentic-venv"
            and ".venv" not in abs_argv0.parts
            and not is_editable_install()
            and os.path.realpath(abs_argv0.parent) != os.path.realpath(Path(sys.prefix) / "bin")
        ):
            eff_bin_dir = abs_argv0.parent

    tmp_dir = Path(tempfile.mkdtemp(prefix="av-self-update-"))
    try:
        os.chmod(tmp_dir, 0o700)
        try:
            req = urllib.request.Request(
                script_url,
                headers={"User-Agent": f"agentic-venv/{__version__}"},
            )
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                script_bytes = resp.read()
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError) as exc:
            raise AgenticVenvError(
                "ERR_UPDATE_DOWNLOAD_FAILED",
                f"Failed to download installer from '{script_url}': {exc}",
                ExitCode.PREFLIGHT_BLOCKED,
            ) from exc

        if not script_bytes:
            raise AgenticVenvError(
                "ERR_UPDATE_DOWNLOAD_FAILED",
                f"Downloaded installer from '{script_url}' was empty.",
                ExitCode.PREFLIGHT_BLOCKED,
            )

        tmp_script = tmp_dir / "install.sh"
        fd = os.open(str(tmp_script), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
        try:
            os.fchmod(fd, 0o700)
            view = memoryview(script_bytes)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)

        extra_flags: list[str] = []
        if eff_bin_dir is not None:
            extra_flags.extend(["--bin-dir", str(eff_bin_dir)])

        cmd = ["bash", str(tmp_script), "--tag", f"agentic-venv-{ver}", *extra_flags]
        child_env = os.environ.copy()
        child_env["AGENTIC_VENV_NO_UPDATE_CHECK"] = "1"

        if runner_fn is not None:
            rc = int(runner_fn(cmd, child_env))
        else:
            err_out = sys.stderr
            try:
                err_fd = err_out.fileno()
            except (AttributeError, OSError, io.UnsupportedOperation):
                err_fd = None

            if err_fd is not None:
                proc = subprocess.run(
                    cmd,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=err_out,
                    stderr=err_out,
                    check=False,
                )
                rc = int(proc.returncode)
            else:
                proc = subprocess.run(
                    cmd,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.stdout:
                    err_out.write(proc.stdout)
                if proc.stderr:
                    err_out.write(proc.stderr)
                if hasattr(err_out, "flush"):
                    err_out.flush()
                rc = int(proc.returncode)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return rc


def _stream_is_tty(stream: Any) -> bool:
    isatty_fn = getattr(stream, "isatty", None)
    if not callable(isatty_fn):
        return False
    try:
        return bool(isatty_fn())
    except (OSError, ValueError):
        return False


def maybe_prompt_auto_update(
    raw_args: list[str],
    stdin: Any = None,
    stderr: Any = None,
    current_version: str = __version__,
    runner_fn: Callable[[list[str], dict[str, str]], int] | None = None,
) -> bool:
    """Check for newer releases on interactive TTY invocations and optionally self-update."""
    if os.environ.get("AGENTIC_VENV_NO_UPDATE_CHECK", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return False

    force_check = os.environ.get("AGENTIC_VENV_FORCE_UPDATE_CHECK") == "1"
    if "PYTEST_CURRENT_TEST" in os.environ and not force_check:
        return False

    if any(tok in _SKIP_AUTO_UPDATE_FLAGS for tok in raw_args):
        return False

    first_non_flag = next((tok for tok in raw_args if not tok.startswith("-")), None)
    if first_non_flag in _SKIP_AUTO_UPDATE_SUBCOMMANDS:
        return False

    in_stream = stdin if stdin is not None else sys.stdin
    err_stream = stderr if stderr is not None else sys.stderr
    if not _stream_is_tty(in_stream) or not _stream_is_tty(err_stream):
        return False

    if is_editable_install() and not force_check:
        return False

    newer = check_for_update(current_version=current_version)
    if not newer:
        return False

    try:
        err_stream.write(f"A new version of agentic-venv is available: {current_version} -> {newer}. Update now? [Y/n]: ")
        if hasattr(err_stream, "flush"):
            err_stream.flush()
        ans = in_stream.readline()
    except (OSError, EOFError):
        return False

    if ans == "":
        return False

    choice = ans.strip().lower()
    if choice in ("", "y", "yes"):
        try:
            rc = perform_self_update(
                target_version=newer,
                force_editable=force_check,
                runner_fn=runner_fn,
            )
        except (AgenticVenvError, OSError, subprocess.SubprocessError) as exc:
            try:
                err_stream.write(f"[WARN_AUTO_UPDATE_FAILED] Could not update to {newer}: {exc}\n")
                if hasattr(err_stream, "flush"):
                    err_stream.flush()
            except OSError:
                pass
            return False

        if rc != 0:
            try:
                err_stream.write(f"[WARN_AUTO_UPDATE_FAILED] Installer exited with status {rc}; continuing.\n")
                if hasattr(err_stream, "flush"):
                    err_stream.flush()
            except OSError:
                pass
            return False
        return True

    record_declined_update(newer)
    return False
