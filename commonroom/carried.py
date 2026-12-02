"""Glance 2 (commonroom#586, docs/layer.md): per week, how much of the owner's usage goes on carrying context, and how
many of his tool calls land in another place's folder. Both should fall. Read-only and text-free: of each transcript
line it reads the time, the session id, the `cwd`, the message id, the token counts and the paths a tool call names.
It never keeps or returns message text. Room workers' lines (anything in a registered project's worker worktrees) are
left out: this is his own usage."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from commonroom import places, registry, sessions

WEEKS = 4
PATH_KEYS = ("file_path", "path", "notebook_path")
_cache: dict = {}   # transcript key -> (size, mtime, calls, tools); held only in this process

HOW_CONTEXT = ("Cache-read tokens over all input tokens (fresh input, cache writes and cache reads) of the assistant calls "
               "in his sessions that week; each call counted once.")
LEAVES_CONTEXT = ("Output tokens, and the work of room workers. It is a share of tokens, not of what the allowance charges "
                  "for them, which weights each kind differently.")
HOW_FOREIGN = ("Of the tool calls that name a path (file_path, path or notebook_path), the share whose path is inside a "
               "place or project folder other than the one the session started in. Relative paths are taken from the "
               "session's folder.")
LEAVES_FOREIGN = ("Reads that leave no path: shell commands, searches with no folder, and anything a tool did on its own. "
                  "Sessions started in no known place or project folder, and paths in no known place, are not counted.")


def week_start(at: float) -> float:
    """Local midnight on the Monday of the week holding `at`."""
    d = datetime.fromtimestamp(at)
    return (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _read(path: Path):
    """({message id: [at, cache read, all input]}, [(at, cwd, tool path)]) of one transcript."""
    calls: dict = {}
    tools: list = []
    seen = set()
    try:
        handle = open(path, "rb")
    except OSError:
        return calls, tools
    with handle:
        for raw in handle:
            if b'"assistant"' not in raw:
                continue
            try:
                line = json.loads(raw)
                if line.get("type") != "assistant":
                    continue
                message = line["message"]
                at = datetime.fromisoformat(line["timestamp"]).timestamp()
                cwd = line["cwd"]
                usage = message.get("usage") or {}
                counts = [int(usage.get(k) or 0) for k in sessions.CONTEXT_KEYS]
                if not isinstance(cwd, str) or not cwd:
                    continue
                mid = message.get("id") or f"{path}:{len(calls)}"
                old = calls.get(mid)
                calls[mid] = [at, cwd, max(counts[2], old[2] if old else 0), max(sum(counts), old[3] if old else 0)]
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") not in seen:
                        seen.add(block.get("id"))
                        given = block.get("input") or {}
                        found = next((given[k] for k in PATH_KEYS if isinstance(given.get(k), str) and given[k]), None)
                        tools.append((at, cwd, found))
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                continue
    return calls, tools


def _figure(base: dict, how: str, leaves: str) -> dict:
    return base | {"how": how, "leaves_out": leaves}


def weekly(now: float, reg=None, projects_dir: Path | None = None, place_data: dict | None = None) -> dict:
    """{"context": {...}, "foreign": {...}}: each with `how`, `leaves_out` and `weeks`, newest first, one row per week
    with the week's start, the two counts and the share (None when the week has nothing to divide)."""
    reg = reg if reg is not None else registry.load(check=False)
    data = place_data if place_data is not None else places.load()
    weeks = [week_start(week_start(now) - i * 7 * 86400 + 43200) for i in range(WEEKS)]   # newest first
    first = weeks[-1]
    roots = [sessions.path_key(p.path) for p in reg.projects.values()] + list(data["places"])
    workers = places._worktree_roots(reg)
    ctx: dict = {}
    frn: dict = {}
    keys: dict = {}

    def key(p):
        if p not in keys:
            keys[p] = sessions.path_key(p)
        return keys[p]

    for path in sessions._transcripts(projects_dir or sessions.default_dir(), first):
        k = sessions.path_key(path)
        try:
            st = path.stat()
        except OSError:
            continue
        hit = _cache.get(k)
        if not hit or hit[:2] != (st.st_size, st.st_mtime):
            hit = (st.st_size, st.st_mtime, *_read(path))
            _cache[k] = hit
        _, _, calls, tools = hit
        for at, cwd, cr, total in calls.values():
            if at < first or at > now or sessions._within(key(cwd), workers):
                continue
            w = ctx.setdefault(week_start(at), [0, 0])
            w[0] += cr
            w[1] += total
        for at, cwd, given in tools:
            if given is None or at < first or at > now:
                continue
            here = key(cwd)
            if sessions._within(here, workers):
                continue
            home = sessions._within(here, roots)
            if home is None:
                continue
            target = given if os.path.isabs(given) else os.path.join(cwd, given)
            there = sessions._within(key(target), roots)
            w = frn.setdefault(week_start(at), [0, 0])
            w[1] += 1
            if there is not None and there != home:
                w[0] += 1
    def rows(table, a, b):
        return [{"week": w, a: table.get(w, [0, 0])[0], b: table.get(w, [0, 0])[1],
                 "share": (table[w][0] / table[w][1]) if table.get(w, [0, 0])[1] else None} for w in weeks]

    return {"context": _figure({"weeks": rows(ctx, "cache_read", "input")}, HOW_CONTEXT, LEAVES_CONTEXT),
            "foreign": _figure({"weeks": rows(frn, "foreign", "calls")}, HOW_FOREIGN, LEAVES_FOREIGN)}
