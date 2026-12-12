"""Unified CLI for creating, inspecting, attaching, promoting, and snapshotting AGY harnesses."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from codex_harness.agy_emitter import emit_agy_harness
from codex_harness.extractors import extract_harness
from codex_harness.models import HARNESS_PARTS, ExtractRequest

DEFAULT_BUNDLE = Path(__file__).resolve().parent.parent
DEFAULT_USER_GEMINI = Path.home() / ".gemini"

MARKER_NAME = ".agy-harness-managed"
EXCLUDE_BEGIN = "# >>> agy-harness >>>"
EXCLUDE_END = "# <<< agy-harness <<<"
EXCLUDE_BLOCK = f"{EXCLUDE_BEGIN}\n.gemini/\n{EXCLUDE_END}\n"

# Protected user files in ~/.gemini that promote MUST NEVER modify or overwrite.
PROTECTED_USER_GEMINI_PATHS: frozenset[str] = frozenset(
    {
        ".env",
        "config/config.json",
        "config/import_manifest.json",
        "antigravity-cli/settings.json",
        "antigravity-cli/jetski_state.pbtxt",
        "policies/main.toml",
        "trustedFolders.json",
        "trusted_hooks.json",
        "oauth_creds.json",
        "google_accounts.json",
    }
)


def get_bundle_dir() -> Path:
    return Path(os.environ.get("AGY_HARNESS_HOME") or DEFAULT_BUNDLE)


def get_user_gemini_dir() -> Path:
    return Path(os.environ.get("AGY_HARNESS_USER_HOME") or DEFAULT_USER_GEMINI)


def get_harnesses_dir() -> Path:
    return get_bundle_dir() / "agy-harnesses"


def _list_saved_bundles() -> list[Path]:
    harnesses_dir = get_harnesses_dir()
    if not harnesses_dir.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(harnesses_dir.iterdir()):
        if not entry.is_dir():
            continue
        if (entry / "manifest.json").is_file() or (entry / "settings.json").is_file():
            found.append(entry)
    return found


def resolve_agy_harness_bundle(harness_arg: str | None) -> Path:
    """Resolve ``--harness`` name or path to an AGY harness bundle directory.

    When ``harness_arg`` is omitted, picks the most recently modified saved
    harness under ``<repo>/agy-harnesses/``.
    """
    harnesses_dir = get_harnesses_dir()
    if not harness_arg:
        saved = _list_saved_bundles()
        if not saved:
            raise FileNotFoundError(
                f"No saved AGY harnesses found under {harnesses_dir}. "
                "Create one first with: agy-harness create --vendor <claude|agy|both>"
            )
        latest = max(saved, key=lambda p: p.stat().st_mtime)
        return latest.resolve()

    named = harnesses_dir / harness_arg
    if named.is_dir():
        return named.resolve()
    explicit = Path(harness_arg).expanduser()
    if explicit.is_dir():
        return explicit.resolve()
    raise FileNotFoundError(
        f"AGY harness not found: {harness_arg!r} (checked {named} and {explicit})"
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


def replace_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink() or link_path.is_file():
        link_path.unlink()
    elif link_path.is_dir():
        shutil.rmtree(link_path)
    os.symlink(str(target), str(link_path))


def attach_agy_bundle_to_target(
    bundle: Path,
    target_dir: Path,
    *,
    force: bool = False,
) -> int:
    """Attach an emitted AGY harness bundle into ``<target_dir>/.gemini/``.

    Never modifies or shadows existing repo ``AGENTS.md``, ``GEMINI.md``, or
    ``CLAUDE.md`` files. Updates ``info/exclude`` idempotently so ``git status``
    remains completely clean in both main repos and git worktrees.
    """
    target = Path(os.path.realpath(target_dir))
    if not target.is_dir():
        print(f"Error: target directory does not exist: {target}", file=sys.stderr)
        return 1

    settings_src = bundle / "settings.json"
    if not settings_src.is_file():
        print(f"Error: AGY bundle missing settings.json: {settings_src}", file=sys.stderr)
        return 1

    dot_gemini = target / ".gemini"
    marker = dot_gemini / MARKER_NAME

    if dot_gemini.exists() or dot_gemini.is_symlink():
        if not marker.is_file():
            if not force:
                print(
                    f"Refusing: {dot_gemini} exists and is not managed by agy-harness "
                    f"(missing {MARKER_NAME}). Pass --force to overwrite.",
                    file=sys.stderr,
                )
                return 1
            if dot_gemini.is_symlink() or dot_gemini.is_file():
                dot_gemini.unlink()

    dot_gemini.mkdir(parents=True, exist_ok=True)
    shutil.copy2(settings_src, dot_gemini / "settings.json")

    mcp_src = bundle / "mcp_config.json"
    if mcp_src.is_file():
        shutil.copy2(mcp_src, dot_gemini / "mcp_config.json")

    for sub_name in ("rules", "skills", "agents", "policies", "hooks"):
        sub_target = bundle / sub_name
        if sub_target.exists():
            replace_symlink(dot_gemini / sub_name, sub_target)

    meta = {
        "managed_by": "agy-harness",
        "target": "agy",
        "harness": bundle.name,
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

    print(f"Attached agy-harness to {target}")
    print(f"  harness:     {bundle}")
    print(f"  settings:    {dot_gemini / 'settings.json'}")
    print(f"  git exclude: {exclude_msg}")
    return 0


def cmd_attach(args: argparse.Namespace) -> int:
    try:
        bundle = resolve_agy_harness_bundle(getattr(args, "harness", None))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return attach_agy_bundle_to_target(
        bundle,
        Path(args.dir or "."),
        force=args.force,
    )


def cmd_detach(args: argparse.Namespace) -> int:
    target = Path(os.path.realpath(args.dir or "."))
    if not target.is_dir():
        print(f"Error: target directory does not exist: {target}", file=sys.stderr)
        return 1

    dot_gemini = target / ".gemini"
    marker = dot_gemini / MARKER_NAME

    if dot_gemini.exists() or dot_gemini.is_symlink():
        if not marker.is_file():
            print(
                f"Refusing: {dot_gemini} is not managed by agy-harness "
                f"(missing {MARKER_NAME}).",
                file=sys.stderr,
            )
            return 1
        if dot_gemini.is_symlink():
            dot_gemini.unlink()
        else:
            shutil.rmtree(dot_gemini)
        removed_dir = True
    else:
        removed_dir = False

    exclude_path = find_git_exclude(target)
    removed_exclude = remove_git_exclude(exclude_path) if exclude_path else False

    if not removed_dir and not removed_exclude:
        print(f"Not attached: {target}")
        return 0

    print(f"Detached agy-harness from {target}")
    if removed_dir:
        print(f"  removed:     {dot_gemini}")
    if exclude_path is not None:
        state = (
            f"cleaned {exclude_path}"
            if removed_exclude
            else f"no block in {exclude_path}"
        )
        print(f"  git exclude: {state}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    user_gemini = get_user_gemini_dir()
    target = Path(os.path.realpath(args.dir or "."))
    dot_gemini = target / ".gemini"
    marker = dot_gemini / MARKER_NAME

    if marker.is_file():
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        harness_name = meta.get("harness", "unknown")
        bundle_info = f", bundle={meta['bundle']}" if meta.get("bundle") else ""
        attached_str = (
            f"attached (harness={harness_name}, "
            f"attached_at={meta.get('attached_at', 'unknown')}{bundle_info})"
        )
    elif dot_gemini.exists() or dot_gemini.is_symlink():
        attached_str = f"unmanaged ({dot_gemini} exists without {MARKER_NAME})"
    else:
        attached_str = "not attached"

    exclude_path = find_git_exclude(target)
    if exclude_path is None:
        exclude_str = "not a git repo"
    elif has_git_exclude(exclude_path):
        exclude_str = f"configured ({exclude_path})"
    else:
        exclude_str = f"missing ({exclude_path})"

    print(f"project:     {target}")
    print(f"attached:    {attached_str}")
    print(f"git exclude: {exclude_str}")
    print(f"user gemini: {user_gemini}")
    return 0


def _assert_not_protected(user_gemini: Path, dest: Path) -> None:
    rel = dest.resolve().relative_to(user_gemini.resolve()).as_posix()
    if rel in PROTECTED_USER_GEMINI_PATHS or dest.name == ".env":
        raise RuntimeError(f"Refusing to modify protected AGY file: {dest}")


def cmd_promote(args: argparse.Namespace) -> int:
    """Safely install rules, skills, agents, policies, and hooks into ``~/.gemini/``.

    Never touches ``.env``, ``policies/main.toml``, or AGY system-protected files
    (``config/config.json``, ``config/import_manifest.json``,
    ``antigravity-cli/settings.json``, ``antigravity-cli/jetski_state.pbtxt``).
    """
    try:
        bundle = resolve_agy_harness_bundle(getattr(args, "harness", None))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    user_gemini = get_user_gemini_dir()
    dry = args.dry_run
    prefix = "[dry-run] " if dry else ""

    if not dry:
        for sub in (
            "config/rules",
            "skills",
            "agents",
            "policies",
            "hooks",
        ):
            (user_gemini / sub).mkdir(parents=True, exist_ok=True)

    counts = {"rules": 0, "skills": 0, "agents": 0, "policies": 0, "hooks": 0}

    # 1. Always-on rules -> ~/.gemini/config/rules/harness-*.md
    rules_dir = bundle / "rules"
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            dst = user_gemini / "config" / "rules" / rule_file.name
            _assert_not_protected(user_gemini, dst)
            print(f"{prefix}copy    {rule_file} -> {dst}")
            counts["rules"] += 1
            if not dry:
                shutil.copy2(rule_file, dst)

    # 2. Skills -> ~/.gemini/skills/<name> (preserving .system; supporting both symlinks and materialized dirs)
    skills_dir = bundle / "skills"
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            if entry.name == ".system":
                continue
            dst = user_gemini / "skills" / entry.name
            _assert_not_protected(user_gemini, dst)
            if entry.is_symlink():
                target_link = os.readlink(entry)
                print(f"{prefix}symlink {dst} -> {target_link}")
                counts["skills"] += 1
                if not dry:
                    if dst.is_symlink() or dst.is_file():
                        dst.unlink()
                    elif dst.is_dir():
                        shutil.rmtree(dst)
                    os.symlink(target_link, str(dst))
            elif entry.is_dir():
                print(f"{prefix}copy    {entry} -> {dst}")
                counts["skills"] += 1
                if not dry:
                    if dst.is_symlink() or dst.is_file():
                        dst.unlink()
                    elif dst.is_dir():
                        shutil.rmtree(dst)
                    shutil.copytree(entry, dst)

    # 3. Agents -> ~/.gemini/agents/*.md
    agents_dir = bundle / "agents"
    if agents_dir.is_dir():
        for agent_file in sorted(agents_dir.glob("*.md")):
            dst = user_gemini / "agents" / agent_file.name
            _assert_not_protected(user_gemini, dst)
            print(f"{prefix}copy    {agent_file} -> {dst}")
            counts["agents"] += 1
            if not dry:
                shutil.copy2(agent_file, dst)

    # 4. Policy file -> ~/.gemini/policies/harness.toml (never clobbers main.toml)
    policy_src = bundle / "policies" / "harness.toml"
    if policy_src.is_file():
        dst = user_gemini / "policies" / "harness.toml"
        _assert_not_protected(user_gemini, dst)
        print(f"{prefix}copy    {policy_src} -> {dst}")
        counts["policies"] += 1
        if not dry:
            shutil.copy2(policy_src, dst)

    # 5. Hooks -> ~/.gemini/hooks/{*.py, hooks.json}
    hooks_dir = bundle / "hooks"
    if hooks_dir.is_dir():
        for hook_script in sorted(hooks_dir.glob("*.py")):
            dst = user_gemini / "hooks" / hook_script.name
            _assert_not_protected(user_gemini, dst)
            print(f"{prefix}copy    {hook_script} -> {dst} (0755)")
            counts["hooks"] += 1
            if not dry:
                shutil.copy2(hook_script, dst)
                try:
                    os.chmod(dst, 0o755)
                except OSError:
                    pass
        hooks_json_src = hooks_dir / "hooks.json"
        if hooks_json_src.is_file():
            dst = user_gemini / "hooks" / "hooks.json"
            _assert_not_protected(user_gemini, dst)
            print(f"{prefix}copy    {hooks_json_src} -> {dst}")
            if not dry:
                shutil.copy2(hooks_json_src, dst)

    print(
        f"{prefix}Summary: promoted {counts['rules']} rules, {counts['skills']} skills, "
        f"{counts['agents']} agents, {counts['policies']} policy files, and "
        f"{counts['hooks']} hook scripts to {user_gemini} "
        "(protected files & .env untouched)."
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
    heading: str = "Created AGY harness",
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
    print(f"{prefix}{heading}: {output_dir}")
    print(f"  vendor: {vendor}")
    print(f"  scope:  {mode_desc}")
    if manifest.get("snapshot_digest"):
        print(f"  digest: {manifest['snapshot_digest']}")
    print("")
    print("  Component     Count")
    print("  ------------  -----")
    for label, key in (
        ("rules", "rules"),
        ("skills", "skills"),
        ("agents", "agents"),
        ("policy_rules", "policy_rules"),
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
    print(f"Next: agy-harness attach <target-repo> --harness {harness_ref}")


def _resolve_homes(args: argparse.Namespace) -> tuple[Path, Path, Path]:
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
    return claude_home, gemini_home, agents_home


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
            print(f"Error: invalid harness --name: {args.name!r}", file=sys.stderr)
            return 2
        output_dir = get_harnesses_dir() / args.name
        harness_ref = args.name
    else:
        slug = compute_auto_slug(args.vendor, project_dir, include_user)
        output_dir = get_harnesses_dir() / slug
        harness_ref = slug

    claude_home, gemini_home, agents_home = _resolve_homes(args)
    req = ExtractRequest(
        vendor=args.vendor,
        project_dir=project_dir,
        include_user=include_user,
        claude_home=claude_home,
        gemini_home=gemini_home,
        agents_home=agents_home,
    )

    spec = extract_harness(req)
    emit_res = emit_agy_harness(
        spec,
        output_dir,
        source_meta={
            "vendor": args.vendor,
            "project_dir": str(project_dir) if project_dir is not None else None,
            "include_user": list(include_user),
        },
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
            return attach_agy_bundle_to_target(
                output_dir,
                attach_target,
                force=getattr(args, "force", False),
            )
    return 0


def _summarize_agy_bundle(bundle: Path, display_name: str) -> dict[str, Any]:
    manifest_path = bundle / "manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("name", display_name)
                data.setdefault("target", "agy")
                data["path"] = str(bundle)
                return data
        except (OSError, ValueError):
            pass

    rules = (
        sorted(p.name for p in (bundle / "rules").glob("*.md"))
        if (bundle / "rules").is_dir()
        else []
    )
    skills = (
        sorted(e.name for e in (bundle / "skills").iterdir() if e.name != ".system")
        if (bundle / "skills").is_dir()
        else []
    )
    agents = (
        sorted(p.stem for p in (bundle / "agents").glob("*.md"))
        if (bundle / "agents").is_dir()
        else []
    )
    mcp_servers: list[str] = []
    settings_path = bundle / "settings.json"
    if settings_path.is_file():
        try:
            parsed = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(parsed.get("mcpServers"), dict):
                mcp_servers = sorted(parsed["mcpServers"].keys())
        except (OSError, ValueError):
            pass

    return {
        "target": "agy",
        "name": display_name,
        "vendor": "unknown",
        "project_dir": None,
        "include_user": [],
        "counts": {
            "rules": len(rules),
            "skills": len(skills),
            "agents": len(agents),
            "mcp_servers": len(mcp_servers),
            "unmapped": 0,
        },
        "rules": rules,
        "skills": skills,
        "agents": agents,
        "mcp_servers": mcp_servers,
        "unmapped": [],
        "path": str(bundle),
    }


def cmd_list(_args: argparse.Namespace) -> int:
    rows = [_summarize_agy_bundle(entry, entry.name) for entry in _list_saved_bundles()]
    if not rows:
        print(f"No saved AGY harnesses under {get_harnesses_dir()}.")
        return 0

    print(
        f"{'NAME':<28} {'VENDOR':<9} {'RULES':>5} {'SKILLS':>6} {'AGENTS':>6} {'MCPS':>5}  PATH"
    )
    print(f"{'-' * 28} {'-' * 9} {'-' * 5} {'-' * 6} {'-' * 6} {'-' * 5}  {'-' * 30}")
    for row in rows:
        counts = row.get("counts", {})
        print(
            f"{str(row.get('name', '')):<28} "
            f"{str(row.get('vendor', '-')):<9} "
            f"{counts.get('rules', 0):>5} "
            f"{counts.get('skills', 0):>6} "
            f"{counts.get('agents', 0):>6} "
            f"{counts.get('mcp_servers', 0):>5}  "
            f"{row.get('path', '')}"
        )
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        bundle = resolve_agy_harness_bundle(args.harness)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    info = _summarize_agy_bundle(bundle, args.harness)
    print(f"name:        {info.get('name')}")
    print(f"target:      {info.get('target', 'agy')}")
    print(f"path:        {bundle}")
    print(f"vendor:      {info.get('vendor', '-')}")
    if info.get("created_at"):
        print(f"created_at:  {info['created_at']}")
    if info.get("snapshot_digest"):
        print(f"digest:      {info['snapshot_digest']}")
    print(f"project_dir: {info.get('project_dir') or '(user-only)'}")
    include_user = info.get("include_user") or []
    print(
        f"user_parts:  {', '.join(include_user) if include_user else '(none)'}"
    )

    counts = info.get("counts") or {}
    if counts:
        print("\nCounts:")
        for k, v in counts.items():
            print(f"  {k:<14} {v}")

    for label, key in (
        ("Rules", "rules"),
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


def cmd_export(args: argparse.Namespace) -> int:
    from codex_harness.snapshot import save_harness_file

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

    claude_home, gemini_home, agents_home = _resolve_homes(args)
    req = ExtractRequest(
        vendor=args.vendor,
        project_dir=project_dir,
        include_user=include_user,
        claude_home=claude_home,
        gemini_home=gemini_home,
        agents_home=agents_home,
    )
    spec = extract_harness(req)
    out_path = Path(args.output).expanduser().resolve()
    saved = save_harness_file(
        spec,
        out_path,
        source_meta={
            "vendor": args.vendor,
            "project_dir": str(project_dir) if project_dir is not None else None,
            "include_user": list(include_user),
        },
        embed_skills=args.embed_skills,
    )
    print(f"Exported portable harness snapshot: {out_path}")
    print(f"  digest:          {saved.get('digest', 'unknown')}")
    print(f"  embed_skills:    {args.embed_skills}")
    print(f"  embedded_skills: {len(saved.get('embedded_skills') or {})}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    from codex_harness.snapshot import load_harness_file

    in_path = Path(args.file).expanduser().resolve()
    if not in_path.is_file():
        print(f"Error: snapshot file does not exist: {in_path}", file=sys.stderr)
        return 1

    try:
        spec, source_meta, embedded_skills = load_harness_file(in_path)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: failed to load snapshot {in_path}: {exc}", file=sys.stderr)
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
        stem = in_path.name
        if stem.endswith(".harness.json"):
            stem = stem[: -len(".harness.json")]
        elif stem.endswith(".json"):
            stem = stem[: -len(".json")]
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-") or "imported"
        output_dir = get_harnesses_dir() / slug
        harness_ref = slug

    vendor = str(source_meta.get("vendor") or "snapshot")
    raw_proj = source_meta.get("project_dir")
    proj_path = Path(raw_proj) if isinstance(raw_proj, str) and raw_proj else None
    inc_user = tuple(source_meta.get("include_user") or ())

    emit_meta = dict(source_meta)
    emit_meta["snapshot_digest"] = source_meta.get("digest")
    emit_meta["snapshot_source"] = str(in_path)

    emit_res = emit_agy_harness(
        spec,
        output_dir,
        source_meta=emit_meta,
        bundle_root=get_bundle_dir(),
        embedded_skills=embedded_skills if embedded_skills else None,
        dry_run=args.dry_run,
    )

    _print_create_summary(
        output_dir=output_dir,
        vendor=vendor,
        project_dir=proj_path,
        include_user=inc_user,
        manifest=emit_res.manifest,
        dry_run=args.dry_run,
        harness_ref=harness_ref,
        heading="Imported AGY harness",
    )

    if args.attach:
        attach_target = Path(args.attach).expanduser()
        if args.dry_run:
            print(f"\n[dry-run] would attach {output_dir} to {attach_target}")
        else:
            print("")
            return attach_agy_bundle_to_target(
                output_dir,
                attach_target,
                force=args.force,
            )
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    from codex_harness.snapshot import diff_harness_files, format_diff_report

    path_a = Path(args.file_a).expanduser().resolve()
    path_b = Path(args.file_b).expanduser().resolve()
    for p in (path_a, path_b):
        if not p.is_file():
            print(f"Error: snapshot file does not exist: {p}", file=sys.stderr)
            return 1

    try:
        diff = diff_harness_files(path_a, path_b)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Error: failed to diff snapshots: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(diff, indent=2, sort_keys=True))
        return 0

    print(format_diff_report(diff))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-harness",
        description="Create and manage Antigravity (AGY / Gemini CLI) harness bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # create
    p_create = sub.add_parser(
        "create",
        help="Dynamically extract an AGY / Gemini CLI harness from Claude Code and/or AGY",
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
        help="Saved harness name under <repo>/agy-harnesses/<name>",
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
        "--force",
        action="store_true",
        help="When used with --attach, overwrite an existing unmanaged .gemini/ directory",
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

    # list
    p_list = sub.add_parser(
        "list",
        help="List saved AGY harnesses under agy-harnesses/",
    )
    p_list.set_defaults(func=cmd_list)

    # inspect
    p_inspect = sub.add_parser(
        "inspect",
        help="Show manifest details and unmapped items for an AGY harness",
    )
    p_inspect.add_argument(
        "harness",
        help="Harness name (under agy-harnesses/) or directory path",
    )
    p_inspect.set_defaults(func=cmd_inspect)

    # attach
    p_attach = sub.add_parser(
        "attach", help="Attach AGY harness .gemini/ config to a project directory"
    )
    p_attach.add_argument(
        "dir", nargs="?", default=".", help="Project directory (default: .)"
    )
    p_attach.add_argument(
        "--harness",
        default=None,
        help="Harness name (under agy-harnesses/) or path (default: latest saved)",
    )
    p_attach.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing unmanaged .gemini/ directory",
    )
    p_attach.set_defaults(func=cmd_attach)

    # detach
    p_detach = sub.add_parser(
        "detach", help="Detach AGY harness .gemini/ config from a project directory"
    )
    p_detach.add_argument(
        "dir", nargs="?", default=".", help="Project directory (default: .)"
    )
    p_detach.set_defaults(func=cmd_detach)

    # status
    p_status = sub.add_parser(
        "status", help="Inspect AGY harness status for a project directory"
    )
    p_status.add_argument(
        "dir", nargs="?", default=".", help="Project directory (default: .)"
    )
    p_status.set_defaults(func=cmd_status)

    # promote
    p_promote = sub.add_parser(
        "promote", help="Install AGY harness rules, skills, agents, policies, and hooks to ~/.gemini/"
    )
    p_promote.add_argument(
        "--harness",
        default=None,
        help="Harness name (under agy-harnesses/) or path (default: latest saved)",
    )
    p_promote.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview all file/symlink actions without modifying ~/.gemini/",
    )
    p_promote.set_defaults(func=cmd_promote)

    # export
    p_export = sub.add_parser(
        "export",
        help="Export a portable, deterministic single-file .harness.json snapshot",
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
        help="Project directory to extract from (omit for user-only)",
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
        metavar="FILE",
        help="Output .harness.json snapshot file path",
    )
    p_export.add_argument(
        "--embed-skills",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Embed text skill files directly inside the snapshot (default: true)",
    )
    p_export.add_argument("--claude-home", default=None, help="Override ~/.claude path")
    p_export.add_argument("--gemini-home", default=None, help="Override ~/.gemini path")
    p_export.add_argument("--agents-home", default=None, help="Override ~/.agents path")
    p_export.set_defaults(func=cmd_export)

    # import
    p_import = sub.add_parser(
        "import",
        help="Import a portable .harness.json snapshot and emit an AGY harness bundle",
    )
    p_import.add_argument(
        "file",
        help="Input .harness.json snapshot file path",
    )
    imp_out = p_import.add_mutually_exclusive_group()
    imp_out.add_argument(
        "--name",
        default=None,
        help="Saved harness name under <repo>/agy-harnesses/<name>",
    )
    imp_out.add_argument(
        "--output",
        default=None,
        help="Explicit output directory for the emitted AGY harness bundle",
    )
    p_import.add_argument(
        "--attach",
        default=None,
        metavar="TARGET_REPO",
        help="Immediately attach the imported harness to TARGET_REPO",
    )
    p_import.add_argument(
        "--force",
        action="store_true",
        help="When used with --attach, overwrite an existing unmanaged .gemini/ directory",
    )
    p_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and preview import without writing any files",
    )
    p_import.set_defaults(func=cmd_import)

    # diff
    p_diff = sub.add_parser(
        "diff",
        help="Diff two portable .harness.json snapshots for regression tracking",
    )
    p_diff.add_argument("file_a", help="First .harness.json snapshot")
    p_diff.add_argument("file_b", help="Second .harness.json snapshot")
    p_diff.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output machine-readable JSON diff",
    )
    p_diff.set_defaults(func=cmd_diff)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
