# commit-changer

An MCP server for Claude that takes one of your repositories, lets Claude read the commit history
and diffs, write detailed commit messages, recreate the commits with the new messages, and force push.

**What is preserved:** file contents (the server checks that the HEAD tree is identical 1:1),
authors, committers, author and commit dates, commit order, merge commits, and tags (they are moved
to the new commits; annotated tags keep their tagger and date).

**What inevitably changes:** SHA hashes. In git, a commit hash is computed from its message among
other things, so the edited commit and every commit after it get new hashes. Commits *before* the
first edited one stay untouched. GPG/SSH signatures on recreated commits are lost.

## Installation (Windows)

```powershell
cd C:\OSPanel6\home\commit-changer
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium   # only needed for web screenshots
```

git must be in PATH. Create a GitHub token (fine-grained with `Contents: Read and write` access
to the repositories you need, or classic with the `repo` scope).

## Connecting to Claude

**Claude Code:**
```powershell
claude mcp add commit-changer -e GITHUB_TOKEN=ghp_xxx -- C:\OSPanel6\home\commit-changer\.venv\Scripts\python.exe C:\OSPanel6\home\commit-changer\server.py
```

**Claude Desktop** — `%APPDATA%\Claude\claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "commit-changer": {
      "command": "C:\\OSPanel6\\home\\commit-changer\\.venv\\Scripts\\python.exe",
      "args": ["C:\\OSPanel6\\home\\commit-changer\\server.py"],
      "env": { "GITHUB_TOKEN": "ghp_xxx" }
    }
  }
}
```

Clones are stored in `%USERPROFILE%\.commit-changer\repos` (override with `COMMIT_CHANGER_HOME`).
You can also pass the path to an existing local clone.

## Usage

Just tell Claude:

> Improve the commit messages in `myname/old-project`, in English, Conventional Commits.
> Show me the plan before rewriting.

Or use the built-in `improve_commit_messages` prompt.

| Tool | What it does |
|---|---|
| `list_my_repos` | your GitHub repositories |
| `prepare_repo` | clone / fetch |
| `list_commits` | paginated history with a `planned` flag |
| `get_commit_details` | original message, stat, diff |
| `set_commit_messages` | save new messages to the plan (history is not changed) |
| `get_plan` / `clear_plan` | view / clear the plan |
| `rewrite_history` | `dry_run=true` by default; creates `backup/<branch>-<timestamp>` |
| `push_rewritten` | `--force-with-lease`; without `confirm=true` it only previews |
| `undo_rewrite` | local rollback while not yet pushed |
| `rebuild_from_source` | batch mode for huge histories: regenerate a branch from an untouched source branch with messages from `*.jsonl` keyed by original SHA; tags moved, tag texts replaceable |

### Batch mode for huge histories

`rebuild.py` (also usable without MCP) regenerates a branch from an untouched source branch, e.g.
`original/default`, applying messages keyed by the **original** SHAs. Because the source never changes,
messages can be written in parts over weeks and re-applied each time. Commit headers are copied byte for
byte, objects are written directly (no process per commit: 84k commits in about 3 minutes), and every
recreated commit is checked against the source (tree, author, committer, dates).

```powershell
python rebuild.py C:\path\to\repo --source original/default --branch default `
    --messages notes\messages --tag-texts notes\builds --tags "build-*"           # dry run
python rebuild.py ... --apply                                                      # write + update refs
```

Previous ref values are kept under `refs/backup/<time>/`, the old→new map in `.git/rebuild-map-<time>.json`.

## Things to keep in mind

- Protected branches on GitHub (branch protection) block force push — temporarily disable protection.
- Other branches forked from the rewritten history will stay on the old commits (the server warns you).
  Rewrite them too or recreate them.
- Everyone who has a clone needs to run `git fetch && git reset --hard origin/<branch>` after the push.
- Links to old SHAs (in issues, PRs, CHANGELOG) will no longer point to commits. The old history
  remains in the local backup branch; `push_backup=true` pushes it to the server as well.
- Rollback after push: `git push --force origin backup/<branch>-<timestamp>:<branch>`.
