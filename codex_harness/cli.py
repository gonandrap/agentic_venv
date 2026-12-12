"""Unified CLI for creating, inspecting, attaching, running, and promoting Codex harnesses."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from codex_harness.emitter import emit_harness
from codex_harness.extractors import extract_harness
from codex_harness.models import HARNESS_PARTS, ExtractRequest
from codex_harness.snapshot import (
    diff_harness_files,
    format_diff_report,
    load_harness_file,
    save_harness_file,
)

DEFAULT_BUNDLE = Path(__file__).resolve().parent.parent
DEFAULT_USER_CODEX = Path.home() / ".codex"
CONTRIB_ROOT = Path(
    os.path.realpath(
        os.environ.get("CODEX_HARNESS_ISOLATED_ROOT", str(Path.home() / "contribution"))
    )
)

MARKER_NAME = ".codex-harness-managed"
EXCLUDE_BEGIN = "# >>> codex-harness >>>"
EXCLUDE_END = "# <<< codex-harness <<<"
EXCLUDE_BLOCK = f"{EXCLUDE_BEGIN}\n.codex/\n{EXCLUDE_END}\n"

USER_CREATED_CONFIG_ITEMS = (
    "config.toml",
    "contribution.config.toml",
    "AGENTS.md",
    "hooks.json",
    ".caveman-active",
    "rules",
    "hooks",
    "statusline",
    "agents",
)


def get_bundle_dir() -> Path:
    return Path(os.environ.get("CODEX_HARNESS_HOME") or DEFAULT_BUNDLE)


def get_user_codex_dir() -> Path:
    return Path(os.environ.get("CODEX_HARNESS_USER_HOME") or DEFAULT_USER_CODEX)


def get_harnesses_dir() -> Path:
    return get_bundle_dir() / "harnesses"


def resolve_harness_bundle(harness_arg: str | None) -> Path:
    """Resolve ``--harness`` name or path to a harness bundle directory."""
    base = get_bundle_dir()
    if not harness_arg or harness_arg == "default":
        return base
    named = base / "harnesses" / harness_arg
    if named.is_dir():
        return named.resolve()
    explicit = Path(harness_arg).expanduser()
    if explicit.is_dir():
        return explicit.resolve()
    raise FileNotFoundError(
        f"Harness not found: {harness_arg!r} (checked {named} and {explicit})"
    )


def parse_include_user_arg(raw: str | None, *, has_project: bool) -> tuple[str, ...]:
    """Parse ``--include-user`` flag into a normalized tuple of HARNESS_PARTS."""
    if not has_project:
        return HARNESS_PARTS
    if raw is None:
        return ()
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "all":
        return HARNESS_PARTS
    if cleaned.lower() == "none":
        return ()
    parts: list[str] = []
    for token in cleaned.split(","):
        part = token.strip().lower()
        if not part:
            continue
        if part not in HARNESS_PARTS:
            raise ValueError(
                f"Invalid --include-user part: {part!r}. "
                f"Choose from: all, {', '.join(HARNESS_PARTS)}"
            )
        if part not in parts:
            parts.append(part)
    return tuple(parts)


def compute_auto_slug(
    vendor: str,
    project_dir: Path | None,
    include_user: tuple[str, ...],
) -> str:
    if project_dir is None:
        return f"{vendor}-user"
    raw_name = project_dir.resolve().name
    proj_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_name).strip("-") or "project"
    if include_user:
        return f"{vendor}-{proj_slug}+user"
    return f"{vendor}-{proj_slug}"


def is_in_contribution(path: Path) -> bool:
    try:
        real = Path(os.path.realpath(path))
    except OSError:
        real = path.resolve()
    return real == CONTRIB_ROOT or CONTRIB_ROOT in real.parents


def resolve_profile(profile: str, target_dir: Path) -> str:
    if profile == "auto":
        return "contribution" if is_in_contribution(target_dir) else "default"
    return profile


def find_git_exclude(target_dir: Path) -> Path | None:
    res = subprocess.run(
        ["git", "-C", str(target_dir), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or res.stdout.strip() != "true":
        return None
    res2 = subprocess.run(
        ["git", "-C", str(target_dir), "rev-parse", "--git-path", "info/exclude"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res2.returncode != 0 or not res2.stdout.strip():
        return None
    raw = Path(res2.stdout.strip())
    return raw if raw.is_absolute() else (target_dir / raw).resolve()


def strip_exclude_block(text: str) -> str:
    pattern = re.compile(
        r"(?:\r?\n)?"
        + re.escape(EXCLUDE_BEGIN)
        + r"\r?\n[\s\S]*?"
        + re.escape(EXCLUDE_END)
        + r"\r?\n?",
        re.MULTILINE,
    )
    cleaned = pattern.sub("\n", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).lstrip("\n")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned


def add_git_exclude(exclude_path: Path) -> None:
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    base = strip_exclude_block(existing)
    if base and not base.endswith("\n"):
        base += "\n"
    new_content = (base + "\n" if base else "") + EXCLUDE_BLOCK
    exclude_path.write_text(new_content, encoding="utf-8")


def remove_git_exclude(exclude_path: Path) -> bool:
    if not exclude_path.exists():
        return False
    existing = exclude_path.read_text(encoding="utf-8")
    if EXCLUDE_BEGIN not in existing:
        return False
    cleaned = strip_exclude_block(existing)
    exclude_path.write_text(cleaned, encoding="utf-8")
    return True


def has_git_exclude(exclude_path: Path) -> bool:
    if not exclude_path.exists():
        return False
    content = exclude_path.read_text(encoding="utf-8")
    return EXCLUDE_BEGIN in content and EXCLUDE_END in content


def _toml_quote(s: str) -> str:
    return json.dumps(s)


def _extract_table_sections(toml_text: str, prefixes: tuple[str, ...]) -> str:
    """Extract raw TOML table blocks whose header starts with any prefix."""
    lines = toml_text.splitlines(keepends=True)
    kept: list[str] = []
    in_match = False
    for line in lines:
        stripped = line.strip()
        if (
            stripped.startswith("[")
            and not stripped.startswith("[[")
            and stripped.endswith("]")
        ):
            header = stripped[1:-1].strip()
            in_match = any(
                header == p or header.startswith(p + ".") for p in prefixes
            )
        if in_match:
            kept.append(line)
    result = "".join(kept).strip()
    return (result + "\n") if result else ""


def render_statusline_path(raw_toml: str, server_path: Path) -> str:
    """Rewrite statusline/server.py path inside config.toml to server_path."""
    rendered = re.sub(
        r'"[^"\n]*statusline/server\.py"',
        lambda _m: json.dumps(str(server_path)),
        raw_toml,
    )
    tomllib.loads(rendered)
    return rendered


def render_hooks_json(raw_json: str, target_hooks_dir: Path) -> str:
    """Rewrite every hook command script path to target_hooks_dir/<script>.py."""
    data = json.loads(raw_json)
    hooks_map = data.get("hooks")
    if isinstance(hooks_map, dict):
        for entries in hooks_map.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                for hook in entry.get("hooks", []):
                    if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                        hook["command"] = re.sub(
                            r"(\S+/hooks/)([A-Za-z0-9._-]+\.py)\b",
                            lambda m: str(target_hooks_dir / m.group(2)),
                            hook["command"],
                        )
    return json.dumps(data, indent=2) + "\n"


def ensure_project_trusted(user_codex: Path, project_realpath: str) -> None:
    user_codex.mkdir(parents=True, exist_ok=True)
    cfg_path = user_codex / "config.toml"
    header = f"[projects.{_toml_quote(project_realpath)}]"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""

    lines = existing.splitlines(keepends=True)
    out: list[str] = []
    found_section = False
    in_target = False
    wrote_trust = False

    for line in lines:
        stripped = line.strip()
        if (
            stripped.startswith("[")
            and not stripped.startswith("[[")
            and stripped.endswith("]")
        ):
            if in_target and not wrote_trust:
                out.append('trust_level = "trusted"\n')
                wrote_trust = True
            if stripped == header:
                found_section = True
                in_target = True
                wrote_trust = False
                out.append(line)
                continue
            in_target = False

        if in_target and re.match(r"^trust_level\s*=", stripped):
            out.append('trust_level = "trusted"\n')
            wrote_trust = True
            continue
        out.append(line)

    if in_target and not wrote_trust:
        out.append('trust_level = "trusted"\n')
    if not found_section:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        if out and out[-1].strip():
            out.append("\n")
        out.append(f'{header}\ntrust_level = "trusted"\n')

    new_text = "".join(out)
    tomllib.loads(new_text)
    tmp_path = cfg_path.with_suffix(".toml.tmp")
    tmp_path.write_text(new_text, encoding="utf-8")
    os.replace(tmp_path, cfg_path)


def read_trust_status(user_codex: Path, project_realpath: str) -> str:
    cfg_path = user_codex / "config.toml"
    if not cfg_path.exists():
        return "not set"
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return "unreadable config.toml"
    projects = data.get("projects")
    if isinstance(projects, dict):
        entry = projects.get(project_realpath)
        if isinstance(entry, dict) and isinstance(entry.get("trust_level"), str):
            return entry["trust_level"]
    return "not set"


def replace_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink() or link_path.is_file():
        link_path.unlink()
    elif link_path.is_dir():
        shutil.rmtree(link_path)
    os.symlink(str(target), str(link_path))


def attach_bundle_to_target(
    bundle: Path,
    target_dir: Path,
    *,
    profile: str = "auto",
    trust: bool = False,
    force: bool = False,
    user_codex: Path | None = None,
) -> int:
    user_codex_dir = user_codex or get_user_codex_dir()
    target = Path(os.path.realpath(target_dir))

    if not target.is_dir():
        print(f"Error: target directory does not exist: {target}", file=sys.stderr)
        return 1

    resolved_profile = resolve_profile(profile, target)
    profile_src = bundle / "profiles" / f"{resolved_profile}.config.toml"
    if not profile_src.is_file() and resolved_profile == "contribution":
        fallback = bundle / "profiles" / "default.config.toml"
        if fallback.is_file():
            profile_src = fallback
            resolved_profile = "default"
    if not profile_src.is_file():
        print(f"Error: profile template missing: {profile_src}", file=sys.stderr)
        return 1

    dot_codex = target / ".codex"
    marker = dot_codex / MARKER_NAME

    if dot_codex.exists() or dot_codex.is_symlink():
        if not marker.is_file():
            if not force:
                print(
                    f"Refusing: {dot_codex} exists and is not managed by codex-harness "
                    f"(missing {MARKER_NAME}). Pass --force to overwrite.",
                    file=sys.stderr,
                )
                return 1
            if dot_codex.is_symlink() or dot_codex.is_file():
                dot_codex.unlink()

    dot_codex.mkdir(parents=True, exist_ok=True)
    shutil.copy2(profile_src, dot_codex / "config.toml")

    for link_name, rel_target in (
        ("hooks.json", bundle / "hooks" / "hooks.json"),
        ("rules", bundle / "rules"),
        ("skills", bundle / "skills"),
        ("agents", bundle / "agents"),
    ):
        if rel_target.exists():
            replace_symlink(dot_codex / link_name, rel_target)

    meta = {
        "managed_by": "codex-harness",
        "harness": bundle.name,
        "profile": resolved_profile,
        "attached_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "bundle": str(bundle),
        "project_realpath": str(target),
    }
    marker.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    exclude_path = find_git_exclude(target)
    if exclude_path is not None:
        add_git_exclude(exclude_path)
        exclude_msg = f"updated {exclude_path}"
    else:
        exclude_msg = "skipped (not a git repo)"

    print(f"Attached codex-harness to {target}")
    print(f"  harness:     {bundle}")
    print(f"  profile:     {resolved_profile}")
    print(f"  config:      {dot_codex / 'config.toml'}")
    print(f"  git exclude: {exclude_msg}")

    if trust:
        ensure_project_trusted(user_codex_dir, str(target))
        print(f"  trust:       trusted in {user_codex_dir / 'config.toml'}")
    else:
        print(
            "Note: Codex will prompt to Trust this project on first launch "
            "(or re-run with --trust)."
        )
    return 0


def cmd_attach(args: argparse.Namespace) -> int:
    try:
        bundle = resolve_harness_bundle(getattr(args, "harness", None))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return attach_bundle_to_target(
        bundle,
        Path(args.dir or "."),
        profile=args.profile,
        trust=args.trust,
        force=args.force,
    )


def cmd_detach(args: argparse.Namespace) -> int:
    target = Path(os.path.realpath(args.dir or "."))
    if not target.is_dir():
        print(f"Error: target directory does not exist: {target}", file=sys.stderr)
        return 1

    dot_codex = target / ".codex"
    marker = dot_codex / MARKER_NAME

    if dot_codex.exists() or dot_codex.is_symlink():
        if not marker.is_file():
            print(
                f"Refusing: {dot_codex} is not managed by codex-harness "
                f"(missing {MARKER_NAME}).",
                file=sys.stderr,
            )
            return 1
        if dot_codex.is_symlink():
            dot_codex.unlink()
        else:
            shutil.rmtree(dot_codex)
        removed_dir = True
    else:
        removed_dir = False

    exclude_path = find_git_exclude(target)
    removed_exclude = remove_git_exclude(exclude_path) if exclude_path else False

    if not removed_dir and not removed_exclude:
        print(f"Not attached: {target}")
        return 0

    print(f"Detached codex-harness from {target}")
    if removed_dir:
        print(f"  removed:     {dot_codex}")
    if exclude_path is not None:
        state = (
            f"cleaned {exclude_path}"
            if removed_exclude
            else f"no block in {exclude_path}"
        )
        print(f"  git exclude: {state}")
    return 0


def check_user_codex_cleanliness(user_codex: Path) -> tuple[bool, list[str]]:
    found: list[str] = []
    if not user_codex.is_dir():
        return True, []
    for item in USER_CREATED_CONFIG_ITEMS:
        p = user_codex / item
        if p.exists() or p.is_symlink():
            found.append(item)
    skills_dir = user_codex / "skills"
    if skills_dir.is_dir():
        extra_skills = [n for n in os.listdir(skills_dir) if n != ".system"]
        if extra_skills:
            found.append(f"skills/* ({len(extra_skills)} entries)")
    return (len(found) == 0), found


def cmd_status(args: argparse.Namespace) -> int:
    user_codex = get_user_codex_dir()
    target = Path(os.path.realpath(args.dir or "."))
    dot_codex = target / ".codex"
    marker = dot_codex / MARKER_NAME

    if marker.is_file():
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        harness_info = f", bundle={meta['bundle']}" if meta.get("bundle") else ""
        attached_str = (
            f"attached (profile={meta.get('profile', 'unknown')}, "
            f"attached_at={meta.get('attached_at', 'unknown')}{harness_info})"
        )
    elif dot_codex.exists() or dot_codex.is_symlink():
        attached_str = f"unmanaged ({dot_codex} exists without {MARKER_NAME})"
    else:
        attached_str = "not attached"

    exclude_path = find_git_exclude(target)
    if exclude_path is None:
        exclude_str = "not a git repo"
    elif has_git_exclude(exclude_path):
        exclude_str = f"configured ({exclude_path})"
    else:
        exclude_str = f"missing ({exclude_path})"

    trust_str = read_trust_status(user_codex, str(target))
    is_clean, dirty_items = check_user_codex_cleanliness(user_codex)
    clean_str = (
        "clean (default)"
        if is_clean
        else f"non-default items: {', '.join(dirty_items)}"
    )

    print(f"project:     {target}")
    print(f"attached:    {attached_str}")
    print(f"git exclude: {exclude_str}")
    print(f"trust:       {trust_str} ({user_codex / 'config.toml'})")
    print(f"user codex:  {clean_str}")
    return 0


def prepare_runtime_home(bundle: Path, user_codex: Path) -> Path:
    rt = bundle / "runtime-home"
    rt.mkdir(parents=True, exist_ok=True)

    auth_src = user_codex / "auth.json"
    auth_dst = rt / "auth.json"
    if auth_src.exists() and not auth_dst.exists():
        replace_symlink(auth_dst, auth_src)

    if (bundle / "agents").is_dir():
        replace_symlink(rt / "agents", bundle / "agents")
    if (bundle / "rules").is_dir():
        replace_symlink(rt / "rules", bundle / "rules")

    hooks_src = bundle / "hooks" / "hooks.json"
    if hooks_src.is_file():
        rt_hooks = rt / "hooks.json"
        if rt_hooks.is_symlink():
            rt_hooks.unlink()
        rendered_hooks = render_hooks_json(
            hooks_src.read_text(encoding="utf-8"),
            bundle / "hooks",
        )
        rt_hooks.write_text(rendered_hooks, encoding="utf-8")

    rt_skills = rt / "skills"
    if rt_skills.is_symlink():
        rt_skills.unlink()
    rt_skills.mkdir(parents=True, exist_ok=True)
    bundle_skills = bundle / "skills"
    if bundle_skills.is_dir():
        for entry in sorted(bundle_skills.iterdir()):
            dst = rt_skills / entry.name
            if dst.is_symlink() or dst.exists():
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            os.symlink(str(entry), str(dst))
    sys_skills = user_codex / "skills" / ".system"
    if sys_skills.is_dir():
        replace_symlink(rt_skills / ".system", sys_skills)

    up = bundle / "user-promote"
    if (up / "AGENTS.md").is_file():
        shutil.copy2(up / "AGENTS.md", rt / "AGENTS.md")
    if (up / "contribution.config.toml").is_file():
        shutil.copy2(
            up / "contribution.config.toml", rt / "contribution.config.toml"
        )

    base_cfg = (up / "config.toml").read_text(encoding="utf-8")
    sl_path = bundle / "statusline" / "server.py"
    rendered = (
        render_statusline_path(base_cfg, sl_path) if sl_path.is_file() else base_cfg
    )
    rt_cfg = rt / "config.toml"
    preserved = ""
    if rt_cfg.is_file():
        preserved = _extract_table_sections(
            rt_cfg.read_text(encoding="utf-8"), ("projects", "hooks.state")
        )
    if preserved:
        rendered = rendered.rstrip() + "\n\n" + preserved
    tomllib.loads(rendered)
    rt_cfg.write_text(rendered, encoding="utf-8")
    return rt


def cmd_run(args: argparse.Namespace) -> int:
    try:
        bundle = resolve_harness_bundle(getattr(args, "harness", None))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    user_codex = get_user_codex_dir()
    cwd = Path(os.path.realpath(os.getcwd()))
    profile = resolve_profile(args.profile, cwd)

    rt = prepare_runtime_home(bundle, user_codex)
    codex_bin = shutil.which("codex") or "/opt/homebrew/bin/codex"
    extra = list(args.codex_args)
    if extra and extra[0] == "--":
        extra = extra[1:]

    cmd = [codex_bin]
    if profile == "contribution":
        cmd.extend(["-p", "contribution"])
    cmd.extend(extra)

    env = os.environ.copy()
    env["CODEX_HOME"] = str(rt)
    env["CODEX_HARNESS_HOME"] = str(bundle)
    env["CODEX_HARNESS_STATE_DIR"] = str(bundle)

    if args.dry_run:
        print(f"CODEX_HOME={rt}")
        print(f"harness={bundle}")
        print(f"profile={profile}")
        print(f"command={' '.join(cmd)}")
        return 0

    os.execvpe(cmd[0], cmd, env)
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    try:
        bundle = resolve_harness_bundle(getattr(args, "harness", None))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    user_codex = get_user_codex_dir()
    dry = args.dry_run
    prefix = "[dry-run] " if dry else ""

    up = bundle / "user-promote"
    required = [
        up / "config.toml",
        up / "AGENTS.md",
        bundle / "rules" / "default.rules",
        bundle / "hooks" / "hooks.json",
    ]
    for req in required:
        if not req.is_file():
            print(f"Error: missing bundle asset: {req}", file=sys.stderr)
            return 1

    existing_projects = ""
    user_cfg_path = user_codex / "config.toml"
    if user_cfg_path.is_file():
        existing_projects = _extract_table_sections(
            user_cfg_path.read_text(encoding="utf-8"), ("projects",)
        )

    raw_cfg = (up / "config.toml").read_text(encoding="utf-8")
    has_statusline = (bundle / "statusline" / "server.py").is_file()
    rendered_cfg = (
        render_statusline_path(raw_cfg, user_codex / "statusline" / "server.py")
        if has_statusline
        else raw_cfg
    )
    if existing_projects:
        rendered_cfg = rendered_cfg.rstrip() + "\n\n" + existing_projects
    tomllib.loads(rendered_cfg)

    rendered_hooks = render_hooks_json(
        (bundle / "hooks" / "hooks.json").read_text(encoding="utf-8"),
        user_codex / "hooks",
    )
    json.loads(rendered_hooks)

    if not dry:
        subdirs = ["", "rules", "agents", "hooks", "skills"]
        if has_statusline:
            subdirs.append("statusline")
        for sub in subdirs:
            (user_codex / sub).mkdir(parents=True, exist_ok=True)

    print(f"{prefix}write   {user_codex / 'config.toml'}")
    if not dry:
        (user_codex / "config.toml").write_text(rendered_cfg, encoding="utf-8")

    for name in ("contribution.config.toml", "AGENTS.md"):
        src_up = up / name
        if src_up.is_file():
            print(f"{prefix}copy    {src_up} -> {user_codex / name}")
            if not dry:
                shutil.copy2(src_up, user_codex / name)

    print(
        f"{prefix}copy    {bundle / 'rules' / 'default.rules'} -> "
        f"{user_codex / 'rules' / 'default.rules'}"
    )
    if not dry:
        shutil.copy2(
            bundle / "rules" / "default.rules",
            user_codex / "rules" / "default.rules",
        )

    if has_statusline:
        print(
            f"{prefix}copy    {bundle / 'statusline' / 'server.py'} -> "
            f"{user_codex / 'statusline' / 'server.py'} (0755)"
        )
        if not dry:
            dst_sl = user_codex / "statusline" / "server.py"
            shutil.copy2(bundle / "statusline" / "server.py", dst_sl)
            os.chmod(dst_sl, 0o755)

    agents_dir = bundle / "agents"
    if agents_dir.is_dir():
        for agent_file in sorted(agents_dir.glob("*.toml")):
            dst = user_codex / "agents" / agent_file.name
            print(f"{prefix}copy    {agent_file} -> {dst}")
            if not dry:
                shutil.copy2(agent_file, dst)

    hooks_dir = bundle / "hooks"
    if hooks_dir.is_dir():
        for hook_file in sorted(hooks_dir.glob("*.py")):
            dst = user_codex / "hooks" / hook_file.name
            print(f"{prefix}copy    {hook_file} -> {dst} (0755)")
            if not dry:
                shutil.copy2(hook_file, dst)
                os.chmod(dst, 0o755)

    print(f"{prefix}write   {user_codex / 'hooks.json'}")
    if not dry:
        (user_codex / "hooks.json").write_text(rendered_hooks, encoding="utf-8")

    flag_src = bundle / ".caveman-active"
    if flag_src.is_file():
        flag_dst = user_codex / ".caveman-active"
        print(f"{prefix}write   {flag_dst} (0600)")
        if not dry:
            flag_dst.write_text(
                flag_src.read_text(encoding="utf-8"), encoding="utf-8"
            )
            os.chmod(flag_dst, 0o600)

    bundle_skills = bundle / "skills"
    skill_count = 0
    if bundle_skills.is_dir():
        for entry in sorted(bundle_skills.iterdir()):
            if entry.name == ".system":
                continue
            target_link = os.readlink(entry) if entry.is_symlink() else str(entry)
            dst = user_codex / "skills" / entry.name
            print(f"{prefix}symlink {dst} -> {target_link}")
            skill_count += 1
            if not dry:
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()
                elif dst.is_dir():
                    shutil.rmtree(dst)
                os.symlink(target_link, str(dst))

    statusline_note = "statusline, " if has_statusline else ""
    print(
        f"{prefix}Summary: promoted config, rules, {statusline_note}agents, hooks, and "
        f"{skill_count} skills to {user_codex} (preserved {user_codex / 'skills' / '.system'})."
    )
    return 0


def _print_create_summary(
    *,
    output_dir: Path,
    vendor: str,
    project_dir: Path | None,
    include_user: tuple[str, ...],
    manifest: dict[str, Any],
    dry_run: bool,
    harness_ref: str,
) -> None:
    prefix = "[dry-run] " if dry_run else ""
    counts = manifest.get("counts", {})
    mode_desc = (
        "user-only"
        if project_dir is None
        else (
            f"project ({project_dir}) + user ({', '.join(include_user)})"
            if include_user
            else f"project-only ({project_dir})"
        )
    )
    print(f"{prefix}Created Codex 0.174.0 harness: {output_dir}")
    print(f"  vendor: {vendor}")
    print(f"  scope:  {mode_desc}")
    print("")
    print("  Component     Count")
    print("  ------------  -----")
    for label, key in (
        ("instructions", "instructions"),
        ("skills", "skills"),
        ("agents", "agents"),
        ("rules", "rules"),
        ("bash_guards", "bash_guards"),
        ("hooks", "hooks"),
        ("mcp_servers", "mcp_servers"),
        ("unmapped", "unmapped"),
    ):
        print(f"  {label:<12}  {counts.get(key, 0):>5}")

    unmapped = manifest.get("unmapped") or []
    if unmapped:
        print("")
        print("  Unmapped items:")
        for item in unmapped:
            print(
                f"    - [{item['vendor']}/{item['scope']}/{item['category']}] "
                f"{item['item']}: {item['reason']}"
            )

    print("")
    print(f"Next: codex-harness attach <target-repo> --harness {harness_ref}")
    print(f"  or: codex-harness run --harness {harness_ref}")


def cmd_create(args: argparse.Namespace) -> int:
    project_dir: Path | None = None
    if args.from_dir:
        project_dir = Path(args.from_dir).expanduser().resolve()
        if not project_dir.is_dir():
            print(
                f"Error: --from directory does not exist: {project_dir}",
                file=sys.stderr,
            )
            return 1

    try:
        include_user = parse_include_user_arg(
            args.include_user, has_project=(project_dir is not None)
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.output:
        output_dir = Path(args.output).expanduser().resolve()
        harness_ref = str(output_dir)
    elif args.name:
        if "/" in args.name or "\\" in args.name or args.name in {".", ".."}:
            print(
                f"Error: invalid harness --name: {args.name!r}",
                file=sys.stderr,
            )
            return 2
        output_dir = get_harnesses_dir() / args.name
        harness_ref = args.name
    else:
        slug = compute_auto_slug(args.vendor, project_dir, include_user)
        output_dir = get_harnesses_dir() / slug
        harness_ref = slug

    home = Path.home()
    claude_home = (
        Path(args.claude_home).expanduser()
        if args.claude_home
        else home / ".claude"
    )
    gemini_home = (
        Path(args.gemini_home).expanduser()
        if args.gemini_home
        else home / ".gemini"
    )
    agents_home = (
        Path(args.agents_home).expanduser()
        if args.agents_home
        else home / ".agents"
    )

    req = ExtractRequest(
        vendor=args.vendor,
        project_dir=project_dir,
        include_user=include_user,
        claude_home=claude_home,
        gemini_home=gemini_home,
        agents_home=agents_home,
    )

    spec = extract_harness(req)
    emit_res = emit_harness(
        spec,
        output_dir,
        vendor=args.vendor,
        project_dir=project_dir,
        include_user=include_user,
        bundle_root=get_bundle_dir(),
        dry_run=args.dry_run,
    )

    _print_create_summary(
        output_dir=output_dir,
        vendor=args.vendor,
        project_dir=project_dir,
        include_user=include_user,
        manifest=emit_res.manifest,
        dry_run=args.dry_run,
        harness_ref=harness_ref,
    )

    if args.attach:
        attach_target = Path(args.attach).expanduser()
        if args.dry_run:
            print(f"\n[dry-run] would attach {output_dir} to {attach_target}")
        else:
            print("")
            return attach_bundle_to_target(
                output_dir,
                attach_target,
                profile="auto",
                trust=args.trust,
                force=False,
            )
    return 0


def _summarize_bundle(bundle: Path, display_name: str) -> dict[str, Any]:
    manifest_path = bundle / "manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("name", display_name)
                data["path"] = str(bundle)
                return data
        except (OSError, ValueError):
            pass

    skills_dir = bundle / "skills"
    skills = (
        sorted(e.name for e in skills_dir.iterdir() if e.name != ".system")
        if skills_dir.is_dir()
        else []
    )
    agents_dir = bundle / "agents"
    agents = (
        sorted(p.stem for p in agents_dir.glob("*.toml"))
        if agents_dir.is_dir()
        else []
    )
    mcp_servers: list[str] = []
    default_cfg = bundle / "profiles" / "default.config.toml"
    if default_cfg.is_file():
        try:
            parsed = tomllib.loads(default_cfg.read_text(encoding="utf-8"))
            if isinstance(parsed.get("mcp_servers"), dict):
                mcp_servers = sorted(parsed["mcp_servers"].keys())
        except (OSError, tomllib.TOMLDecodeError):
            pass

    return {
        "name": display_name,
        "vendor": "built-in",
        "project_dir": None,
        "include_user": list(HARNESS_PARTS),
        "use_custom_statusline": (bundle / "statusline" / "server.py").is_file(),
        "counts": {
            "skills": len(skills),
            "agents": len(agents),
            "mcp_servers": len(mcp_servers),
            "unmapped": 0,
        },
        "skills": skills,
        "agents": agents,
        "mcp_servers": mcp_servers,
        "unmapped": [],
        "path": str(bundle),
    }


def cmd_list(_args: argparse.Namespace) -> int:
    rows: list[dict[str, Any]] = [_summarize_bundle(get_bundle_dir(), "default")]
    harnesses_dir = get_harnesses_dir()
    if harnesses_dir.is_dir():
        for entry in sorted(harnesses_dir.iterdir()):
            if not entry.is_dir():
                continue
            if (entry / "manifest.json").is_file() or (
                entry / "profiles" / "default.config.toml"
            ).is_file():
                rows.append(_summarize_bundle(entry, entry.name))

    print(
        f"{'NAME':<28} {'VENDOR':<9} {'SKILLS':>6} {'AGENTS':>6} {'MCPS':>5}  PATH"
    )
    print(f"{'-' * 28} {'-' * 9} {'-' * 6} {'-' * 6} {'-' * 5}  {'-' * 30}")
    for row in rows:
        counts = row.get("counts", {})
        print(
            f"{str(row.get('name', '')):<28} "
            f"{str(row.get('vendor', '-')):<9} "
            f"{counts.get('skills', 0):>6} "
            f"{counts.get('agents', 0):>6} "
            f"{counts.get('mcp_servers', 0):>5}  "
            f"{row.get('path', '')}"
        )
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        bundle = resolve_harness_bundle(args.harness)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    info = _summarize_bundle(bundle, args.harness)
    print(f"name:        {info.get('name')}")
    print(f"path:        {bundle}")
    print(f"vendor:      {info.get('vendor', '-')}")
    if info.get("created_at"):
        print(f"created_at:  {info['created_at']}")
    print(f"project_dir: {info.get('project_dir') or '(user-only)'}")
    include_user = info.get("include_user") or []
    print(
        f"user_parts:  {', '.join(include_user) if include_user else '(none)'}"
    )
    print(f"statusline:  {'custom MCP' if info.get('use_custom_statusline') else 'built-in'}")
    if info.get("snapshot_digest"):
        print(f"digest:      {info['snapshot_digest']}")
    if info.get("snapshot_source") and info["snapshot_source"].get("snapshot_path"):
        print(f"snapshot:    {info['snapshot_source']['snapshot_path']}")

    counts = info.get("counts") or {}
    if counts:
        print("\nCounts:")
        for k, v in counts.items():
            print(f"  {k:<14} {v}")

    for label, key in (
        ("Skills", "skills"),
        ("Agents", "agents"),
        ("MCP servers", "mcp_servers"),
    ):
        items = info.get(key) or []
        if items:
            print(f"\n{label} ({len(items)}): {', '.join(items)}")

    unmapped = info.get("unmapped") or []
    if unmapped:
        print(f"\nUnmapped items ({len(unmapped)}):")
        for item in unmapped:
            print(
                f"  - [{item['vendor']}/{item['scope']}/{item['category']}] "
                f"{item['item']}: {item['reason']}"
            )
    else:
        print("\nUnmapped items: none")
    return 0


def _snapshot_auto_name(input_path: Path) -> str:
    name = input_path.name
    if name.endswith(".harness.json"):
        base = name[: -len(".harness.json")]
    elif name.endswith(".json"):
        base = name[: -len(".json")]
    else:
        base = input_path.stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
    return cleaned or "imported-harness"


def cmd_export(args: argparse.Namespace) -> int:
    project_dir: Path | None = None
    if args.from_dir:
        project_dir = Path(args.from_dir).expanduser().resolve()
        if not project_dir.is_dir():
            print(
                f"Error: --from directory does not exist: {project_dir}",
                file=sys.stderr,
            )
            return 1

    try:
        include_user = parse_include_user_arg(
            args.include_user, has_project=(project_dir is not None)
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    home = Path.home()
    req = ExtractRequest(
        vendor=args.vendor,
        project_dir=project_dir,
        include_user=include_user,
        claude_home=(
            Path(args.claude_home).expanduser()
            if args.claude_home
            else home / ".claude"
        ),
        gemini_home=(
            Path(args.gemini_home).expanduser()
            if args.gemini_home
            else home / ".gemini"
        ),
        agents_home=(
            Path(args.agents_home).expanduser()
            if args.agents_home
            else home / ".agents"
        ),
    )

    spec = extract_harness(req)
    output_path = Path(args.output).expanduser().resolve()
    payload = save_harness_file(
        spec,
        output_path,
        source_meta={
            "vendor": args.vendor,
            "project_dir": project_dir,
            "include_user": include_user,
        },
        embed_skills=args.embed_skills,
    )

    embedded_count = len(payload.get("embedded_skills") or {})
    spec_data = payload["spec"]
    print(f"Exported portable harness snapshot: {output_path}")
    print(f"  digest:          {payload['digest']}")
    print(f"  vendor:          {args.vendor}")
    print(f"  embedded_skills: {embedded_count} ({'enabled' if args.embed_skills else 'disabled'})")
    print(
        f"  counts:          instructions={len(spec_data['instructions'])}, "
        f"skills={len(spec_data['skills'])}, agents={len(spec_data['agents'])}, "
        f"rules={len(spec_data['rules'])}, bash_guards={len(spec_data['bash_guards'])}, "
        f"hooks={len(spec_data['hooks'])}, mcp={len(spec_data['mcp_servers'])}"
    )
    print(f"\nNext: codex-harness import {output_path}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    input_path = Path(args.file).expanduser().resolve()
    try:
        spec, meta, embedded_skills = load_harness_file(input_path)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.output:
        output_dir = Path(args.output).expanduser().resolve()
        harness_ref = str(output_dir)
    elif args.name:
        if "/" in args.name or "\\" in args.name or args.name in {".", ".."}:
            print(f"Error: invalid harness --name: {args.name!r}", file=sys.stderr)
            return 2
        output_dir = get_harnesses_dir() / args.name
        harness_ref = args.name
    else:
        slug = _snapshot_auto_name(input_path)
        output_dir = get_harnesses_dir() / slug
        harness_ref = slug

    project_dir = Path(meta["project_dir"]) if meta.get("project_dir") else None
    include_user = tuple(meta.get("include_user") or ())
    vendor = str(meta.get("vendor") or "both")

    try:
        emit_res = emit_harness(
            spec,
            output_dir,
            vendor=vendor,
            project_dir=project_dir,
            include_user=include_user,
            bundle_root=get_bundle_dir(),
            embedded_skills=embedded_skills,
            snapshot_digest=meta.get("digest"),
            snapshot_source=meta,
            dry_run=args.dry_run,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not meta.get("digest_verified"):
        print(
            f"Warning: snapshot digest mismatch in {input_path} "
            f"(stored={meta.get('digest')}, computed={meta.get('computed_digest')})",
            file=sys.stderr,
        )

    _print_create_summary(
        output_dir=output_dir,
        vendor=vendor,
        project_dir=project_dir,
        include_user=include_user,
        manifest=emit_res.manifest,
        dry_run=args.dry_run,
        harness_ref=harness_ref,
    )
    print(
        f"  snapshot_digest: {meta.get('digest', '')} "
        f"({'verified' if meta.get('digest_verified') else 'UNVERIFIED'})"
    )

    if args.attach:
        attach_target = Path(args.attach).expanduser()
        if args.dry_run:
            print(f"\n[dry-run] would attach {output_dir} to {attach_target}")
        else:
            print("")
            return attach_bundle_to_target(
                output_dir,
                attach_target,
                profile="auto",
                trust=args.trust,
                force=False,
            )
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    try:
        diff = diff_harness_files(
            Path(args.file_a).expanduser(),
            Path(args.file_b).expanduser(),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(diff, indent=2, sort_keys=True))
    else:
        print(format_diff_report(diff))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-harness",
        description="Create and manage OpenAI Codex CLI 0.174.0 harness bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # create
    p_create = sub.add_parser(
        "create",
        help="Dynamically extract a Codex 0.174.0 harness from Claude Code and/or AGY",
    )
    p_create.add_argument(
        "--vendor",
        required=True,
        choices=("claude", "agy", "both"),
        help="Source vendor to extract from",
    )
    p_create.add_argument(
        "--from",
        dest="from_dir",
        default=None,
        help="Project directory to extract project-level harness from (omit for user-only)",
    )
    p_create.add_argument(
        "--include-user",
        nargs="?",
        const="all",
        default=None,
        metavar="PARTS",
        help=(
            "Include user-level config alongside --from: bare flag or 'all', "
            f"or comma-separated subset of ({','.join(HARNESS_PARTS)})"
        ),
    )
    out_group = p_create.add_mutually_exclusive_group()
    out_group.add_argument(
        "--name",
        default=None,
        help="Saved harness name under <repo>/harnesses/<name>",
    )
    out_group.add_argument(
        "--output",
        default=None,
        help="Explicit output directory for the generated harness bundle",
    )
    p_create.add_argument(
        "--attach",
        default=None,
        metavar="TARGET_REPO",
        help="Immediately attach the created harness to TARGET_REPO",
    )
    p_create.add_argument(
        "--trust",
        action="store_true",
        help="When used with --attach, trust TARGET_REPO in ~/.codex/config.toml",
    )
    p_create.add_argument("--claude-home", default=None, help="Override ~/.claude path")
    p_create.add_argument("--gemini-home", default=None, help="Override ~/.gemini path")
    p_create.add_argument("--agents-home", default=None, help="Override ~/.agents path")
    p_create.add_argument(
        "--dry-run",
        action="store_true",
        help="Extract and validate without writing any files",
    )
    p_create.set_defaults(func=cmd_create)

    # export
    p_export = sub.add_parser(
        "export",
        help="Export a portable, versionable single-file .harness.json snapshot",
    )
    p_export.add_argument(
        "--vendor",
        required=True,
        choices=("claude", "agy", "both"),
        help="Source vendor to extract from",
    )
    p_export.add_argument(
        "--from",
        dest="from_dir",
        default=None,
        help="Project directory to extract project-level harness from (omit for user-only)",
    )
    p_export.add_argument(
        "--include-user",
        nargs="?",
        const="all",
        default=None,
        metavar="PARTS",
        help=(
            "Include user-level config alongside --from: bare flag or 'all', "
            f"or comma-separated subset of ({','.join(HARNESS_PARTS)})"
        ),
    )
    p_export.add_argument(
        "--output",
        required=True,
        help="Destination .harness.json file path",
    )
    p_export.add_argument(
        "--embed-skills",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Embed text files of skills into snapshot for self-contained versioning (default: on)",
    )
    p_export.add_argument("--claude-home", default=None, help="Override ~/.claude path")
    p_export.add_argument("--gemini-home", default=None, help="Override ~/.gemini path")
    p_export.add_argument("--agents-home", default=None, help="Override ~/.agents path")
    p_export.set_defaults(func=cmd_export)

    # import
    p_import = sub.add_parser(
        "import",
        help="Import a .harness.json snapshot and emit a Codex 0.174.0 harness bundle",
    )
    p_import.add_argument("file", help="Path to .harness.json snapshot file")
    imp_out_group = p_import.add_mutually_exclusive_group()
    imp_out_group.add_argument(
        "--name",
        default=None,
        help="Saved harness name under <repo>/harnesses/<name>",
    )
    imp_out_group.add_argument(
        "--output",
        default=None,
        help="Explicit output directory for the emitted Codex harness bundle",
    )
    p_import.add_argument(
        "--attach",
        default=None,
        metavar="TARGET_REPO",
        help="Immediately attach the imported harness to TARGET_REPO",
    )
    p_import.add_argument(
        "--trust",
        action="store_true",
        help="When used with --attach, trust TARGET_REPO in ~/.codex/config.toml",
    )
    p_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate snapshot and print plan without writing any files",
    )
    p_import.set_defaults(func=cmd_import)

    # diff
    p_diff = sub.add_parser(
        "diff",
        help="Diff two .harness.json snapshots for benchmark regression tracking",
    )
    p_diff.add_argument("file_a", help="Baseline .harness.json file")
    p_diff.add_argument("file_b", help="Candidate .harness.json file")
    p_diff.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output machine-readable JSON diff",
    )
    p_diff.set_defaults(func=cmd_diff)

    # list
    p_list = sub.add_parser(
        "list",
        help="List built-in default harness and saved harnesses under harnesses/",
    )
    p_list.set_defaults(func=cmd_list)

    # inspect
    p_inspect = sub.add_parser(
        "inspect",
        help="Show manifest details and unmapped items for a harness",
    )
    p_inspect.add_argument(
        "harness",
        help="Harness name ('default', saved name under harnesses/) or directory path",
    )
    p_inspect.set_defaults(func=cmd_inspect)

    # attach
    p_attach = sub.add_parser(
        "attach", help="Attach harness .codex/ config to a project directory"
    )
    p_attach.add_argument(
        "dir", nargs="?", default=".", help="Project directory (default: .)"
    )
    p_attach.add_argument(
        "--harness",
        default=None,
        help="Harness name (under harnesses/) or path (default: root bundle)",
    )
    p_attach.add_argument(
        "--profile",
        choices=("auto", "default", "contribution"),
        default="auto",
        help="Profile to install (default: auto)",
    )
    p_attach.add_argument(
        "--trust",
        action="store_true",
        help="Add project realpath as trusted in ~/.codex/config.toml",
    )
    p_attach.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing unmanaged .codex/ directory",
    )
    p_attach.set_defaults(func=cmd_attach)

    # detach
    p_detach = sub.add_parser(
        "detach", help="Detach harness .codex/ config from a project directory"
    )
    p_detach.add_argument(
        "dir", nargs="?", default=".", help="Project directory (default: .)"
    )
    p_detach.set_defaults(func=cmd_detach)

    # status
    p_status = sub.add_parser(
        "status", help="Inspect harness status for a project directory"
    )
    p_status.add_argument(
        "dir", nargs="?", default=".", help="Project directory (default: .)"
    )
    p_status.set_defaults(func=cmd_status)

    # run
    p_run = sub.add_parser(
        "run",
        help="Launch codex with isolated harness CODEX_HOME (includes custom MCP statusline)",
    )
    p_run.add_argument(
        "--harness",
        default=None,
        help="Harness name (under harnesses/) or path (default: root bundle)",
    )
    p_run.add_argument(
        "--profile",
        choices=("auto", "default", "contribution"),
        default="auto",
        help="Profile to run (default: auto)",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Prepare runtime-home and print launch command without executing codex",
    )
    p_run.add_argument(
        "codex_args", nargs=argparse.REMAINDER, help="Arguments passed to codex"
    )
    p_run.set_defaults(func=cmd_run)

    # promote
    p_promote = sub.add_parser(
        "promote", help="Graduate harness bundle to user-level ~/.codex/"
    )
    p_promote.add_argument(
        "--harness",
        default=None,
        help="Harness name (under harnesses/) or path (default: root bundle)",
    )
    p_promote.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview all file/symlink actions without modifying ~/.codex/",
    )
    p_promote.set_defaults(func=cmd_promote)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
