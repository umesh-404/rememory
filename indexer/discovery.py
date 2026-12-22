"""Walk a project and decide, for each file: index it or skip it, and as what.

The filters are ordered cheapest-first -- directory name, then filename, then
extension, then size, then content probe. A repo with a large node_modules is
rejected at the directory level, so we never stat the 200,000 files inside it.

Skips are counted by reason rather than silently swallowed. "Why isn't my file
in the index?" is the question you will actually ask, and `--explain` answers it
for a specific path.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pathspec

from .config import Config, Project

# Suppress the console window Windows would otherwise create for child
# processes. Everything here runs from background jobs and GUI processes.
_NO_WINDOW = {"creationflags": 0x08000000} if sys.platform == "win32" else {}


@dataclass(frozen=True)
class DiscoveredFile:
    path: Path  # absolute
    rel_path: str  # POSIX-style, relative to project root -- the stable id
    chunker: str  # code | docs | text
    language: str
    ts_language: str | None  # tree-sitter grammar name, if any
    doc_type: str | None  # readme | adr | openapi | ... (docs only)
    size: int
    mtime: float
    content_hash: str  # sha256 of bytes -- drives Phase 7 incremental updates


class Discovery:
    def __init__(self, config: Config, project: Project) -> None:
        self.cfg = config
        self.project = project
        self.skips: Counter[str] = Counter()
        self._ignore_dirs = set(config.discovery.ignore_dirs) | set(project.extra_ignore_dirs)
        self._respect_gitignore = config.discovery.respect_gitignore
        self._scoped_dirs = config.discovery.scoped_dirs
        self._skip_checkouts = (config.discovery.skip_nested_checkouts
                                and (project.root / ".git").exists())
        # Lazily-loaded .gitignore specs, keyed by the POSIX directory path
        # relative to the project root ("" = root). NESTED .gitignore files
        # are honoured with git's own precedence: a deeper file's verdict
        # overrides a shallower one's, and patterns are relative to the
        # directory holding the file. Root-only support quietly over-indexed
        # monorepos whose packages carry their own ignore rules.
        self._gitignore_specs: dict[str, pathspec.PathSpec | None] = {}
        # Stat cache: rel_path -> [mtime_ns, size, sha256]. A sync used to
        # read and hash EVERY file in the repo just to learn that almost
        # none changed; with the cache an unchanged file costs one stat().
        # Same trade-off git's index makes. Any mismatch falls back to a
        # full read, so a stale cache can cost time but never correctness.
        self._stat_cache: dict[str, list] = self._load_stat_cache()
        self._stat_seen: dict[str, list] = {}

    # ------------------------------------------------------------------ setup
    def _spec_for_dir(self, rel_dir: str) -> pathspec.PathSpec | None:
        """The parsed .gitignore living in `rel_dir` ("" = project root).

        We use `pathspec` rather than hand-rolling glob matching because
        .gitignore rules are deceptively subtle -- negation with `!`, anchoring
        with a leading `/`, directory-only patterns with a trailing `/`, and
        `**` spanning path separators. Reimplementing that is a well-known way
        to produce an index that is quietly missing files.
        """
        if rel_dir in self._gitignore_specs:
            return self._gitignore_specs[rel_dir]
        gi = self.project.root / rel_dir / ".gitignore" if rel_dir \
            else self.project.root / ".gitignore"
        spec: pathspec.PathSpec | None = None
        if gi.is_file():
            try:
                lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
                spec = pathspec.PathSpec.from_lines("gitwildmatch", lines)
            except OSError:
                spec = None
        self._gitignore_specs[rel_dir] = spec
        return spec

    def _gitignored(self, rel_posix: str, *, is_dir: bool = False) -> bool:
        """Is this path ignored, consulting every .gitignore on its ancestor
        chain? Shallow files are checked first and deeper files override --
        the same last-word-wins precedence git applies across files."""
        if not self._respect_gitignore:
            return False
        parts = rel_posix.split("/")
        ignored = False
        for i in range(len(parts)):
            spec = self._spec_for_dir("/".join(parts[:i]))
            if spec is None:
                continue
            sub = "/".join(parts[i:]) + ("/" if is_dir else "")
            verdict = spec.check_file(sub).include
            if verdict is not None:
                ignored = verdict
        return ignored

    # ------------------------------------------------------------------- walk
    def walk(self) -> list[DiscoveredFile]:
        found: list[DiscoveredFile] = []
        roots = (
            # '..' would walk outside the project and index it under ../ paths.
            [self.project.root / sub for sub in self.project.include_only
             if ".." not in Path(sub).parts and not Path(sub).is_absolute()]
            if self.project.include_only
            else [self.project.root]
        )

        for start in roots:
            if not start.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(start):
                # Pruning in place stops os.walk from descending. This is the
                # single most important performance decision in this module.
                dirnames[:] = [d for d in dirnames if d not in self._ignore_dirs]
                # os.walk already skips directory symlinks, but on Windows it
                # descends into junctions -- which can point anywhere.
                dirnames[:] = [d for d in dirnames
                               if not _is_link_dir(os.path.join(dirpath, d))]
                here = os.path.basename(dirpath)
                if here in self._scoped_dirs and Path(dirpath) != self.project.root:
                    dirnames[:] = [d for d in dirnames if d in self._scoped_dirs[here]]
                    filenames = []
                if self._skip_checkouts:
                    dirnames[:] = [d for d in dirnames
                                   if not _is_other_checkout(os.path.join(dirpath, d))]
                if self._respect_gitignore and dirnames:
                    # Prune gitignored directories too: correctness aside, a
                    # per-file check would still stat every file inside an
                    # ignored data/ or .uv-cache/ tree.
                    rel_dir = Path(os.path.relpath(dirpath, self.project.root)).as_posix()
                    prefix = "" if rel_dir == "." else rel_dir + "/"
                    dirnames[:] = [
                        d for d in dirnames
                        if not self._gitignored(prefix + d, is_dir=True)
                    ]

                rel_dir = Path(os.path.relpath(dirpath, self.project.root)).as_posix()
                prefix = "" if rel_dir == "." else rel_dir + "/"
                for filename in filenames:
                    full = Path(dirpath) / filename
                    # The walk already knows the relative path; resolve() per
                    # file was the single biggest cost of a sync on Windows.
                    result = self.classify(full, rel_hint=prefix + filename)
                    if result is not None:
                        found.append(result)

        if not self.project.include_only:
            self._save_stat_cache()
        return found

    # ------------------------------------------------------------ stat cache
    def _cache_path(self) -> Path:
        return (Path(__file__).resolve().parent.parent / "data" / "statcache"
                / f"{self.project.name}.json")

    def _load_stat_cache(self) -> dict[str, list]:
        import json

        try:
            data = json.loads(self._cache_path().read_text(encoding="utf-8"))
            if data.get("root") == str(self.project.root):
                return data.get("files") or {}
        except (OSError, ValueError, AttributeError):
            pass
        return {}

    def _save_stat_cache(self) -> None:
        import contextlib
        import json

        path = self._cache_path()
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"root": str(self.project.root),
                                       "files": self._stat_seen}), encoding="utf-8")
            tmp.replace(path)

    # --------------------------------------------------------------- classify
    def classify(self, path: Path, *, explain: bool = False,
                 rel_hint: str | None = None) -> DiscoveredFile | None:
        """Return a DiscoveredFile, or None with the reason recorded in .skips."""

        def skip(reason: str) -> None:
            self.skips[reason] += 1
            if explain:
                print(f"  SKIP  {path}  ->  {reason}")

        if rel_hint is not None and not path.is_symlink():
            rel = PurePosixPath(rel_hint)
        else:
            try:
                rel = path.resolve().relative_to(self.project.root.resolve())
            except ValueError:
                skip("outside project root")
                return None
        rel_posix = rel.as_posix()

        # any ignored directory anywhere in the path (covers --explain, where we
        # did not arrive via the pruned walk)
        if self._ignore_dirs.intersection(rel.parts[:-1]):
            skip("in ignored directory")
            return None

        # Same two rules the walk prunes by, for --explain.
        for i, part in enumerate(rel.parts[:-1]):
            if part in self._scoped_dirs and (
                    i + 2 >= len(rel.parts) or rel.parts[i + 1] not in self._scoped_dirs[part]):
                skip(f"agent scratch (only {part}/<{'|'.join(sorted(self._scoped_dirs[part]))}>)")
                return None
        if explain and self._skip_checkouts:
            for i in range(1, len(rel.parts)):
                if _is_other_checkout(str(self.project.root.joinpath(*rel.parts[:i]))):
                    skip("inside another git checkout")
                    return None

        name = path.name.lower()
        if name in self.cfg.discovery.ignore_files:
            skip("ignored filename (lock/meta file)")
            return None

        if any(name.endswith(sfx) for sfx in self.cfg.discovery.ignore_suffixes):
            skip("generated-file suffix")
            return None

        ext = path.suffix.lower()
        if ext in self.cfg.discovery.ignore_extensions:
            skip("binary/media extension")
            return None

        if self._gitignored(rel_posix):
            skip("matched .gitignore")
            return None

        try:
            stat = path.stat()
        except OSError:
            skip("unreadable")
            return None

        if stat.st_size == 0:
            skip("empty file")
            return None
        if stat.st_size > self.cfg.discovery.max_file_bytes:
            skip("exceeds max_file_bytes")
            return None

        spec = self._language_spec(path, ext)
        if spec is None:
            skip(f"unknown file type ({ext or 'no extension'})")
            return None

        cached = self._stat_cache.get(rel_posix)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            digest = cached[2]
        else:
            raw = self._read_bytes(path)
            if raw is None:
                skip("binary content")
                return None
            digest = hashlib.sha256(raw).hexdigest()
        self._stat_seen[rel_posix] = [stat.st_mtime_ns, stat.st_size, digest]

        return DiscoveredFile(
            path=path,
            rel_path=rel_posix,
            chunker=spec["chunker"],
            language=spec["language"],
            ts_language=spec.get("ts"),
            doc_type=self._doc_type(rel_posix) if spec["chunker"] == "docs" else None,
            size=stat.st_size,
            mtime=stat.st_mtime,
            content_hash=digest,
        )

    def _language_spec(self, path: Path, ext: str) -> dict[str, str] | None:
        """Map a file to its chunker+language, by extension or by exact name."""
        langs = self.cfg.languages
        if ext in langs:
            return langs[ext]

        # Files whose *name* carries the type, with no useful extension.
        by_name = {
            "dockerfile": {"chunker": "text", "language": "dockerfile"},
            "makefile": {"chunker": "text", "language": "make"},
            "caddyfile": {"chunker": "text", "language": "caddy"},
            ".env.example": {"chunker": "text", "language": "dotenv"},
            ".env.sample": {"chunker": "text", "language": "dotenv"},
            "license": {"chunker": "docs", "language": "text"},
        }
        return by_name.get(path.name.lower())

    def _doc_type(self, rel_posix: str) -> str:
        lowered = rel_posix.lower()
        base = lowered.rsplit("/", 1)[-1]
        for rule in self.cfg.doc_classification:
            pat = rule["pattern"]
            target = lowered if "/" in pat else base
            if fnmatch.fnmatch(target, pat):
                return rule["type"]
        return "guide"

    def _read_bytes(self, path: Path) -> bytes | None:
        """Read a file, rejecting binaries by CONTENT rather than by extension.

        Extensions lie in both directions: a `.txt` can hold a binary dump, and
        plenty of real config files have no extension at all. A NUL byte in the
        first block is the same heuristic git uses, and it is reliable in
        practice for UTF-8 text.
        """
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        probe = raw[: self.cfg.discovery.binary_probe_bytes]
        if b"\x00" in probe:
            return None
        try:
            probe.decode("utf-8")
        except UnicodeDecodeError:
            # A multi-byte character may straddle the probe boundary; only treat
            # it as binary if the whole file also fails to decode.
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                return None
        return raw


def git_commit(root: Path) -> str | None:
    """Current HEAD commit, or None if this is not a git repo.

    Stored per chunk so you can tell which revision a piece of knowledge came
    from -- and, later, diff two indexes. Absence is normal and not an error:
    not every project is under version control.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            # Without CREATE_NO_WINDOW, Windows gives this child its own console
            # window. It is called once per project on every sync -- including
            # the scheduled one every 30 minutes -- so a console flashed on
            # screen and vanished, repeatedly, for no visible reason.
            **_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def _is_other_checkout(path: str) -> bool:
    """A clone or a linked worktree -- not a submodule.

    All three hold a `.git`. A clone's is a folder; the other two have a file
    pointing into the owning repository: `.../worktrees/x` or `.../modules/x`.
    """
    git = os.path.join(path, ".git")
    if os.path.isdir(git):
        return True
    try:
        with open(git, encoding="utf-8", errors="replace") as fh:
            return "/worktrees/" in fh.read(4096).replace("\\", "/")
    except OSError:
        return False


def duplicate_report(project: str, *, share: float = 0.25, min_files: int = 200) -> str | None:
    """One line when much of a project's index is copies of its own files.

    Reads the stat cache the last sync left behind (path -> content hash), so
    it costs nothing. Copies split the ranking between identical chunks, and
    the wrong one can win.
    """
    import json

    cache = (Path(__file__).resolve().parent.parent / "data" / "statcache" / f"{project}.json")
    try:
        files = json.loads(cache.read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError):
        return None
    if len(files) < min_files:
        return None
    seen: set[str] = set()
    where: Counter[str] = Counter()
    # Shortest path first: the original usually sits higher than its copies.
    for rel in sorted(files, key=lambda r: (r.count("/"), r)):
        digest = files[rel][2]
        if digest in seen:
            where["/".join(rel.split("/")[:-1][:3]) or "."] += 1
        seen.add(digest)
    copies = sum(where.values())
    if copies < share * len(files):
        return None
    top = ", ".join(f"{d} ({n})" for d, n in where.most_common(3))
    return (f"{copies} of {len(files)} indexed files are exact copies of another, mostly in "
            f"{top}. Add such folders to extra_ignore_dirs in config/projects.yaml.")


def _is_link_dir(path: str) -> bool:
    try:
        return os.path.islink(path) or os.path.isjunction(path)
    except (OSError, AttributeError):
        return False
