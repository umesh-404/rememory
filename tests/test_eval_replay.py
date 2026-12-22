"""Service-free tests for scripts/eval_replay.py: reading searches out of
transcripts, labelling them, and scoring. All transcripts here are made up.

    uv run tests/test_eval_replay.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import eval_replay as ev  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{f' -- {detail}' if detail else ''}")
    if not condition:
        failures.append(label)


MEM_A, MEM_B, MEM_C = (f"{x * 8}-1111-4111-8111-111111111111" for x in "abc")


class Transcript:
    """Writes the few fields of a Claude Code transcript that mining reads."""

    def __init__(self, cwd: Path) -> None:
        self.cwd, self.lines, self.turn, self.calls = str(cwd), [], 0, 0

    def _add(self, kind: str, content, **extra) -> None:
        self.lines.append(json.dumps(
            {"type": kind, "message": {"id": f"msg_{self.turn}", "content": content},
             "cwd": self.cwd, "timestamp": f"2026-01-01T00:{self.turn:02}:00.000Z", **extra},
            separators=(",", ":")))

    def user(self, text: str) -> None:
        self._add("user", text)

    def say(self, text: str) -> None:
        self.turn += 1
        self._add("assistant", [{"type": "text", "text": text}])

    def call(self, name: str, args: dict, result: str = "ok", same_turn: bool = False) -> None:
        self.turn += not same_turn
        self.calls += 1
        uid = f"toolu_{self.calls}"
        self._add("assistant", [{"type": "tool_use", "id": uid, "name": name, "input": args}])
        self._add("user", [{"type": "tool_result", "tool_use_id": uid, "content": result}])

    def search(self, query: str, hits: list, tool: str = "search_code", **extra) -> None:
        rows = [{"id": MEM_A if tool != "search_memory" else h, "score": 0.5, "project": "my-app",
                 "location": f"{h}:1-9", "content": "x = \"1\""} for h in hits]
        self.call(f"mcp__rememory__{tool}", {"query": query, "project": "my-app"},
                  json.dumps({"result": json.dumps(rows, indent=1)}), **extra)

    def mine(self, base: Path, root: Path) -> list[dict]:
        path = base / "session.jsonl"
        path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        return ev.mine_file(str(path), {"my-app": str(root)})["cases"]


def _project(base: Path) -> Path:
    root = base / "my-app"
    for name in ("api/router.py", "api/billing.py", "api/unrelated.py", "web/router_view.ts"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")
    return root


def _refs(case: dict) -> dict:
    return {t["ref"]: t["inside"] for t in case["targets"]}


# ------------------------------------------------------------------- parsing
def test_result_formats() -> None:
    rows = [{"id": MEM_A, "location": "a.py:1-2"}, {"id": MEM_B, "location": "b.py:3-4"}]
    want = [("a.py:1-2", MEM_A), ("b.py:3-4", MEM_B)]
    text = json.dumps(rows, indent=1)
    shapes = {
        "indented list": text,
        "compact list": json.dumps(rows, separators=(",", ":")),
        "results + note": json.dumps({"note": "re-synced", "results": rows}),
        "result wrapper": json.dumps({"result": text}),
        "wrapped results": json.dumps({"result": json.dumps({"note": "n", "results": rows})}),
        "truncated preview": "<persisted-output>\nPreview:\n"
                             + json.dumps({"result": text})[:-6],
    }
    for name, shape in shapes.items():
        got = ev.parse_results(shape)
        check(f"parses {name}", [(r["location"], r["id"]) for r in got or ()] == want, str(got))
    check("an empty search is an empty list, not a failure",
          ev.parse_results("No results. Try broader wording.") == []
          and ev.parse_results(json.dumps({"result": "No results."})) == [])
    check("an outage is not a search result", ev.parse_results("SERVICE DOWN (Qdrant): x") is None)
    with tempfile.TemporaryDirectory() as tmp:
        saved = Path(tmp) / "big.txt"
        saved.write_text(json.dumps({"result": text}), encoding="utf-8")
        body = ev.result_text(f"Error: result exceeds maximum. Output has been saved to {saved}.\n")
        check("follows the overflow file", len(ev.parse_results(body) or ()) == 2)


def test_shell_files() -> None:
    def names(command: str) -> list[str]:
        return ev.shell_files(command, "/work/my-app")[0]

    def at(*paths: str) -> list[str]:
        return [ev._join("/work/my-app", p) for p in paths]

    check("sed/cat/grep on a file are looks at it",
          names("sed -n 1,9p api/router.py | head; cat 'web/a b.ts'")
          == at("api/router.py", "web/a b.ts"))
    check("cd is followed", names("cd api && grep -n 'x|y' router.py") == at("api/router.py"))
    check("running or staging a file is not",
          names("git add api/router.py && pytest tests/test_a.py; ruff check b.py") == [])
    check("git show REV:path is", names("git show main:api/router.py") == at("api/router.py"))
    check("a heredoc body is not a file list",
          names("cat <<'E' > n.md\ncat api/router.py\nE") == [])
    if os.name == "nt":
        check("Git Bash drive paths", ev._join("C:/x", "/d/my-app/a.py") == "d:/my-app/a.py")


# ------------------------------------------------------------------ labelling
def test_code_labels() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        root = _project(base)

        t = Transcript(root)
        t.search("how does the router pick an agent", ["api/router.py", "api/billing.py"])
        t.call("Bash", {"command": "sed -n 1,40p api/router.py"})
        t.call("Read", {"file_path": str(root / "web" / "router_view.ts")})
        t.call("Read", {"file_path": str(root / "api" / "unrelated.py")})
        t.call("Read", {"file_path": str(base / "elsewhere.py")})
        case = t.mine(base, root)[0]
        check("opened from the results = inside, opened from elsewhere = outside",
              _refs(case) == {"api/router.py": True, "web/router_view.ts": False,
                              "api/unrelated.py": False}, str(case["targets"]))
        check("an outside file is related only when its name matches the query",
              {x["ref"]: x["related"] for x in case["targets"]}
              == {"api/router.py": True, "web/router_view.ts": True, "api/unrelated.py": False})
        check("results and wait are recorded",
              case["results"] == ["api/router.py", "api/billing.py"] and case["ms"] == 0)

        t = Transcript(root)
        t.user("Please fix api/billing.py")
        t.search("billing", ["api/router.py"])
        t.call("Read", {"file_path": str(root / "api" / "billing.py")})
        check("a file the agent already knew is not a miss", _refs(t.mine(base, root)[0]) == {})

        t = Transcript(root)
        t.search("router", ["api/unrelated.py"])
        for _ in range(ev.WINDOW):
            t.say("thinking")
        t.call("Read", {"file_path": str(root / "api" / "router.py")})
        check("too late does not count", _refs(t.mine(base, root)[0]) == {})

        t = Transcript(root)
        t.search("router choice agent", ["api/unrelated.py"])
        t.search("agent router choice code", ["api/router.py"])
        t.call("Read", {"file_path": str(root / "api" / "router.py")})
        first, second = t.mine(base, root)
        check("found by the rephrased query: a miss for the first, a hit for the second",
              first["targets"][0]["via"] == "rephrase" and _refs(first) == {"api/router.py": False}
              and _refs(second) == {"api/router.py": True})

        t = Transcript(root)
        t.search("router", ["api/unrelated.py"])
        t.search("invoice totals", ["api/billing.py"], same_turn=True)
        t.call("Read", {"file_path": str(root / "api" / "billing.py")})
        first, second = t.mine(base, root)
        check("another topic's hit is not this search's miss",
              _refs(first) == {} and _refs(second) == {"api/billing.py": True})


def test_paths() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        root = _project(base)
        copy = root / ".claude" / "worktrees" / "lane-1"
        check("a worktree copy maps to the main tree",
              ev.project_path(f"{copy}/api/router.py", str(root), str(copy)) == "api/router.py")
        check("a file that only exists in the copy is dropped",
              ev.project_path(f"{copy}/api/new.py", str(root), str(copy)) is None)
        old = base / "old-name"  # the project folder before it was renamed
        check("a renamed project folder still resolves",
              ev.project_path("api/router.py", str(root), str(old)) == "api/router.py")


def test_memory_labels() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        t = Transcript(base)
        t.search("why sqlite", [MEM_A, MEM_B], tool="search_memory")
        t.call("mcp__other-name__get_memory", {"memory_id": MEM_C})
        t.say(f"Memory {MEM_B[:8]} already settled this.")
        case = t.mine(base, base)[0]
        check("cited = inside, fetched from elsewhere = outside",
              _refs(case) == {MEM_B[:8]: True, MEM_C[:8]: False}, str(case["targets"]))
        t = Transcript(base)
        t.call("mcp__vendor__search_docs", {"query": "q"}, "[]")
        check("another server's search_docs is ignored", t.mine(base, base) == [])


def test_definition_lookup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        root = _project(base)
        t = Transcript(root)
        t.search("x", [])
        t.call("Bash", {"command": 'grep -rn "def pick_agent" .'},
               "./api/router.py:12:def pick_agent(call):\n./api/billing.py:3:  pick_agent(x)")
        got = [c for c in t.mine(base, root) if c["query"] == "pick_agent"]
        check("a definition grep names its own answer",
              len(got) == 1 and _refs(got[0]) == {"api/router.py": False}, str(got))


def test_incremental() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        logs, out, root = base / "logs", base / "out", _project(base)
        logs.mkdir()
        t = Transcript(root)
        t.search("router", ["api/router.py"])
        t.call("Read", {"file_path": str(root / "api" / "router.py")})
        t.mine(logs, root)
        roots = {"my-app": str(root)}
        first = ev.mine(logs, out, roots, 1)
        again = ev.mine(logs, out, roots, 1)
        check("unchanged transcripts are not re-read", (first["read"], again["read"]) == (1, 0))
        (logs / "resumed.jsonl").write_bytes((logs / "session.jsonl").read_bytes())
        (logs / "session.jsonl").unlink()
        ev.mine(logs, out, roots, 1)
        check("a deleted transcript keeps its cases; a resumed copy adds no duplicate",
              len(ev.load_cases(out)) == 1)


# -------------------------------------------------------------------- scoring
def test_scoring() -> None:
    m = ev.metrics([1, None])
    check("one of two targets on top", (m["top"], m["r1"], m["mrr"]) == (1.0, 0.5, 1.0))
    m = ev.metrics([3])
    check("third place", (m["top"], m["r1"], m["r5"], round(m["mrr"], 3), m["ndcg"])
          == (0.0, 0.0, 1.0, 0.333, 0.5))
    check("nothing found scores zero", not any(ev.metrics([None]).values()))
    check("query kinds", [ev.query_kind(q) for q in
                          ("CallRouter", "pick_agent helper", "how are calls routed")]
          == ["identifier", "identifier", "text"])
    check("a configuration from the command line",
          ev.parse_config("wide:candidates=30,rerank=false,mode=x")
          == ("wide", {"candidates": 30, "rerank": False, "mode": "x"}))

    same = ev.paired([(str(i), 0.5, 0.5) for i in range(20)])
    better = ev.paired([(str(i), 0.2, 0.8) for i in range(20)])
    one_agent = ev.paired([("a", 0.0, 1.0)] * 6 + [("b", 1.0, 0.0)] * 6)
    check("no change is no difference", ev.verdict(same) == "no clear difference")
    check("a consistent gain is called better", ev.verdict(better) == "better")
    check("two agents who disagree prove nothing",
          one_agent["low"] == -1.0 and one_agent["high"] == 1.0)

    def run(rank: int) -> dict:
        score = {"ranks": [rank], **ev.metrics([rank]), "ms": 1.0, "chars": 210, "degraded": False}
        return {"configs": {"x": {}}, "rows": [
            {"uid": "u", "session": "s", "query": "the query", "segment": "code",
             "kind": "text", "labels": ["inside"], "by": {"x": score}}]}

    text = ev.compare(run(1), run(2), "x", "x")
    check("compare lists the query that got worse", "[1] -> [2]  [code] the query" in text)
    check("the table prints", "R@10" in ev.table(run(1)["rows"], ["x"]))


def main() -> int:
    for t in (test_result_formats, test_shell_files, test_code_labels, test_paths,
              test_memory_labels, test_definition_lookup, test_incremental, test_scoring):
        print(t.__name__)
        try:
            t()
        except Exception as exc:  # a crash is a failure, not an abort
            import traceback

            traceback.print_exc()
            check(f"{t.__name__} raised {type(exc).__name__}", False, str(exc))
    print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'All checks passed.'}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
