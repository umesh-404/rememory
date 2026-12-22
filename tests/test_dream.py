"""The consolidation pass: finding, queueing, approving, applying, crashing.

Service-free by default: the real MemoryStore over an in-memory Qdrant with a
word-count embedder, proposals in a temp SQLite file.

    uv run tests/test_dream.py

To run the same checks against a real (throwaway!) Qdrant, which must have no
`memory` collection yet:

    REMEMORY_DREAM_LAB=http://127.0.0.1:6397 uv run tests/test_dream.py
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qdrant_client import QdrantClient, models  # noqa: E402

from indexer.config import SparseConfig  # noqa: E402
from memory_mcp import dream  # noqa: E402
from memory_mcp.memories import MemoryError, MemoryStore  # noqa: E402

failures: list[str] = []
LAB = os.environ.get("REMEMORY_DREAM_LAB")
DIM = 256


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{f' -- {detail}' if detail and not condition else ''}")
    if not condition:
        failures.append(label)


def refused(label: str, fn, expect: str) -> None:
    try:
        fn()
    except MemoryError as exc:
        check(label, expect in str(exc), str(exc))
    else:
        check(label, False, "was accepted")


class _Embedder:
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.01] * DIM
            for w in re.findall(r"\w+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
            out.append(v)
        return out


def _store(root: Path) -> MemoryStore:
    client = QdrantClient(url=LAB, timeout=30) if LAB else QdrantClient(":memory:")
    if LAB and client.collection_exists("memory") and not getattr(_store, "made", False):
        raise SystemExit(f"{LAB} already has a memory collection; refusing to touch it.")
    if client.collection_exists("memory"):
        client.delete_collection("memory")  # made by the previous test in this run
    _store.made = True
    client.create_collection(
        "memory",
        vectors_config={"dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
        sparse_vectors_config={"lexical": models.SparseVectorParams()})
    store = MemoryStore.__new__(MemoryStore)
    store.cfg = SimpleNamespace(
        projects={"my-app": SimpleNamespace(root=root), "other": SimpleNamespace(root=root)},
        sparse=SparseConfig(True, True, 2, 256), embedding=SimpleNamespace(schema_version=1))
    store.client, store.embedder, store._review_cache = client, _Embedder(), {}
    return store


def _add(store: MemoryStore, title: str, content: str, *, project: str = "my-app",
         kind: str = "implementation", days_old: int = 0, **extra) -> str:
    m = store.store(project=project, memory_type=kind, title=title, content=content,
                    allow_duplicate=True, auto_supersede=False, **extra)
    stamp = (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
    store.client.set_payload("memory", {"created_at": stamp, "updated_at": stamp}, [m.id],
                             wait=True)
    return m.id


def _payload(store: MemoryStore, memory_id: str) -> dict:
    return store._get(memory_id).payload


def _repo(root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], check=True, capture_output=True)

    (root / "src").mkdir()
    (root / "src" / "billing.py").write_text("def charge_wallet(amount_paise): ...\n")
    (root / "src" / "old_queue.py").write_text("def drain_queue(): ...\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "one")
    git("rm", "-q", "src/old_queue.py")
    git("commit", "-qm", "two")


FILLER = [
    ("Login page layout", "The login page uses a two column grid with a hero photograph left."),
    ("Nightly backup window", "Backups run at 02:00 and are copied to the second region."),
    ("Search ranking weights", "Title matches weigh triple; body matches use plain frequency."),
    ("Email sender names", "Receipts come from billing, alerts from ops, news from hello."),
    ("Mobile push tokens", "Tokens rotate monthly and expired ones are dropped on send."),
    ("Image resizing limits", "Uploads above twelve megapixels are scaled before storage."),
    ("Feature flags storage", "Flags live in one table and are cached for thirty seconds."),
    ("Timezone handling rule", "Everything is stored as UTC and shown in the visitor zone."),
]


def _seed(store: MemoryStore) -> dict[str, str]:
    for t, c in FILLER:
        _add(store, t, c, days_old=40)
    ids = {}
    ids["dup1"] = _add(store, "Wallet charge rounds half up in paise",
                       "Wallet charge rounds half up to whole paise before the ledger insert; "
                       "zebra ledger quirk found during reconcile.", days_old=30, tags=["money"])
    ids["dup2"] = _add(store, "Wallet charge rounding: half up, whole paise",
                       "Wallet charge rounds half up to whole paise before ledger insert; zebra "
                       "ledger quirk confirmed, covered by a reconcile test.", days_old=20,
                       tags=["ledger"], depends_on=["src/billing.py::charge_wallet"])
    ids["old"] = _add(store, "Webhook retries five times",
                      "The webhook sender retries five times with a doubling delay.", days_old=30)
    ids["new"] = _add(store, "Webhook sender retries nine times",
                      f"Retries were raised to nine. Corrects the retry count in memory "
                      f"{ids['old'][:8]}, which said five.", days_old=5)
    ids["gone"] = _add(store, "Queue drain is single threaded",
                       "src/old_queue.py drain_queue holds one lock, so parallel drains wait.",
                       days_old=30)
    # Written before the file was deleted "just now", so the deletion is news.
    ids["vendor"] = _add(store, "SMS vendor price per message",
                         "The SMS vendor charges twenty paise for each message in India.",
                         kind="vendor", evidence="reported", days_old=60,
                         source_url="https://vendor.example/pricing", recheck_after="2020-01-01")
    return ids


def _by_kind(groups: list[dict], ids: set[str]) -> dict | None:
    return next((g for g in groups if ids <= {m["id"] for m in g["members"]}), None)


def _short(*ids: str) -> set[str]:
    return {i[:8] for i in ids}


# -------------------------------------------------------------------- finder
def test_candidates(tmp: Path) -> None:
    root, db = tmp / "repo", tmp / "p.sqlite"
    root.mkdir()
    _repo(root)
    store = _store(root)
    ids = _seed(store)
    _add(store, "Other project twin", "Wallet charge rounds half up to whole paise before the "
         "ledger insert; zebra ledger quirk found during reconcile.", project="other")
    before = {str(p.id): p.payload for p in store.client.scroll("memory", limit=100)[0]}
    out = dream.candidates(store, "my-app", 20, db)
    groups = out["groups"]
    dup = _by_kind(groups, _short(ids["dup1"], ids["dup2"]))
    check("near-duplicates are paired", bool(dup) and dup["kind"] == "duplicate"
          and len(dup["members"]) == 2, str(dup))
    rep = _by_kind(groups, _short(ids["old"], ids["new"]))
    check("a correction by id pairs the two", bool(rep) and rep["kind"] == "replaced"
          and "Corrects the retry count" in rep["reason"], str(rep))
    gone = _by_kind(groups, _short(ids["gone"]))
    check("a memory about deleted code is offered with the file", bool(gone)
          and "src/old_queue.py" in gone["reason"], str(gone))
    ven = _by_kind(groups, _short(ids["vendor"]))
    check("a passed recheck date is offered with its source", bool(ven)
          and ven["sources"] == ["https://vendor.example/pricing"], str(ven))
    check("unrelated memories are not offered", len(groups) == 4, str(len(groups)))
    after = {str(p.id): p.payload for p in store.client.scroll("memory", limit=100)[0]}
    check("finding changes no memory", before == after)
    small = dream.candidates(store, "my-app", 1, db)
    check("a batch is bounded and says what is left", len(small["groups"]) == 1
          and sum(small["not_shown"].values()) == 3, str(small["not_shown"]))

    # Judged groups stay away until a member's text changes.
    dream.propose(store, "my-app", "keep", [ids["dup1"], ids["dup2"]],
                  "two different aspects", group=dup["group"], db=db)
    dream.propose(store, "my-app", "keep", [ids["gone"]], "still explains the design",
                  group=gone["group"], db=db)
    groups = dream.candidates(store, "my-app", 20, db)["groups"]
    check("kept groups are not offered again", len(groups) == 2, str(groups))
    store.update(ids["dup1"], title=None, content=None, tags=["renamed"])
    check("a tag edit does not bring one back",
          len(dream.candidates(store, "my-app", 20, db)["groups"]) == 2)
    store.update(ids["dup1"], title="Wallet charge rounds half up, always in paise",
                 content=None, tags=None)
    back = dream.candidates(store, "my-app", 20, db)["groups"]
    check("a rewritten member brings it back",
          _by_kind(back, _short(ids["dup1"], ids["dup2"])) is not None)

    # Judging one member with the group in view settles the pair.
    p = dream.propose(store, "my-app", "retire", [ids["old"]], "nine retries since then",
                      replaced_by=ids["new"], group=rep["group"], db=db)["proposal"]
    check("a queued memory is not offered",
          _by_kind(dream.candidates(store, "my-app", 20, db)["groups"], _short(ids["old"])) is None)
    dream.reject(p, "keep the history", db)
    check("a rejected change is not offered again",
          _by_kind(dream.candidates(store, "my-app", 20, db)["groups"], _short(ids["old"])) is None)


def test_grouping() -> None:
    text = {"content": "x" * 100}
    mems = {i: {**text, "created_at": i} for i in "abcdef"}
    scores = {("a", "b"): 0.9, ("b", "c"): 0.5, ("a", "c"): 0.5, ("c", "d"): 0.5,
              ("e", "f"): 0.1}
    groups = [g for _, g in dream._group(scores, mems)]
    check("a group grows only through links to half of it", groups == [["a", "b", "c"]],
          str(groups))
    mems["c"]["content"] = "x" * dream.MAX_GROUP_CHARS
    groups = [g for _, g in dream._group(scores, mems)]
    check("a group stays small enough to merge", ["a", "b"] in groups, str(groups))
    note = {"title": "n", "content": "x", "created_at": "1"}
    old = "0a1b2c3d-0000-4000-8000-000000000000"
    passive = {**note, "content": "This was superseded by memory 0a1b2c3d.", "created_at": "2"}
    check("'superseded by' is not a correction",
          dream._corrections({old: note, "ffffffff-x": passive}) == {})


# ----------------------------------------------------------------- proposals
def test_proposals(tmp: Path) -> None:
    root, db = tmp / "repo", tmp / "p.sqlite"
    root.mkdir()
    _repo(root)
    store = _store(root)
    ids = _seed(store)

    def propose(action, members, reason="checked against the code", **kw):
        return dream.propose(store, "my-app", action, members, reason, db=db, **kw)["proposal"]

    refused("unknown action", lambda: propose("delete", [ids["old"]]), "action must be")
    refused("merge needs content", lambda: propose("merge", [ids["dup1"], ids["dup2"]]), "merge")
    refused("a too long merge is refused at once", lambda: propose(
        "merge", [ids["dup1"], ids["dup2"]], title="t", content="x" * 9000), "maximum")
    refused("no reason, no proposal", lambda: propose("confirm", [ids["old"]], "ok"), "reason")
    refused("unknown memory", lambda: propose("confirm", ["deadbeef"]), "No memory")
    foreign = _add(store, "Elsewhere", "A memory that belongs to a different project here.",
                   project="other")
    refused("other project's memory", lambda: propose("confirm", [foreign]), "belongs to")
    fixes = [_add(store, f"Fix {n}", f"The cause and the fix for error {n} are written here.",
                  kind="fix", error_signature=f"ERR_{n}") for n in ("ONE", "TWO")]
    refused("fixes for different errors stay apart", lambda: propose(
        "merge", fixes, title="t", content="Both fixes in one memory, which loses a signature."),
        "lookup_error")

    # merge: whole cycle
    # The merged text quotes a decision id; only the approved ids may be retired.
    d4 = _add(store, "D-4 use the queue", "Decision four: work goes through the queue first.")
    text = ("Wallet charge rounds half up to whole paise before the ledger insert. D-9 replaces "
            "D-4 for this path. Covered by a reconcile test.")
    p = propose("merge", [ids["dup1"][:8], ids["dup2"]], title="Wallet rounding", content=text)
    check("the id tells the person what they approve",
          p.startswith("1-merge-" + ids["dup1"][:8] + "-wallet-charge-rounds")
          and p.endswith("-and-1-more"), p)
    check("proposing changes no memory", _payload(store, ids["dup1"])["status"] == "active")
    refused("one open proposal per memory", lambda: propose("retire", [ids["dup2"]]), "already in")
    listed = dream.proposals(store, "my-app", db=db)["proposals"]
    check("the list shows before and after", len(listed) == 1
          and [b["id"] for b in listed[0]["before"]] == [ids["dup1"][:8], ids["dup2"][:8]]
          and "zebra" in listed[0]["before"][0]["text"] and listed[0]["after"]["content"] == text)
    refused("a shortened id is not enough", lambda: dream.apply(store, "1", db), "full id")
    done = dream.apply(store, p, db)
    new = _payload(store, done["new_id"])
    old1, old2 = _payload(store, ids["dup1"]), _payload(store, ids["dup2"])
    check("merged memory is active with the approved text",
          new["status"] == "active" and new["content"] == text and new["title"] == "Wallet rounding")
    check("tags and dependencies of both survive", new["tags"] == ["ledger", "money"]
          and new["depends_paths"] == ["src/billing.py"], str(new.get("depends_paths")))
    check("both old versions stay readable and point to the new one", all(
        o["status"] == "superseded" and o["superseded_by"] == done["new_id"] and "zebra" in
        o["content"] for o in (old1, old2)))
    check("nothing else was retired", _payload(store, d4)["status"] == "active")
    refused("applying twice", lambda: dream.apply(store, p, db), "already applied")
    refused("rejecting an applied one", lambda: dream.reject(p, "", db), "already applied")

    # stale
    p = propose("retire", [ids["old"]], replaced_by=ids["new"])
    store.update(ids["old"], title=None, tags=None,
                 content="The webhook sender retries five times, then gives up for good.")
    refused("a rewritten memory makes it stale", lambda: dream.apply(store, p, db), "Not applied")
    check("stale is recorded", dream.proposals(store, "my-app", "stale", db=db)["total"] == 1)
    p = propose("retire", [ids["gone"]])
    store.confirm(ids["gone"])
    listed = dream.proposals(store, "my-app", db=db)
    check("a later confirmation drops it from the queue", listed["total"] == 0
          and listed["dropped_as_stale"] == 1, str(listed))
    refused("and it cannot be applied", lambda: dream.apply(store, p, db), "already stale")

    # the other actions
    p = propose("retire", [ids["gone"]], "the queue module was removed")
    dream.apply(store, p, db)
    check("retire keeps the text and the reason", _payload(store, ids["gone"])["status"]
          == "superseded" and "drain_queue" in _payload(store, ids["gone"])["content"]
          and _payload(store, ids["gone"])["retired_reason"] == "the queue module was removed")
    dream.apply(store, propose("confirm", [ids["new"]]), db)
    check("confirm stamps verified_at", bool(_payload(store, ids["new"]).get("verified_at")))
    dream.apply(store, propose("update", [ids["new"]], title="Webhook retries: nine"), db)
    check("a title-only update keeps the id",
          _payload(store, ids["new"])["title"] == "Webhook retries: nine")
    done = dream.apply(store, propose("update", [ids["vendor"]],
                                      content="The SMS vendor charges thirty paise a message."), db)
    check("an update writes a new version", _payload(store, done["new_id"])["content"]
          .endswith("thirty paise a message.")
          and _payload(store, ids["vendor"])["superseded_by"] == done["new_id"])


def test_crashes(tmp: Path) -> None:
    root, db = tmp / "repo", tmp / "p.sqlite"
    root.mkdir()
    store = _store(root)
    text = "One page about the cache: it is warmed at boot and dropped on deploy."

    def trio(n: int) -> list[str]:
        return [_add(store, f"Cache note {n}{c}", f"Cache fact number {n}{c}: warmed at boot, "
                     f"dropped on deploy.") for c in "abc"]

    def broken(target, name: str, on_call: int, exc: BaseException):
        """Fail the nth call of target.name, then restore it."""
        real, calls = getattr(target, name), []

        def fake(*a, **kw):
            calls.append(1)
            if len(calls) == on_call:
                setattr(target, name, real)
                raise exc
            return real(*a, **kw)
        setattr(target, name, fake)

    def crash_then_resume(label: str, n: int, target, name: str, on_call: int,
                          left: str) -> None:
        ids = trio(n)
        p = dream.propose(store, "my-app", "merge", ids, "same fact three times", "Cache", text,
                          db=db)["proposal"]
        broken(target, name, on_call, KeyboardInterrupt())
        try:
            dream.apply(store, p, db)
            check(f"{label}: crashed", False)
        except KeyboardInterrupt:
            pass
        rows = dream.proposals(store, "my-app", db=db)["proposals"]
        check(f"{label}: left {left}", [r.get("status", "pending") for r in rows] == [left],
              str(rows))
        done = dream.apply(store, p, db)
        news = [str(q.id) for q in store.client.scroll("memory", limit=200)[0]
                if q.payload.get("supersedes") == ids[0]]
        old = [_payload(store, i) for i in ids]
        check(f"{label}: finished exactly once", news == [done["new_id"]]
              and all(o["status"] == "superseded" and o["superseded_by"] == news[0]
                      for o in old), str((news, old)))

    crash_then_resume("before any write", 1, store.embedder, "embed_documents", 1, "pending")
    crash_then_resume("old marked, new not written", 2, store.client, "upsert", 1, "applying")
    crash_then_resume("new written, back-link missing", 3, store.client, "set_payload", 2,
                      "applying")
    crash_then_resume("second member not retired", 4, store.client, "set_payload", 4, "applying")

    # The process died: nobody cleared the lease.
    ids = trio(5)
    p = dream.propose(store, "my-app", "retire", ids, "no cache any more", db=db)["proposal"]
    with dream._db(db) as conn:
        conn.execute("UPDATE proposals SET status='applying', lease_until=9e12 WHERE status="
                     "'pending'")
    refused("a second session cannot apply it at the same time",
            lambda: dream.apply(store, p, db), "being applied right now")
    refused("nor reject it", lambda: dream.reject(p, "", db), "partly applied")
    store.retire(ids[0], reason="no cache any more")  # what the dead process got done
    store.update(ids[1], title=None, tags=None,
                 content="Cache fact rewritten by another session while this one was dead.")
    with dream._db(db) as conn:
        conn.execute("UPDATE proposals SET lease_until=0 WHERE status='applying'")
    refused("a memory rewritten meanwhile is left alone",
            lambda: dream.apply(store, p, db), "left alone")
    check("and the proposal is closed",
          dream.proposals(store, "my-app", db=db)["total"] == 0)


# -------------------------------------------------------------- status + tools
def test_status_line(tmp: Path) -> None:
    db = tmp / "p.sqlite"
    store = _store(tmp)
    monday = date.today() + timedelta(days=28 - date.today().weekday())

    def line(day: date = monday) -> str | None:
        return dream.status_line("my-app", store.client, db, day)

    keep = _add(store, "Something", "A memory with enough text to be stored at all, yes.")
    check("a small project is left in peace", line() is None)
    vec = _Embedder().embed_documents(["x"])[0]
    store.client.upsert("memory", [models.PointStruct(
        id=n, vector={"dense": vec}, payload={
            "project": "my-app", "status": "active", "memory_type": "bug",
            "created_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()})
        for n in range(1, 61)], wait=True)
    check("never run", line() == "memory consolidation has not run yet; 61 memories", str(line()))
    check("one day a week only", line(monday + timedelta(days=1)) is None)
    dream.propose(store, "my-app", "keep", [keep], "nothing wrong with it", db=db)
    check("since the last run", (line() or "").endswith("60 new memories since"), str(line()))
    check("not within two weeks of a run", line(date.today()) is None)
    dream.propose(store, "my-app", "confirm", [keep], "checked in the code", db=db)
    check("a queue shows every day", line(monday + timedelta(days=1))
          == "1 memory proposal awaits approval (list_proposals)", str(line()))
    check("a broken client is silent", dream.status_line("empty", object(), db, monday) is None)


def test_tools(tmp: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    app = FastMCP("t", log_level="ERROR")
    store = _store(tmp)
    dream.register(lambda **kw: app.tool(structured_output=False, **kw), lambda fn: fn, store)
    tools = {t.name: t.model_dump(by_alias=True) for t in asyncio.run(app.list_tools())}
    check("the five tools", set(tools) == {
        "consolidation_candidates", "propose_memory_change", "list_proposals", "apply_proposal",
        "reject_proposal"})
    check("apply always asks a person", tools["apply_proposal"]["_meta"]
          == {"anthropic/requiresUserInteraction": True}
          and tools["apply_proposal"]["annotations"]["destructiveHint"] is True)
    check("and only apply does", not any(t["_meta"] for n, t in tools.items()
                                         if n != "apply_proposal"))
    out = asyncio.run(app.call_tool("list_proposals", {"project": "nope"}))
    check("unknown project is refused", "REJECTED" in str(out))


def main() -> int:
    print(f"dream tests ({LAB or 'no services required'})\n")
    for t in (test_grouping, test_candidates, test_proposals, test_crashes, test_status_line,
              test_tools):
        print(t.__name__)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            # No test may reach the machine's own proposals.
            dream.localdb.DB_PATH = Path(tmp) / "default.sqlite"
            try:
                t(Path(tmp)) if t.__code__.co_argcount else t()
            except Exception as exc:  # a crash is a failure, not an abort
                import traceback

                traceback.print_exc()
                check(f"{t.__name__} raised {type(exc).__name__}", False, str(exc))
    print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'All checks passed.'}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
