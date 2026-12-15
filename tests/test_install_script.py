"""Hermetic TDD tests for Task 2: Zero-Trace Host One-Liner Installer (install.sh)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import sysconfig
from pathlib import Path

from conftest import git_run

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "install.sh"

_MINIMAL_HATCHLING_BUILD = '''\
"""Minimal offline PEP 517 hatchling.build shim for sandboxed unit tests."""

from __future__ import annotations

import base64
import hashlib
import tomllib
import zipfile
from pathlib import Path


def get_requires_for_build_wheel(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    root = Path.cwd()
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    proj = data["project"]
    name = proj["name"]
    dist = name.replace("-", "_")
    version = proj["version"]
    dist_info = f"{dist}-{version}.dist-info"
    whl_name = f"{dist}-{version}-py3-none-any.whl"
    whl_path = Path(wheel_directory) / whl_name

    records: list[str] = []

    def _add_bytes(zf: zipfile.ZipFile, arcname: str, payload: bytes) -> None:
        zf.writestr(arcname, payload)
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        records.append(f"{arcname},sha256={digest},{len(payload)}")

    src_root = root / "src"
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_root.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                rel = path.relative_to(src_root).as_posix()
                _add_bytes(zf, rel, path.read_bytes())

        metadata = f"Metadata-Version: 2.1\\nName: {name}\\nVersion: {version}\\n"
        _add_bytes(zf, f"{dist_info}/METADATA", metadata.encode("utf-8"))

        wheel_meta = (
            "Wheel-Version: 1.0\\n"
            "Generator: hatchling\\n"
            "Root-Is-Purelib: true\\n"
            "Tag: py3-none-any\\n"
        )
        _add_bytes(zf, f"{dist_info}/WHEEL", wheel_meta.encode("utf-8"))

        scripts = proj.get("scripts") or {}
        if scripts:
            ep_lines = ["[console_scripts]"] + [f"{k} = {v}" for k, v in scripts.items()]
            _add_bytes(zf, f"{dist_info}/entry_points.txt", ("\\n".join(ep_lines) + "\\n").encode("utf-8"))

        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\\n".join(records) + "\\n").encode("utf-8"))

    return whl_name
'''


def _create_tagged_origin_from_real_source(
    tmp_path: Path,
    versions: tuple[str, ...] = ("0.2.9", "0.2.10"),
    decoy_tags: tuple[str, ...] = ("v9.9.9", "agentic-venv-0.3.0-rc1"),
) -> Path:
    """Create a local bare git repository containing real agentic-venv code at release tags."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "seed_work"
    origin.mkdir(parents=True, exist_ok=True)
    git_run(origin, "init", "--bare", "-b", "main")
    git_run(tmp_path, "clone", str(origin), str(work))
    git_run(work, "checkout", "-B", "main")

    shutil.copy2(REPO_ROOT / "pyproject.toml", work / "pyproject.toml")
    shutil.copytree(
        REPO_ROOT / "src",
        work / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (work / "README.md").write_text("# agentic-venv\n", encoding="utf-8")

    git_run(work, "add", ".")
    git_run(work, "commit", "-m", "feat: seed main")
    git_run(work, "push", "-u", "origin", "main")

    base_pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    base_init = (REPO_ROOT / "src" / "agentic_venv" / "__init__.py").read_text(encoding="utf-8")

    for ver in versions:
        git_run(work, "checkout", "-B", f"release/agentic-venv-{ver}", "main")
        (work / "pyproject.toml").write_text(
            base_pyproject.replace('version = "0.2.0"', f'version = "{ver}"', 1),
            encoding="utf-8",
        )
        (work / "src" / "agentic_venv" / "__init__.py").write_text(
            base_init.replace('__version__ = "0.2.0"', f'__version__ = "{ver}"', 1),
            encoding="utf-8",
        )
        git_run(work, "add", "pyproject.toml", "src/agentic_venv/__init__.py")
        git_run(work, "commit", "--allow-empty", "-m", f"chore(release): agentic-venv-{ver}")
        git_run(work, "tag", "-a", f"agentic-venv-{ver}", "-m", f"Release {ver}")
        git_run(work, "push", "origin", f"refs/tags/agentic-venv-{ver}")

    git_run(work, "checkout", "main")
    for decoy in decoy_tags:
        git_run(work, "tag", "-a", decoy, "-m", f"Decoy {decoy}")
        git_run(work, "push", "origin", f"refs/tags/{decoy}")

    shutil.rmtree(work)
    return origin


def _populate_offline_runtime_and_hatchling(site_dir: Path) -> None:
    """Populate site_dir with symlinked runtime deps from .venv plus minimal hatchling shim."""
    site_dir.mkdir(parents=True, exist_ok=True)
    host_purelib = Path(sysconfig.get_path("purelib"))

    skip_prefixes = (
        "_editable",
        "agentic_venv",
        "port_session",
        "_virtualenv",
        "pip",
        "pytest",
        "_pytest",
        "pluggy",
        "iniconfig",
        "pygments",
    )
    for entry in host_purelib.iterdir():
        name = entry.name
        if name == "__pycache__" or name == "py.py" or name.startswith(skip_prefixes):
            continue
        dest = site_dir / name
        if not dest.exists():
            os.symlink(entry, dest)

    hatch_dir = site_dir / "hatchling"
    if not (hatch_dir / "build.py").exists():
        hatch_dir.mkdir(parents=True, exist_ok=True)
        (hatch_dir / "__init__.py").write_text("", encoding="utf-8")
        (hatch_dir / "build.py").write_text(_MINIMAL_HATCHLING_BUILD, encoding="utf-8")


def _preseed_offline_venv(prefix_dir: Path) -> Path:
    """Pre-create PREFIX/venv with stdlib pip + runtime deps from .venv for 100% offline install."""
    venv_dir = prefix_dir / "venv"
    prefix_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)

    venv_python = venv_dir / "bin" / "python"
    target_purelib = Path(
        subprocess.check_output(
            [str(venv_python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
    )
    _populate_offline_runtime_and_hatchling(target_purelib)
    return venv_dir


def _run_installer(
    *args: str,
    home: Path,
    tmpdir: Path,
    cwd: Path | None = None,
    piped: bool = False,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run install.sh either directly or piped via stdin (`curl | bash -s -- ...`)."""
    assert INSTALL_SCRIPT.is_file(), f"Missing installer script: {INSTALL_SCRIPT}"
    home.mkdir(parents=True, exist_ok=True)
    tmpdir.mkdir(parents=True, exist_ok=True)
    run_cwd = cwd if cwd is not None else tmpdir
    run_cwd.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    for key in list(env):
        if key.startswith("AGENTIC_VENV_"):
            env.pop(key)
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmpdir)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if extra_env:
        env.update(extra_env)

    if piped:
        script_bytes = INSTALL_SCRIPT.read_text(encoding="utf-8")
        cmd = ["bash", "-s", "--", *args] if args else ["bash"]
        return subprocess.run(
            cmd,
            input=script_bytes,
            cwd=str(run_cwd),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    return subprocess.run(
        [str(INSTALL_SCRIPT), *args],
        cwd=str(run_cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_install_script_exists_and_is_executable() -> None:
    assert INSTALL_SCRIPT.is_file(), "install.sh must exist at repository root"
    mode = INSTALL_SCRIPT.stat().st_mode
    assert bool(mode & stat.S_IXUSR), "install.sh must be executable (chmod 0755)"


def test_help_works_directly_and_when_piped_to_bash(tmp_path: Path) -> None:
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"

    direct = _run_installer("--help", home=home, tmpdir=tmpdir, piped=False)
    assert direct.returncode == 0, direct.stderr
    for expected in ("--tag", "--repo", "--bin-dir", "--prefix", "--method", "--dry-run"):
        assert expected in direct.stdout

    piped = _run_installer("--help", home=home, tmpdir=tmpdir, piped=True)
    assert piped.returncode == 0, piped.stderr
    assert piped.stdout == direct.stdout
    assert list(home.iterdir()) == []
    assert list(tmpdir.glob("agentic-venv-src.*")) == []


def test_unknown_flag_and_invalid_method_exit_two(tmp_path: Path) -> None:
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"

    unknown = _run_installer("--not-a-real-flag", home=home, tmpdir=tmpdir, piped=True)
    assert unknown.returncode == 2
    assert "unknown" in unknown.stderr.lower()

    bad_method = _run_installer("--method", "conda", home=home, tmpdir=tmpdir)
    assert bad_method.returncode == 2
    assert "method" in bad_method.stderr.lower()


def test_tag_validation_rejects_leading_v_and_non_semver(tmp_path: Path) -> None:
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"

    for invalid_tag in ("v0.2.9", "agentic-venv-v0.2.9", "0.2.9-rc1", "latest"):
        res = _run_installer("--tag", invalid_tag, "--dry-run", home=home, tmpdir=tmpdir)
        assert res.returncode != 0, f"Expected failure for {invalid_tag}"
        assert invalid_tag in res.stderr
        assert list(tmpdir.glob("agentic-venv-src.*")) == []


def test_dry_run_resolves_numeric_latest_tag_and_mutates_nothing(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(
        tmp_path,
        versions=("0.2.2", "0.2.9", "0.2.10"),
        decoy_tags=("v9.9.9", "agentic-venv-0.3.0-rc1"),
    )
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    bin_dir = home / ".local" / "bin"
    prefix_dir = home / ".local" / "share" / "agentic-venv"

    res = _run_installer(
        "--dry-run",
        "--repo",
        str(origin),
        "--bin-dir",
        str(bin_dir),
        "--prefix",
        str(prefix_dir),
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        piped=True,
        extra_env={"AGENTIC_VENV_PYTHON": sys.executable},
    )
    assert res.returncode == 0, res.stderr
    assert "agentic-venv-0.2.10" in res.stdout
    assert "v9.9.9" not in res.stdout
    assert "0.3.0-rc1" not in res.stdout
    assert not bin_dir.exists()
    assert not prefix_dir.exists()
    assert not (home / ".agentic-venv").exists()
    assert list(tmpdir.glob("agentic-venv-src.*")) == []


def test_fails_closed_when_remote_has_no_release_tags(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(
        tmp_path,
        versions=(),
        decoy_tags=("v1.0.0", "agentic-venv-0.3.0-rc1"),
    )
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"

    res = _run_installer(
        "--repo",
        str(origin),
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        extra_env={"AGENTIC_VENV_PYTHON": sys.executable},
    )
    assert res.returncode == 1
    assert "no agentic-venv-" in res.stderr.lower() or "release tag" in res.stderr.lower()
    assert list(tmpdir.glob("agentic-venv-src.*")) == []


def test_zero_trace_cleanup_on_clone_failure(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.2.0",), decoy_tags=())
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"

    res = _run_installer(
        "--repo",
        str(origin),
        "--tag",
        "9.9.9",
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        piped=True,
        extra_env={"AGENTIC_VENV_PYTHON": sys.executable},
    )
    assert res.returncode == 1
    assert "agentic-venv-9.9.9" in res.stderr
    assert list(tmpdir.glob("agentic-venv-src.*")) == []
    assert not (home / ".agentic-venv").exists()


def test_end_to_end_offline_venv_install_and_upgrade_zero_trace(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(
        tmp_path,
        versions=("0.2.9", "0.2.10"),
        decoy_tags=("v9.9.9", "agentic-venv-0.3.0-rc1"),
    )
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    bin_dir = home / ".local" / "bin"
    prefix_dir = home / ".local" / "share" / "agentic-venv"

    venv_dir = _preseed_offline_venv(prefix_dir)
    offline_env = {
        "AGENTIC_VENV_PYTHON": sys.executable,
        "AGENTIC_VENV_PIP_ARGS": "--no-build-isolation --no-deps",
    }

    # 1. Install bare semver `--tag 0.2.9` piped via `bash -s --`
    res_pinned = _run_installer(
        "--repo",
        str(origin),
        "--tag",
        "0.2.9",
        "--bin-dir",
        str(bin_dir),
        "--prefix",
        str(prefix_dir),
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        piped=True,
        extra_env=offline_env,
    )
    assert res_pinned.returncode == 0, f"STDOUT:\n{res_pinned.stdout}\nSTDERR:\n{res_pinned.stderr}"
    installed_bin = bin_dir / "agentic-venv"
    assert installed_bin.is_symlink() or installed_bin.is_file()

    ver_029 = subprocess.run(
        [str(installed_bin), "--version"],
        env={**os.environ, "HOME": str(home), "AGENTIC_VENV_NO_UPDATE_CHECK": "1"},
        text=True,
        capture_output=True,
        check=True,
    )
    assert ver_029.stdout.strip() == "agentic-venv 0.2.9"
    assert list(tmpdir.glob("agentic-venv-src.*")) == []
    assert not (home / ".agentic-venv").exists(), "install.sh must NOT create ~/.agentic-venv"

    # 2. Seed an existing user environment marker, then run pure `cat install.sh | bash` upgrade to 0.2.10
    existing_marker = home / ".agentic-venv" / "envs" / "demo" / "marker.txt"
    existing_marker.parent.mkdir(parents=True, exist_ok=True)
    existing_marker.write_text("keep-me\n", encoding="utf-8")

    res_upgrade = _run_installer(
        home=home,
        tmpdir=tmpdir,
        piped=True,
        extra_env={
            **offline_env,
            "AGENTIC_VENV_REPO": str(origin),
            "AGENTIC_VENV_BIN_DIR": str(bin_dir),
            "AGENTIC_VENV_PREFIX": str(prefix_dir),
            "AGENTIC_VENV_INSTALL_METHOD": "venv",
        },
    )
    assert res_upgrade.returncode == 0, f"STDOUT:\n{res_upgrade.stdout}\nSTDERR:\n{res_upgrade.stderr}"

    ver_0210 = subprocess.run(
        [str(installed_bin), "--version"],
        env={**os.environ, "HOME": str(home), "AGENTIC_VENV_NO_UPDATE_CHECK": "1"},
        text=True,
        capture_output=True,
        check=True,
    )
    assert ver_0210.stdout.strip() == "agentic-venv 0.2.10"

    mod_file = Path(
        subprocess.check_output(
            [str(venv_dir / "bin" / "python"), "-c", "import agentic_venv; print(agentic_venv.__file__)"],
            text=True,
        ).strip()
    ).resolve()
    assert "site-packages" in mod_file.parts
    assert venv_dir.resolve() in mod_file.parents
    assert tmpdir.resolve() not in mod_file.parents
    assert REPO_ROOT.resolve() not in mod_file.parents

    assert list(tmpdir.glob("agentic-venv-src.*")) == []
    assert existing_marker.read_text(encoding="utf-8") == "keep-me\n"


def test_uv_and_pipx_methods_invoke_non_editable_isolated_install(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.2.10",), decoy_tags=())
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    fake_tools = tmp_path / "fake_tools"
    fake_tools.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "tool_invocations.log"

    # Mock `uv` that verifies cloned source exists, logs argv + UV_TOOL_BIN_DIR, and writes installed binary
    fake_uv = fake_tools / "uv"
    fake_uv.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "${1:-}" = "--version" ]; then echo "uv 0.6.0"; exit 0; fi\n'
        f'printf "uv|%s|%s\\n" "${{UV_TOOL_BIN_DIR:-}}" "$*" >> "{log_file}"\n'
        'for src_arg in "$@"; do :; done\n'
        '[ -f "$src_arg/pyproject.toml" ] || exit 91\n'
        'printf "%s\\n" "$(dirname "$src_arg")" > "' + str(tmp_path / "seen_src_uv.txt") + '"\n'
        'mkdir -p "$UV_TOOL_BIN_DIR"\n'
        'printf "#!/usr/bin/env bash\\necho \\"agentic-venv 0.2.10\\"\\n" > "$UV_TOOL_BIN_DIR/agentic-venv"\n'
        'chmod +x "$UV_TOOL_BIN_DIR/agentic-venv"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    bin_uv = home / "bin_uv"
    res_uv = _run_installer(
        "--repo",
        str(origin),
        "--bin-dir",
        str(bin_uv),
        "--method",
        "auto",
        home=home,
        tmpdir=tmpdir,
        piped=True,
        extra_env={"PATH": f"{fake_tools}:{os.environ.get('PATH', '')}"},
    )
    assert res_uv.returncode == 0, res_uv.stderr
    seen_src_uv = Path((tmp_path / "seen_src_uv.txt").read_text(encoding="utf-8").strip())
    assert not seen_src_uv.exists(), "Temp clone directory must be removed on exit"

    uv_log = log_file.read_text(encoding="utf-8").strip()
    assert uv_log.startswith(f"uv|{bin_uv}|tool install --force --python >=3.12 ")
    assert " -e " not in uv_log and "--editable" not in uv_log

    # Remove fake uv and add fake pipx to verify `pipx` method
    fake_uv.unlink()
    fake_pipx = fake_tools / "pipx"
    fake_pipx.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "pipx|%s|%s\\n" "${{PIPX_BIN_DIR:-}}" "$*" >> "{log_file}"\n'
        'for src_arg in "$@"; do :; done\n'
        '[ -f "$src_arg/pyproject.toml" ] || exit 92\n'
        'printf "%s\\n" "$(dirname "$src_arg")" > "' + str(tmp_path / "seen_src_pipx.txt") + '"\n'
        'mkdir -p "$PIPX_BIN_DIR"\n'
        'printf "#!/usr/bin/env bash\\necho \\"agentic-venv 0.2.10\\"\\n" > "$PIPX_BIN_DIR/agentic-venv"\n'
        'chmod +x "$PIPX_BIN_DIR/agentic-venv"\n',
        encoding="utf-8",
    )
    fake_pipx.chmod(0o755)

    bin_pipx = home / "bin_pipx"
    res_pipx = _run_installer(
        "--repo",
        str(origin),
        "--bin-dir",
        str(bin_pipx),
        "--method",
        "pipx",
        home=home,
        tmpdir=tmpdir,
        piped=True,
        extra_env={"PATH": f"{fake_tools}:{os.environ.get('PATH', '')}"},
    )
    assert res_pipx.returncode == 0, res_pipx.stderr
    seen_src_pipx = Path((tmp_path / "seen_src_pipx.txt").read_text(encoding="utf-8").strip())
    assert not seen_src_pipx.exists(), "Temp clone directory must be removed on exit"

    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert lines[1].startswith(f"pipx|{bin_pipx}|install --force ")
    assert " -e " not in lines[1] and "--editable" not in lines[1]
    assert not (home / ".agentic-venv").exists()


def test_relative_prefix_and_bin_dir_resolve_to_working_absolute_symlink(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.2.10",), decoy_tags=())
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    offline_env = {
        "AGENTIC_VENV_PYTHON": sys.executable,
        "AGENTIC_VENV_PIP_ARGS": "--no-build-isolation --no-deps",
    }

    # 1. Dry-run with relative paths must print normalized absolute paths without creating dirs
    dry = _run_installer(
        "--dry-run",
        "--repo",
        str(origin),
        "--prefix",
        "./dry-prefix",
        "--bin-dir",
        "./dry-bin",
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        cwd=tmp_path,
        extra_env=offline_env,
    )
    assert dry.returncode == 0, f"STDOUT:\n{dry.stdout}\nSTDERR:\n{dry.stderr}"
    assert f"{tmp_path}/dry-prefix/venv/bin/agentic-venv" in dry.stdout
    assert f"{tmp_path}/dry-bin/agentic-venv" in dry.stdout
    assert not (tmp_path / "dry-prefix").exists()
    assert not (tmp_path / "dry-bin").exists()

    # 2. Live install from cwd=tmp_path with relative --prefix and --bin-dir
    rel_prefix = tmp_path / "rel-prefix"
    rel_bin = tmp_path / "rel-bin"
    _preseed_offline_venv(rel_prefix)

    res = _run_installer(
        "--repo",
        str(origin),
        "--prefix",
        "./rel-prefix",
        "--bin-dir",
        "./rel-bin",
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        cwd=tmp_path,
        extra_env=offline_env,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

    installed_bin = rel_bin / "agentic-venv"
    assert installed_bin.is_symlink()
    link_target = os.readlink(installed_bin)
    assert os.path.isabs(link_target), f"Expected absolute symlink target, got: {link_target}"
    assert installed_bin.resolve() == (rel_prefix / "venv" / "bin" / "agentic-venv").resolve()

    # Invoking from a completely unrelated working directory must still resolve cleanly
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir(parents=True, exist_ok=True)
    ver = subprocess.run(
        [str(installed_bin), "--version"],
        cwd=str(other_cwd),
        env={**os.environ, "HOME": str(home), "AGENTIC_VENV_NO_UPDATE_CHECK": "1"},
        text=True,
        capture_output=True,
        check=True,
    )
    assert ver.stdout.strip() == "agentic-venv 0.2.10"


def test_venv_method_self_heals_dangling_symlink_and_pipless_venv(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.2.10",), decoy_tags=())
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    offline_site = tmp_path / "offline_site"
    _populate_offline_runtime_and_hatchling(offline_site)

    self_heal_env = {
        "AGENTIC_VENV_PYTHON": sys.executable,
        "AGENTIC_VENV_PIP_ARGS": "--no-build-isolation --no-deps",
        "PYTHONPATH": str(offline_site),
    }

    # Case A: Dangling $prefix/venv/bin/python symlink (e.g. upgraded Homebrew Python)
    dangling_prefix = tmp_path / "dangling-prefix"
    dangling_bin = tmp_path / "dangling-bin"
    (dangling_prefix / "venv" / "bin").mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path / "missing-python-3.12", dangling_prefix / "venv" / "bin" / "python")
    stale_dangling = dangling_prefix / "venv" / "stale_dangling.txt"
    stale_dangling.write_text("leftover\n", encoding="utf-8")

    res_dangling = _run_installer(
        "--repo",
        str(origin),
        "--tag",
        "0.2.10",
        "--prefix",
        str(dangling_prefix),
        "--bin-dir",
        str(dangling_bin),
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        extra_env=self_heal_env,
    )
    assert res_dangling.returncode == 0, f"STDOUT:\n{res_dangling.stdout}\nSTDERR:\n{res_dangling.stderr}"
    assert not stale_dangling.exists(), "Expected --clear to wipe broken venv directory"
    ver_a = subprocess.run(
        [str(dangling_bin / "agentic-venv"), "--version"],
        env={
            **os.environ,
            "HOME": str(home),
            "AGENTIC_VENV_NO_UPDATE_CHECK": "1",
            "PYTHONPATH": str(offline_site),
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert ver_a.stdout.strip() == "agentic-venv 0.2.10"

    # Case B: Executable $prefix/venv/bin/python (>=3.12) missing pip (e.g. mid-ensurepip abort)
    pipless_prefix = tmp_path / "pipless-prefix"
    pipless_bin = tmp_path / "pipless-bin"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(pipless_prefix / "venv")],
        check=True,
    )
    stale_pipless = pipless_prefix / "venv" / "stale_pipless.txt"
    stale_pipless.write_text("leftover\n", encoding="utf-8")
    pip_check = subprocess.run(
        [str(pipless_prefix / "venv" / "bin" / "python"), "-m", "pip", "--version"],
        env={**os.environ, "PYTHONPATH": str(offline_site)},
        capture_output=True,
        check=False,
    )
    assert pip_check.returncode != 0, "Precondition: venv must have no working pip"

    res_pipless = _run_installer(
        "--repo",
        str(origin),
        "--tag",
        "0.2.10",
        "--prefix",
        str(pipless_prefix),
        "--bin-dir",
        str(pipless_bin),
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        extra_env=self_heal_env,
    )
    assert res_pipless.returncode == 0, f"STDOUT:\n{res_pipless.stdout}\nSTDERR:\n{res_pipless.stderr}"
    assert not stale_pipless.exists(), "Expected --clear to rebuild pip-less venv"
    ver_b = subprocess.run(
        [str(pipless_bin / "agentic-venv"), "--version"],
        env={
            **os.environ,
            "HOME": str(home),
            "AGENTIC_VENV_NO_UPDATE_CHECK": "1",
            "PYTHONPATH": str(offline_site),
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert ver_b.stdout.strip() == "agentic-venv 0.2.10"


def test_version_verification_rejects_prefix_collision(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.2.1", "0.2.10"), decoy_tags=())
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    fake_tools = tmp_path / "fake_tools"
    fake_tools.mkdir(parents=True, exist_ok=True)

    # Fake uv installs a binary reporting 0.2.10 even when --tag 0.2.1 was requested
    fake_uv = fake_tools / "uv"
    fake_uv.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "${1:-}" = "--version" ]; then echo "uv 0.6.0"; exit 0; fi\n'
        'mkdir -p "$UV_TOOL_BIN_DIR"\n'
        'printf "#!/usr/bin/env bash\\necho \\"agentic-venv 0.2.10\\"\\n" > "$UV_TOOL_BIN_DIR/agentic-venv"\n'
        'chmod +x "$UV_TOOL_BIN_DIR/agentic-venv"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    res = _run_installer(
        "--repo",
        str(origin),
        "--tag",
        "0.2.1",
        "--bin-dir",
        str(home / "bin"),
        "--method",
        "uv",
        home=home,
        tmpdir=tmpdir,
        extra_env={"PATH": f"{fake_tools}:{os.environ.get('PATH', '')}"},
    )
    assert res.returncode == 1
    assert "0.2.10" in res.stderr and "0.2.1" in res.stderr


def test_venv_method_with_bin_dir_equal_to_prefix_venv_bin_avoids_self_symlink(tmp_path: Path) -> None:
    origin = _create_tagged_origin_from_real_source(tmp_path, versions=("0.2.10",), decoy_tags=())
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    prefix_dir = home / ".local" / "share" / "agentic-venv"
    venv_dir = _preseed_offline_venv(prefix_dir)
    same_bin = venv_dir / "bin"

    res = _run_installer(
        "--repo",
        str(origin),
        "--tag",
        "0.2.10",
        "--prefix",
        str(prefix_dir),
        "--bin-dir",
        str(same_bin),
        "--method",
        "venv",
        home=home,
        tmpdir=tmpdir,
        extra_env={
            "AGENTIC_VENV_PYTHON": sys.executable,
            "AGENTIC_VENV_PIP_ARGS": "--no-build-isolation --no-deps",
        },
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    exe = same_bin / "agentic-venv"
    assert exe.is_file() and not exe.is_symlink()

