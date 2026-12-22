"""Renaming and moving projects: the registry, the stored data that follows it,
and the old name staying usable. No services needed (in-memory Qdrant).

    uv run tests/test_projects.py
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memory_mcp import projects  # noqa: E402
from memory_mcp.projects import ProjectError  # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}{' -- ' + detail if detail else ''}")
    if not cond:
        FAILURES.append(label)


def refused(fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except ProjectError as exc:
        return str(exc)
    return ""


def test_registry() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        reg = base / "projects.yaml"
        for d in ("a", "a-moved", "b"):
            (base / d).mkdir()
        projects.register("my-app", str(base / "a"), "An app.", reg)
        projects.register("other", str(base / "b"), "Another.", reg)
        data = projects.read(reg)
        data["projects"]["my-app"]["facts"] = {"ids": ["ADR"]}
        data["projects"]["my-app"]["extra_ignore_dirs"] = ["junk"]
        projects.write(data, reg)

        new = projects.rename("my-app", "new-app", str(base / "a-moved"), reg)
        got = projects.read(reg)["projects"]
        spec = got.get("new-app") or {}
        check("renamed in place, order kept", new == "new-app" and list(got) == ["new-app", "other"],
              str(list(got)))
        check("user's settings survive", spec.get("facts") == {"ids": ["ADR"]}
              and spec.get("extra_ignore_dirs") == ["junk"] and spec["description"] == "An app.")
        check("old name and folder remembered", spec.get("aliases") == ["my-app"]
              and spec.get("former_roots") == [str(base / "a")], str(spec))

        check("re-registering keeps aliases and settings",
              projects.register("new-app", str(base / "a-moved"), "Edited.", reg) == "new-app"
              and projects.read(reg)["projects"]["new-app"]["aliases"] == ["my-app"])
        check("a former name cannot become a second project",
              "new-app" in refused(projects.register, "my-app", str(base / "a"), "x", reg))
        check("renaming never merges", "never merges" in
              refused(projects.rename, "new-app", "other", None, reg))
        check("a folder cannot belong to two projects", "already registered" in
              refused(projects.rename, "new-app", None, str(base / "b"), reg))
        check("missing folder refused", "not an existing" in
              refused(projects.rename, "new-app", None, str(base / "nope"), reg))
        check("bad slug refused", bool(refused(projects.rename, "new-app", "New App!", None, reg)))
        check("unknown project refused", "unknown" in
              refused(projects.rename, "ghost", "x", None, reg))
        check("nothing to change refused", bool(refused(projects.rename, "new-app", None, None, reg)))

        projects.rename("my-app", "third", None, reg)  # addressed by its former name
        check("a second rename keeps every former name",
              projects.read(reg)["projects"]["third"]["aliases"] == ["my-app", "new-app"])
        projects.rename("third", "my-app", str(base / "a"), reg)
        spec = projects.read(reg)["projects"]["my-app"]
        check("renaming back: the current name is not its own alias",
              spec["aliases"] == ["new-app", "third"]
              and spec["former_roots"] == [str(base / "a-moved")], str(spec))


def test_resolve() -> None:
    from types import SimpleNamespace

    from indexer.config import Config, Project

    cfg = SimpleNamespace(projects={
        "new-app": Project(name="new-app", root=Path("x"), aliases=("my-app",))})
    check("a former name resolves", Config.resolve(cfg, "my-app") == "new-app")
    check("current and unknown names pass through",
          Config.resolve(cfg, "new-app") == "new-app" and Config.resolve(cfg, "zzz") == "zzz")


def test_settle() -> None:
    from qdrant_client import QdrantClient
    from qdrant_client import models as qm

    from indexer.config import Project

    warnings.simplefilter("ignore")
    client = QdrantClient(":memory:")
    for coll in ("memory", "code", "docs"):
        client.create_collection(coll, vectors_config=qm.VectorParams(
            size=2, distance=qm.Distance.COSINE))

    def put(coll: str, start: int, project: str, n: int) -> None:
        client.upsert(coll, [qm.PointStruct(id=start + i, vector=[1.0, float(i)], payload={
            "project": project, "title": f"{project}-{i}"}) for i in range(n)])

    def count(coll: str, project: str) -> int:
        return client.count(coll, count_filter=qm.Filter(must=[qm.FieldCondition(
            key="project", match=qm.MatchValue(value=project))])).count

    put("memory", 1, "my-app", 5)
    put("memory", 100, "other", 3)
    put("code", 1, "my-app", 7)
    put("docs", 1, "my-app", 4)
    put("docs", 100, "new-app", 2)  # a sync already ran under the new name

    project = Project(name="new-app", root=Path("x"), aliases=("my-app",))
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        for folder, names in (("statcache", ["my-app.json", "my-app-two.json"]),
                              ("testmap", ["my-app.sqlite", "my-app.json", "new-app.json"])):
            (data / folder).mkdir()
            for n in names:
                (data / folder / n).write_text(n, encoding="utf-8")
        with contextlib.closing(sqlite3.connect(data / "local.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE claims (project TEXT, path TEXT, agent TEXT, "
                         "PRIMARY KEY (project, path))")
            conn.execute("CREATE TABLE unrelated (x TEXT)")
            conn.executemany("INSERT INTO claims VALUES (?,?,?)", [
                ("my-app", "a.py", "old"), ("my-app", "b.py", "old"),
                ("new-app", "a.py", "new"), ("other", "a.py", "other")])

        moved = projects.settle(project, client, data)
        check("memories relabelled, none lost", count("memory", "new-app") == 5
              and count("memory", "my-app") == 0 and count("memory", "other") == 3)
        check("contents untouched", client.retrieve("memory", [1])[0].payload
              == {"project": "new-app", "title": "my-app-0"})
        check("index relabelled instead of rebuilt", count("code", "new-app") == 7)
        check("leftover index dropped when the new name has its own",
              count("docs", "new-app") == 2 and count("docs", "my-app") == 0)
        check("reports what moved", moved == {"memory": 5, "code": 7}, str(moved))

        with contextlib.closing(sqlite3.connect(data / "local.sqlite")) as conn:
            rows = sorted(conn.execute("SELECT * FROM claims"))
        check("claims follow; the current name wins a clash", rows == [
            ("new-app", "a.py", "new"), ("new-app", "b.py", "old"), ("other", "a.py", "other")],
            str(rows))
        files = sorted(p.relative_to(data).as_posix() for p in data.glob("*/*"))
        check("data files follow, similar names untouched", files == [
            "statcache/my-app-two.json", "statcache/new-app.json",
            "testmap/new-app.json", "testmap/new-app.sqlite"], json.dumps(files))
        check("the current name's file wins",
              (data / "testmap/new-app.json").read_text(encoding="utf-8") == "new-app.json")
        check("settling twice does nothing", projects.settle(project, client, data) == {})

        # A session that was open during the rename stores one more memory.
        put("memory", 50, "my-app", 1)
        check("late writes are picked up", projects.settle(project, client, data) == {"memory": 1})
    check("no aliases, no queries", projects.settle(
        Project(name="new-app", root=Path("x")), None) == {})


def main() -> int:
    test_registry()
    test_resolve()
    test_settle()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
