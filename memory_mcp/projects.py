"""The project registry (config/projects.yaml): add, rename, move.

A project's name is more than a label: it is the `project` field on every
indexed chunk and memory, a column in the local SQLite tables, part of a few
file names under data/ and an argument in the repo's git hooks. Renaming
changes all of them, and keeps the old name as an ALIAS, because the places
nobody can rewrite -- a CLAUDE.md, an agent's notes, a session that is already
open -- go on using it.

The registry is written first and the data follows (`settle`). That order makes
an interrupted rename harmless: every sync settles again, so leftovers under an
old name are picked up whenever they appear, including anything a session
started before the rename writes under it.

    python -m memory_mcp.projects rename my-app --name new-app --root D:\\code\\new-app
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from indexer.config import CONFIG_DIR, load_config

REGISTRY = CONFIG_DIR / "projects.yaml"
DATA_DIR = CONFIG_DIR.parent / "data"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,49}")
_HEADER = ("# rememory project registry (yours; gitignored).\n"
           "# Managed by the app and the register_project tool -- hand-editing also works.\n")


class ProjectError(ValueError):
    """A problem with the request, worded for whoever made it."""


def read(registry: Path | None = None) -> dict[str, Any]:
    import yaml

    path = registry or REGISTRY
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
    data = data or {}
    data["projects"] = data.get("projects") or {}
    return data


def write(data: dict[str, Any], registry: Path | None = None) -> None:
    import yaml

    path = registry or REGISTRY
    # Whole-file replace: a reader (hooks and syncs start at any moment) must
    # never see half a registry.
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                   encoding="utf-8")
    tmp.replace(path)
    load_config.cache_clear()


def _root_of(spec: dict) -> Path:
    root = Path(str((spec or {}).get("root", "")))
    return (root if root.is_absolute() else CONFIG_DIR.parent / root).resolve()


def _check_name(name: str, projects: dict, *, own: str | None = None) -> str:
    slug = name.strip().lower()
    if not SLUG.fullmatch(slug):
        raise ProjectError("name must be a short lowercase slug (letters, digits, hyphens), "
                           "e.g. 'my-app'.")
    for other, spec in projects.items():
        if other != own and slug in ((spec or {}).get("aliases") or []):
            raise ProjectError(f"{slug!r} is a former name of project {other!r}, and still "
                               f"leads to it. Pick another name.")
    return slug


def _check_root(root: str, projects: dict, *, own: str) -> Path:
    path = Path(root.strip()).expanduser()
    if not path.is_absolute():
        raise ProjectError(f"root must be an absolute path, got {root!r}.")
    if not path.is_dir():
        raise ProjectError(f"{path} is not an existing directory. Pass the project's real folder.")
    # One directory, one knowledge base: a second name for the same folder
    # would split its memories and double every sync.
    resolved = path.resolve()
    for other, spec in projects.items():
        if other != own and _root_of(spec) == resolved:
            raise ProjectError(f"this directory is already registered as {other!r}. Use that "
                               f"project; to change its name, use rename_project.")
    return resolved


def _move(spec: dict, root: Path) -> None:
    """Point a registry entry at `root`, remembering where it used to be."""
    if spec.get("root") and _root_of(spec) != root:
        former = [r for r in spec.get("former_roots") or [] if Path(r) != root]
        spec["former_roots"] = [*former, str(_root_of(spec))]
    spec["root"] = str(root)


def register(name: str, root: str, description: str, registry: Path | None = None) -> str:
    """Add a project, or update one that exists. Returns its name."""
    data = read(registry)
    projects = data["projects"]
    slug = _check_name(name, projects)
    path = _check_root(root, projects, own=slug)
    if not description.strip():
        raise ProjectError("give a 1-2 sentence description (shown in briefings).")
    # Updating keeps everything the user configured: facts, ignores, aliases.
    spec = {"root": "", "description": "", "extra_ignore_dirs": [], "include_only": [],
            **(projects.get(slug) or {})}
    _move(spec, path)
    spec["description"] = description.strip()
    projects[slug] = spec
    write(data, registry)
    return slug


def rename(name: str, new_name: str | None = None, new_root: str | None = None,
           registry: Path | None = None) -> str:
    """Change a project's name and/or folder in the registry. Returns its name.
    The stored data follows with settle()."""
    data = read(registry)
    projects = data["projects"]
    old = next((n for n, s in projects.items()
                if n == name or name in ((s or {}).get("aliases") or [])), None)
    if old is None:
        raise ProjectError(f"unknown project {name!r}. Registered: {', '.join(projects)}.")
    if not new_name and not new_root:
        raise ProjectError("give a new name, a new root, or both.")
    new = _check_name(new_name, projects, own=old) if new_name else old
    if new != old and new in projects:
        raise ProjectError(f"{new!r} already exists. Renaming never merges two projects.")
    spec = dict(projects[old] or {})
    if new_root:
        _move(spec, _check_root(new_root, projects, own=old))
    if new != old:
        aliases = [a for a in spec.get("aliases") or [] if a != new]
        spec["aliases"] = [*aliases, old]
    data["projects"] = {(new if n == old else n): (spec if n == old else s)
                        for n, s in projects.items()}  # keeps the user's order
    write(data, registry)
    return new


# ------------------------------------------------------- the data follows
def settle(project, client, data_dir: Path | None = None) -> dict[str, int]:
    """Move whatever is still stored under a former name to the current one.

    Memories are only ever relabelled. Code and docs are relabelled too, unless
    the current name already has its own: then the old ones are leftovers of a
    copy that can be rebuilt, and are deleted so files do not appear twice.
    Returns counts of what moved; empty when there was nothing to do.
    """
    aliases = [a for a in project.aliases if a != project.name]
    if not aliases:
        return {}
    from qdrant_client import models as qm

    def named(names: list[str]) -> qm.Filter:
        return qm.Filter(must=[qm.FieldCondition(key="project", match=qm.MatchAny(any=names))])

    moved: dict[str, int] = {}
    for coll in ("memory", "code", "docs"):  # the irreplaceable one first
        n = client.count(coll, count_filter=named(aliases), exact=True).count
        if not n:
            continue
        if coll != "memory" and client.count(
                coll, count_filter=named([project.name]), exact=True).count:
            client.delete(coll, points_selector=qm.FilterSelector(filter=named(aliases)),
                          wait=True)
            continue
        client.set_payload(coll, payload={"project": project.name}, points=named(aliases),
                           wait=True)
        moved[coll] = n
    _settle_files(project.name, aliases, data_dir or DATA_DIR)
    return moved


def _settle_files(name: str, aliases: list[str], data: Path) -> None:
    for db in data.glob("*.sqlite"):
        with contextlib.suppress(sqlite3.Error), \
                contextlib.closing(sqlite3.connect(db, timeout=15)) as conn, conn:
            tables = [t for (t,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                if "project" not in {c[1] for c in conn.execute(f"PRAGMA table_info('{table}')")}:
                    continue
                for old in aliases:
                    # A row both names have (same claimed path) stays with the
                    # current name; the leftover is dropped.
                    conn.execute(f"UPDATE OR IGNORE \"{table}\" SET project=? WHERE project=?",
                                 (name, old))
                    conn.execute(f'DELETE FROM "{table}" WHERE project=?', (old,))
    for folder in ("statcache", "testmap", "review"):
        for old in aliases:
            for path in (data / folder).glob(f"{old}.*"):
                target = path.with_name(name + path.name[len(old):])
                with contextlib.suppress(OSError):
                    path.unlink() if target.exists() else path.rename(target)


def rename_project(name: str, new_name: str | None = None,
                   new_root: str | None = None) -> dict[str, Any]:
    """The whole operation: registry, stored data, git hooks."""
    from qdrant_client import QdrantClient

    from indexer.lockfile import index_lock

    # No sync may run while the name changes under it: it would write chunks
    # under the old name after they had been moved.
    deadline = time.time() + 30
    while True:
        with index_lock() as acquired:
            if acquired:
                new = rename(name, new_name, new_root)
                cfg = load_config()
                project = cfg.projects[new]
                client = QdrantClient(url=cfg.qdrant_url, timeout=600)
                try:
                    moved = settle(project, client)
                finally:
                    client.close()
                break
        if time.time() > deadline:
            raise ProjectError("an index or sync is running; nothing was changed. "
                               "Try again when it finishes.")
        time.sleep(1)
    from .hooks import install_git_hooks

    try:
        hooks = install_git_hooks(new, project.root)
    except Exception as exc:  # the rename itself is done; say what is not
        hooks = f"git hooks not updated: {exc}"
    return {"project": new, "root": str(project.root), "aliases": list(project.aliases),
            "moved": moved, "auto_sync": hooks}


def main() -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="memory_mcp.projects")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rename", help="change a project's name and/or folder")
    r.add_argument("project")
    r.add_argument("--name")
    r.add_argument("--root")
    args = ap.parse_args()
    try:
        print(json.dumps(rename_project(args.project, args.name, args.root), indent=1))
    except ProjectError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
