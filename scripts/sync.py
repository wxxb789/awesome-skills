#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = ["pyyaml>=6"]
# ///
"""Manage the curated catalog.yaml repositories without git submodules.

Usage:
    python scripts/sync.py list [--category <cat>] [--json]
    python scripts/sync.py clone [name ...] [--all] [--dest <dir>] [--at-pin]
    python scripts/sync.py refresh-pins [--name <name> ...] [--dry-run]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CATALOG = REPO_ROOT / "catalog.yaml"
DEFAULT_DEST = REPO_ROOT / ".repos"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_SAFE_URL_RE = re.compile(r"^https://[A-Za-z0-9._-]+/[A-Za-z0-9._/@-]+$")


def _validate_repo_entry(item: dict[str, Any]) -> tuple[str, str, str, str]:
    name = str(item.get("name") or "").strip()
    url = str(item.get("url") or "").strip()
    branch = str(item.get("branch") or "main").strip()
    pinned_sha = str(item.get("pinned_sha") or "").strip()
    if not _SAFE_NAME_RE.match(name) or ".." in name:
        raise ValueError(f"invalid repo name: {name!r}")
    if not _SAFE_URL_RE.match(url):
        raise ValueError(f"invalid repo url for {name}: {url!r}")
    if not _SAFE_BRANCH_RE.match(branch) or branch.startswith("-") or ".." in branch:
        raise ValueError(f"invalid branch for {name}: {branch!r}")
    if pinned_sha and not _SHA_RE.match(pinned_sha):
        raise ValueError(f"invalid pinned_sha for {name}: {pinned_sha!r}")
    return name, url, branch, pinned_sha


def load_catalog(path: Path = DEFAULT_CATALOG) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"catalog not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("repos"), list):
        raise ValueError(f"invalid catalog structure in {path}")  # noqa: TRY004
    return data


def _select_repos(
    repos: list[dict[str, Any]],
    names: list[str] | None,
    *,
    category: str | None = None,
) -> list[dict[str, Any]]:
    by_name = {str(item["name"]): item for item in repos}
    if names:
        unknown = sorted(set(names) - set(by_name))
        if unknown:
            raise ValueError(
                f"unknown repo name(s): {', '.join(unknown)} "
                f"(known: {', '.join(sorted(by_name))})"
            )
        selected = [by_name[n] for n in dict.fromkeys(names)]
    else:
        selected = list(repos)

    if category:
        needle = category.strip().lower()
        selected = [
            item
            for item in selected
            if str(item.get("category", "")).strip().lower() == needle
        ]
    return selected


def _cmd_list(args: argparse.Namespace) -> int:
    data = load_catalog(args.catalog)
    repos = _select_repos(data["repos"], None, category=args.category)
    if args.json:
        print(json.dumps(repos, indent=2))
        return 0

    print(f"{'Name':<28} {'Category':<16} {'Branch':<8} {'Pinned':<10} Repo")
    print("-" * 96)
    for item in repos:
        sha = str(item.get("pinned_sha", ""))[:8]
        print(
            f"{item['name']!s:<28} "
            f"{item.get('category', '')!s:<16} "
            f"{item.get('branch', 'main')!s:<8} "
            f"{sha:<10} "
            f"{item['repo']}"
        )
    print(f"\nTotal: {len(repos)} repositories")
    return 0


def _clone_or_update_one(
    item: dict[str, Any],
    dest_root: Path,
    *,
    at_pin: bool,
) -> tuple[str, int, str]:
    try:
        name, url, branch, pinned_sha = _validate_repo_entry(item)
    except ValueError as exc:
        return str(item.get("name") or "<unknown>"), 2, str(exc)

    dest_resolved = dest_root.resolve()
    target = (dest_resolved / name).resolve()
    try:
        target.relative_to(dest_resolved)
    except ValueError:
        return name, 2, f"target path escapes dest_root: {target}"

    if not target.exists():
        dest_resolved.mkdir(parents=True, exist_ok=True)
        cmd = [
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            branch,
            "--",
            url,
            str(target),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            creationflags=_NO_WINDOW,
        )
        if proc.returncode != 0:
            return name, proc.returncode, proc.stderr.strip() or proc.stdout.strip()
        if at_pin and pinned_sha:
            fetch = subprocess.run(
                ["git", "-C", str(target), "fetch", "--depth", "1", "--", "origin", pinned_sha],
                capture_output=True,
                text=True,
                check=False,
                creationflags=_NO_WINDOW,
            )
            if fetch.returncode != 0:
                return name, fetch.returncode, fetch.stderr.strip()
            co = subprocess.run(
                ["git", "-C", str(target), "checkout", "--detach", pinned_sha, "--"],
                capture_output=True,
                text=True,
                check=False,
                creationflags=_NO_WINDOW,
            )
            if co.returncode != 0:
                return name, co.returncode, co.stderr.strip()
            return name, 0, f"cloned at pin {pinned_sha[:8]}"
        return name, 0, f"cloned {branch}"

    # Guard against parent-repo corruption: never run `git -C <target>` unless target is its own git repo.
    if not target.is_dir() or not (target / ".git").exists():
        return (
            name,
            1,
            f"target exists but is not a git repository (missing .git): {target}",
        )

    # Existing clone: refresh to requested target
    if at_pin and pinned_sha:
        fetch = subprocess.run(
            ["git", "-C", str(target), "fetch", "--depth", "1", "--", "origin", pinned_sha],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_NO_WINDOW,
        )
        if fetch.returncode != 0:
            return name, fetch.returncode, fetch.stderr.strip()
        co = subprocess.run(
            ["git", "-C", str(target), "checkout", "--detach", pinned_sha, "--"],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_NO_WINDOW,
        )
        if co.returncode != 0:
            return name, co.returncode, co.stderr.strip()
        return name, 0, f"updated to pin {pinned_sha[:8]}"

    fetch = subprocess.run(
        ["git", "-C", str(target), "fetch", "--depth", "1", "--", "origin", branch],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    if fetch.returncode != 0:
        return name, fetch.returncode, fetch.stderr.strip()
    co = subprocess.run(
        ["git", "-C", str(target), "checkout", "-B", branch, "FETCH_HEAD", "--"],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    if co.returncode != 0:
        return name, co.returncode, co.stderr.strip()
    return name, 0, f"updated {branch}"


def _cmd_clone(args: argparse.Namespace) -> int:
    data = load_catalog(args.catalog)
    if not args.all and not args.names:
        print(
            "error: pass one or more repo names or --all",
            file=sys.stderr,
        )
        return 2
    selected = _select_repos(data["repos"], None if args.all else args.names)
    dest_root = args.dest.resolve()
    failures = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [
            pool.submit(_clone_or_update_one, item, dest_root, at_pin=args.at_pin)
            for item in selected
        ]
        for fut in futures:
            name, rc, msg = fut.result()
            status = "OK" if rc == 0 else "FAIL"
            print(f"[{status}] {name}: {msg}")
            if rc != 0:
                failures += 1
    return 1 if failures else 0


def _resolve_remote_head(item: dict[str, Any]) -> tuple[str, str | None, str]:
    try:
        name, url, branch, _ = _validate_repo_entry(item)
    except ValueError as exc:
        return str(item.get("name") or "<unknown>"), None, str(exc)
    ref = f"refs/heads/{branch}"
    proc = subprocess.run(
        ["git", "ls-remote", "--", url, ref],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    if proc.returncode != 0:
        return name, None, proc.stderr.strip() or f"git ls-remote failed ({proc.returncode})"
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == ref and _SHA_RE.match(parts[0]):
            return name, parts[0], ""
    return name, None, f"ref {ref} not found on {url}"


def _rewrite_pinned_shas(text: str, updates: dict[str, str]) -> str:
    """Deterministically replace or insert `pinned_sha:` lines for updated entries while preserving formatting."""
    lines = text.splitlines(keepends=True)
    name_re = re.compile(r"^(\s*)-\s+name:\s*(\S+)\s*$")
    sha_re = re.compile(r"^(\s*pinned_sha:\s*)(.*)$")
    top_key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*:\s*")

    current_name: str | None = None
    current_indent = "    "
    current_has_sha = False
    out: list[str] = []

    def _flush_missing_sha() -> None:
        nonlocal current_has_sha
        if current_name and current_name in updates and not current_has_sha:
            # Insert before trailing blank lines so entry stays contiguous.
            insert_at = len(out)
            while insert_at > 0 and out[insert_at - 1].strip() == "":
                insert_at -= 1
            out.insert(insert_at, f'{current_indent}pinned_sha: "{updates[current_name]}"\n')
            current_has_sha = True

    for line in lines:
        stripped_nl = line.rstrip("\r\n")
        m_name = name_re.match(stripped_nl)
        if m_name:
            _flush_missing_sha()
            current_name = m_name.group(2).strip("'\"")
            current_indent = f"{m_name.group(1)}  "
            current_has_sha = False
            out.append(line)
            continue
        if top_key_re.match(stripped_nl) and not stripped_nl.startswith("repos:"):
            _flush_missing_sha()
            current_name = None
            out.append(line)
            continue
        if current_name and current_name in updates:
            m_sha = sha_re.match(stripped_nl)
            if m_sha:
                out.append(f'{m_sha.group(1)}"{updates[current_name]}"\n')
                current_has_sha = True
                continue
        out.append(line)
    _flush_missing_sha()
    return "".join(out)


def _cmd_refresh_pins(args: argparse.Namespace) -> int:
    data = load_catalog(args.catalog)
    selected = _select_repos(data["repos"], args.name or None)

    updates: dict[str, str] = {}
    errors: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(_resolve_remote_head, item) for item in selected]
        for item, fut in zip(selected, futures, strict=True):
            name, new_sha, err = fut.result()
            if err or new_sha is None:
                errors.append(f"{name}: {err}")
                continue
            old_sha = str(item.get("pinned_sha") or "").strip()
            if new_sha != old_sha:
                updates[name] = new_sha
                print(f"[UPDATE] {name}: {old_sha[:8]} -> {new_sha[:8]}")
            else:
                print(f"[KEEP]   {name}: {old_sha[:8]}")

    if errors:
        for err in errors:
            print(f"[ERROR]  {err}", file=sys.stderr)
        if not args.allow_partial:
            return 1

    if not updates:
        print("All pinned SHAs are already at upstream branch heads.")
        return 1 if errors else 0

    if args.dry_run:
        print(f"Dry run: {len(updates)} pin(s) would be updated.")
        return 1 if errors else 0

    original = args.catalog.read_text(encoding="utf-8")
    rewritten = _rewrite_pinned_shas(original, updates)
    # Sanity-check rewritten YAML parses cleanly, retains exact repo count,
    # and actually contains every updated SHA.
    parsed = yaml.safe_load(rewritten)
    if not isinstance(parsed, dict) or len(parsed.get("repos", [])) != len(data["repos"]):
        print("error: rewritten catalog failed sanity check", file=sys.stderr)
        return 1
    by_name_after = {
        str(entry["name"]): str(entry.get("pinned_sha") or "").strip()
        for entry in parsed["repos"]
    }
    mismatched = [
        name
        for name, expected in sorted(updates.items())
        if by_name_after.get(name) != expected
    ]
    if mismatched:
        print(
            f"error: rewritten catalog failed post-write verification for: {', '.join(mismatched)}",
            file=sys.stderr,
        )
        return 1
    args.catalog.write_text(rewritten, encoding="utf-8", newline="\n")
    print(f"Updated {len(updates)} pinned SHA(s) in {args.catalog}.")
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--catalog",
        type=Path,
        default=DEFAULT_CATALOG,
        help="Path to catalog.yaml (default: repo root catalog.yaml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List curated repositories")
    p_list.add_argument("--category", default=None, help="Filter by category")
    p_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_list.set_defaults(func=_cmd_list)

    p_clone = sub.add_parser(
        "clone",
        help="Shallow-clone or update selected (or --all) repositories into .repos/<name>",
    )
    p_clone.add_argument("names", nargs="*", help="Repository name(s) from catalog.yaml")
    p_clone.add_argument("--all", action="store_true", help="Clone/update all repositories")
    p_clone.add_argument(
        "--dest",
        type=Path,
        default=DEFAULT_DEST,
        help="Destination directory (default: .repos/)",
    )
    p_clone.add_argument(
        "--at-pin",
        action="store_true",
        help="Check out each repo's exact pinned_sha instead of branch head",
    )
    p_clone.add_argument("--jobs", type=int, default=6, help="Parallel workers (default: 6)")
    p_clone.set_defaults(func=_cmd_clone)

    p_refresh = sub.add_parser(
        "refresh-pins",
        help="Query upstream branch heads via git ls-remote and update pinned_sha in catalog.yaml",
    )
    p_refresh.add_argument(
        "--name",
        action="append",
        default=[],
        help="Limit refresh to specific repository name(s)",
    )
    p_refresh.add_argument("--dry-run", action="store_true", help="Print changes without writing")
    p_refresh.add_argument(
        "--allow-partial",
        action="store_true",
        help="Write successful updates even if one upstream fails",
    )
    p_refresh.add_argument("--jobs", type=int, default=8, help="Parallel workers (default: 8)")
    p_refresh.set_defaults(func=_cmd_refresh_pins)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
