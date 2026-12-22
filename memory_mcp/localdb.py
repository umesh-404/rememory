"""Small local state that is NOT knowledge: file claims and reserved ids.

Kept in SQLite under data/ rather than in Qdrant because it needs things a
vector store does not give: atomic check-and-set across several processes
(each MCP client launches its own server, so parallel agents are parallel
processes) and cheap expiry. BEGIN IMMEDIATE takes SQLite's write lock up
front, which makes "is it free? then take it" one indivisible step -- the
whole point of a claim or a reservation.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "rememory-local.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
    project   TEXT NOT NULL,
    path      TEXT NOT NULL,
    agent     TEXT NOT NULL,
    note      TEXT NOT NULL DEFAULT '',
    claimed_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (project, path)
);
CREATE TABLE IF NOT EXISTS reservations (
    project   TEXT NOT NULL,
    sequence  TEXT NOT NULL,
    number    INTEGER NOT NULL,
    agent     TEXT NOT NULL DEFAULT '',
    note      TEXT NOT NULL DEFAULT '',
    reserved_at REAL NOT NULL,
    PRIMARY KEY (project, sequence, number)
);
CREATE TABLE IF NOT EXISTS claim_owners (
    project    TEXT NOT NULL,
    path       TEXT NOT NULL,
    agent      TEXT NOT NULL,
    session_id TEXT NOT NULL,
    agent_id   TEXT NOT NULL DEFAULT '',
    tree       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project, path, agent, session_id, agent_id)
);
CREATE TABLE IF NOT EXISTS session_seen (
    session_id TEXT NOT NULL,
    item       TEXT NOT NULL,
    seen_at    REAL NOT NULL,
    PRIMARY KEY (session_id, item)
);
"""

SEEN_DAYS = 14


@contextmanager
def connect(path: Path | None = None):
    db = Path(path or DB_PATH)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=15, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        yield conn
    finally:
        conn.close()


@contextmanager
def write_txn(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def norm_path(p: str) -> str:
    """Claims compare repo-relative POSIX paths; accept what agents type."""
    p = p.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


# ------------------------------------------------------------------- claims
def claim(project: str, agent: str, paths: list[str], *, note: str = "",
          ttl_minutes: int = 120, force: bool = False, db: Path | None = None) -> dict:
    """Claim paths for `agent`. Paths held (unexpired) by another agent are
    reported as conflicts and NOT taken unless force=True. Re-claiming your
    own path just extends it. A claimed directory covers everything under it."""
    now = time.time()
    expires = now + max(1, ttl_minutes) * 60
    wanted = [norm_path(p) for p in paths if p and p.strip()]
    granted, conflicts = [], []
    with connect(db) as conn, write_txn(conn):
        conn.execute("DELETE FROM claims WHERE expires_at < ?", (now,))
        rows = conn.execute(
            "SELECT path, agent, note, expires_at FROM claims WHERE project = ?", (project,)
        ).fetchall()
        for path in wanted:
            clash = next((r for r in rows if r[1] != agent and _overlaps(r[0], path)), None)
            if clash and not force:
                conflicts.append({"path": path, "held_by": clash[1], "held_path": clash[0],
                                  "note": clash[2],
                                  "minutes_left": round((clash[3] - now) / 60)})
                continue
            conn.execute(
                "INSERT INTO claims (project, path, agent, note, claimed_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(project, path) DO UPDATE SET "
                "agent=excluded.agent, note=excluded.note, claimed_at=excluded.claimed_at, "
                "expires_at=excluded.expires_at",
                (project, path, agent, note, now, expires),
            )
            granted.append(path)
        _drop_orphans(conn)
    return {"granted": granted, "conflicts": conflicts,
            "expires_in_minutes": max(1, ttl_minutes)}


def release(project: str, agent: str, paths: list[str] | None = None,
            db: Path | None = None) -> int:
    """Release this agent's claims (all of them when paths is empty)."""
    with connect(db) as conn, write_txn(conn):
        if paths:
            n = 0
            for p in paths:
                n += conn.execute(
                    "DELETE FROM claims WHERE project=? AND agent=? AND path=?",
                    (project, agent, norm_path(p)),
                ).rowcount
        else:
            n = conn.execute(
                "DELETE FROM claims WHERE project=? AND agent=?", (project, agent)
            ).rowcount
        _drop_orphans(conn)
    return n


def list_claims(project: str, paths: list[str] | None = None,
                db: Path | None = None) -> list[dict]:
    now = time.time()
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT path, agent, note, claimed_at, expires_at FROM claims "
            "WHERE project = ? AND expires_at >= ? ORDER BY claimed_at",
            (project, now),
        ).fetchall()
    wanted = [norm_path(p) for p in paths or []]
    out = []
    for path, agent, note, claimed, expires in rows:
        if wanted and not any(_overlaps(path, w) for w in wanted):
            continue
        out.append({"path": path, "agent": agent, "note": note,
                    "claimed_minutes_ago": round((now - claimed) / 60),
                    "minutes_left": round((expires - now) / 60)})
    return out


def _overlaps(a: str, b: str) -> bool:
    return a == b or b.startswith(a + "/") or a.startswith(b + "/")


# ---------------------------------------------------------- who holds a claim
# A claim names its agent as the model chose to ("emails-agent"); a hook only
# knows the client's session and subagent ids. claim_owners joins the two, by
# (project, path, agent), so a claim taken over by another name leaves its old
# owner row matching nothing. Claims from clients without hooks have no row.
def _drop_orphans(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM claim_owners WHERE NOT EXISTS (SELECT 1 FROM claims c WHERE "
                 "c.project = claim_owners.project AND c.path = claim_owners.path "
                 "AND c.agent = claim_owners.agent)")


def own_claims(project: str, agent: str, paths: list[str], session_id: str,
               agent_id: str = "", tree: str = "", db: Path | None = None) -> None:
    """Record that this session/subagent holds `agent`'s claims on `paths`
    (those it was refused are held under another name, and stay out). `tree`
    is the checkout it works in."""
    with connect(db) as conn, write_txn(conn):
        for path in paths:
            conn.execute(
                "INSERT OR REPLACE INTO claim_owners "
                "SELECT project, path, agent, ?, ?, ? FROM claims "
                "WHERE project = ? AND path = ? AND agent = ?",
                (session_id, agent_id, tree, project, norm_path(path), agent))


def claim_owners(project: str, db: Path | None = None) -> dict[tuple[str, str], list[tuple]]:
    """{(path, agent): [(session_id, agent_id, tree), ...]}"""
    owners: dict[tuple[str, str], list[tuple]] = {}
    with connect(db) as conn:
        for path, agent, *who in conn.execute(
                "SELECT path, agent, session_id, agent_id, tree FROM claim_owners "
                "WHERE project = ?", (project,)):
            owners.setdefault((path, agent), []).append(tuple(who))
    return owners


def release_owned(session_id: str, agent_id: str | None = None, db: Path | None = None) -> int:
    """Release what a finished subagent (or, without agent_id, a finished
    session and all its subagents) still holds, unless someone else working
    under the same name holds it too."""
    who, args = "session_id = ?", [session_id]
    if agent_id is not None:
        who, args = who + " AND agent_id = ?", [session_id, agent_id]
    with connect(db) as conn, write_txn(conn):
        held = conn.execute(
            f"SELECT DISTINCT project, path, agent FROM claim_owners WHERE {who}", args).fetchall()
        conn.execute(f"DELETE FROM claim_owners WHERE {who}", args)
        return sum(conn.execute(
            "DELETE FROM claims WHERE project = ?1 AND path = ?2 AND agent = ?3 AND NOT EXISTS "
            "(SELECT 1 FROM claim_owners WHERE project = ?1 AND path = ?2 AND agent = ?3)",
            row).rowcount for row in held)


# ------------------------------------------------- what a session was told
def first_time(session_id: str, items: list[str], db: Path | None = None) -> list[str]:
    """The items this session has not been given yet, now marked as given."""
    now = time.time()
    with connect(db) as conn, write_txn(conn):
        conn.execute("DELETE FROM session_seen WHERE seen_at < ?", (now - SEEN_DAYS * 86400,))
        return [i for i in items if conn.execute(
            "INSERT OR IGNORE INTO session_seen VALUES (?, ?, ?)",
            (session_id, i, now)).rowcount]


def seen(session_id: str, db: Path | None = None) -> list[str]:
    with connect(db) as conn:
        return [r[0] for r in conn.execute(
            "SELECT item FROM session_seen WHERE session_id = ? ORDER BY seen_at", (session_id,))]


def forget_seen(session_id: str, db: Path | None = None) -> None:
    """After a compaction the injected text is gone from the context."""
    with connect(db) as conn:
        conn.execute("DELETE FROM session_seen WHERE session_id = ?", (session_id,))


# ------------------------------------------------------------- reservations
def reserve(project: str, sequence: str, floor: int, *, agent: str = "", note: str = "",
            db: Path | None = None) -> int:
    """Atomically reserve the next number above BOTH `floor` (the highest one
    already used in the repo) and every earlier reservation."""
    with connect(db) as conn, write_txn(conn):
        row = conn.execute(
            "SELECT MAX(number) FROM reservations WHERE project=? AND sequence=?",
            (project, sequence),
        ).fetchone()
        number = max(int(floor), int(row[0] or 0)) + 1
        conn.execute(
            "INSERT INTO reservations (project, sequence, number, agent, note, reserved_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (project, sequence, number, agent, note, time.time()),
        )
    return number


def reservations(project: str, sequence: str, above: int = 0,
                 db: Path | None = None) -> list[dict]:
    """Reservations not yet visible in the repo (number > `above`)."""
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT number, agent, note, reserved_at FROM reservations "
            "WHERE project=? AND sequence=? AND number > ? ORDER BY number",
            (project, sequence, above),
        ).fetchall()
    return [{"number": n, "agent": a, "note": t,
             "reserved_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r))}
            for n, a, t, r in rows]
