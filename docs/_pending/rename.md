## README

(tools table) `rename_project` | Rename a project, point it at a moved folder, or both; memories and index come along

### Renaming or moving a project

Tell your assistant ("this project is now called new-app and lives in
D:\\code\\new-app"), press **Rename** or **Move** in the app, or run:

    uv run python -m memory_mcp.projects rename my-app --name new-app --root D:\code\new-app

Memories, the index, file claims, reserved ids and the git hooks follow in
seconds (8 s for 100,000 chunks); nothing is re-embedded. The old name keeps working,
so a CLAUDE.md or an older note that mentions it still reaches the project.
rememory does not move your files: move the folder first.

Sessions that are already open notice the change by themselves. The exception
is a session started before rememory had this feature: restart it, because it
searches under the old name and finds nothing there.

## ARCHITECTURE

- **A project's name is data.** It is a field on every chunk and memory, a
  column in the SQLite tables, part of the file names in `data/statcache` and
  `data/testmap`, and an argument in the git hooks. `memory_mcp/projects.py`
  owns the registry and changes all of them. The registry is written first and
  `settle()` moves the data; every sync settles again, so an interrupted rename
  finishes itself and late writes under the old name are picked up. Former
  names stay in `aliases` (`Config.resolve`), former folders in `former_roots`.
- Point ids still contain the name a chunk was first indexed under, so nothing
  may derive an id to find a point; look points up by payload.
- `sync_index` never passes off a job someone else started as its own result:
  that job may have read the files before the caller's last edit.
