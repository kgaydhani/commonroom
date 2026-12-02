# Common Room

Weekly subscription allowance expires unused, and one person has more projects than attention. Common Room turns the allowance into progress in proportion to how much you care about each project: a project attaches with a goal and a share of the week, and the room keeps it moving between conversations, across Claude and Codex, and keeps track of everything it owes.

It is for people who already use a coding agent every day and still work one conversation at a time.

- Why it exists, and what went wrong with v1: [docs/postmortem-v1.md](docs/postmortem-v1.md)
- How it works: [docs/design.md](docs/design.md) and [docs/design-v3.md](docs/design-v3.md)

## Setup
Run each command from a checkout of this repo (`python room.py ...`; after install, `room ...` is the same command).

1. Install: `python room.py install` (adds the plugin and status line to Claude Code and registers the beat)
2. Check: `python room.py doctor` (read-only first-run checks)
3. Uninstall: `python room.py uninstall` (puts back what install changed)

## Use
Each project plugs in with a `room.toml` and `.claude/agents/` in its own repo. Register it once, with its share of the week (the shares are the pie):

```
room projects add myproject /path/to/myproject --share 30
```

The beat runs every registered project. Every 15 minutes the scheduled heartbeat runs `room beat`: one pass over the registry that reads the meters, applies scheduled changes, and starts work for each project whose share, gate and breakers allow it. Adding, changing or removing a project takes effect on the next beat. There is no host project and nothing to repoint.

### `[heartbeat] commands`

A project's `room.toml` can list argv commands that `room tick` runs from the project folder on every beat, in order. In them `"{python}"` is the room's own interpreter: standard library only, so a project's code that needs its own packages can't rely on it; name the project's interpreter instead. Each exit code is recorded, and a command that exits non-zero `heartbeat_failures` times running (`ways/policy.toml`, 3) becomes a steward finding naming it and its last exit code; one success clears it.

The commands you run day to day:

```
room doctor                      # read-only first-run checks: tools, gh login, registry, each project's room.toml and roles
room init PATH [--goal "milestone"]   # write a starter room.toml and .claude/agents/ files into PATH (never overwrites; then run the `projects add` line it prints)
room projects                    # list the registered projects and their shares
room projects set myproject --share 40  # change a share or mode
room pie                         # each project's effective share and weekly standing
room status                      # goal, your queue, usage, runs, breakers
room usage                       # meter readings and gate verdicts
room attach myproject             # join a project and print its digest
room note myproject "text"       # leave the project a note in its inbox
room digest myproject            # rebuild and print the project's digest
room items myproject             # the project's open items on its board
room add myproject "title" --role researcher   # add an item (or --owner: a task for you)
room beat                        # one heartbeat over every registered project
room pause "why"                 # nothing new starts; running workers finish their job
room breaker reset               # clear a pause or a tripped breaker after reading the diagnosis
```

`room tap` is a Claude Code status-line command. It records your Claude rate limits on every response and prints a compact usage line.

The ledger lives at `~/.commonroom/room.sqlite3`.

## Develop
```
python -m unittest discover -s tests -v
```
The room builds its own improvements: this repo is a project with its own `room.toml`, and the beat starts work for it like any other registered project, on its own share of the allowance. Agents working here read [AGENTS.md](AGENTS.md) first. In short: work in a worktree outside the live checkout (see AGENTS.md), never in the live checkout, and never stop room processes. There is no CI here: the reviewer's tested approval is what merges a PR. See [docs/design.md](docs/design.md), "The room serves itself".
The core uses only the standard library. The optional `/usage` screen reader needs `pywinpty` and `pyte` (`uv pip install pywinpty pyte` into `.venv`).
