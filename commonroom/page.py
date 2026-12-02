"""What the dashboard's one page shows (commonroom#248): the week, the pie, what waits on the owner, and each project.

`page_state` is given what it reads (the ledger, the config, the registry, `now`, and a function that lists the owner's
tasks for a repo), so a test can run it on a temporary room home with no network and no clock. Every spend figure is an
estimate, because the meter is plan-wide (see `commonroom.pie`); the page marks them so.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from commonroom import board, config as config_mod, glance, handshake, limits, metrics, pie, registry as registry_mod, standings
from commonroom.dispatch import log_issue_number, pie_active, pie_holds, verdicts
from commonroom.liveness import orphaned
from commonroom.localboard import LocalBoard

PROVIDER = "claude"
WEEK_SECONDS = pie.WEEK
HISTORY_WEEKS = 8
RECENT_LANDINGS = 3


def _state_word(row: pie.Standing, ok: bool) -> str:
    """One word: off (a share of zero), under its line, over it, or over it but running on lent share."""
    if row.share <= 0:
        return "off"
    if row.headroom > 0:
        return "under"
    return "lent" if ok else "over"


def _back_under(row: pie.Standing, win: standings.Window, slack: float) -> float | None:
    """When the line, which grows with the week, next reaches this project's estimated spend; None if it won't before
    the window resets."""
    if row.share <= 0:
        return None
    needed = (row.spent - slack * row.share / 100) / row.share
    at = win.resets_at - WEEK_SECONDS + needed * WEEK_SECONDS
    return at if at < win.resets_at else None


def _breakers(ledger, name) -> list[dict]:
    return [{"kind": b["kind"], "since": b["at"], "words": (b["detail"] or b["kind"]).strip()[:240]}
            for b in ledger.open_breakers(name)]


def _is_local(p) -> bool:
    try:
        return bool(p) and handshake._local(p)
    except Exception:
        return False


def _weekly_activity(ledger, cfg: dict, reg, names: dict, now: float) -> list[dict]:
    """Room-wide counts for rolling seven-day windows, newest first, independent of the usage meter."""
    since = now - HISTORY_WEEKS * WEEK_SECONDS
    weeks = [{"until": now - i * WEEK_SECONDS, "corrections": 0, "undone_routes": 0, "landings": 0}
             for i in range(HISTORY_WEEKS)]

    def count(field, times):
        for at in times:
            if since < at <= now:
                weeks[int((now - at) // WEEK_SECONDS)][field] += 1

    host = cfg["project"].get("name")
    try:
        folders = {handshake.folder_of(p).resolve() for p in reg.projects.values()}
        if not reg.projects and host:
            folders.add(handshake.home() / "projects" / host)
        for folder in folders:
            count("corrections", (n["at"] for n in handshake.read_notes(folder) if n["kind"] == "correction"))
    except OSError:
        for week in weeks:
            week["corrections"] = None

    count("undone_routes", ledger.route_undos(since, now))
    projects = [(name, _is_local(reg.projects[key])) for key, name in names.items()]
    if not reg.projects:
        projects = [(host, config_mod.board_kind(cfg) == "local")]
    for name, local in projects:
        landed = metrics.landings(ledger.runs_since(name, since), since, now, local)
        count("landings", (r["started_at"] for r in landed))
    if reg.projects and not names:
        for week in weeks:
            week["landings"] = None
    return weeks


def _project(ledger, name, now: float, row, ok: bool, win, slack: float, local: bool = False) -> dict:
    """One project's folded section: working now or resting until a time, what landed lately, open breakers."""
    rows = ledger.recent_runs(name, limit=400)
    running = [r for r in rows if r["status"] == "running" and not orphaned(r, now)]
    landed = metrics.landings(rows, now - 7 * 86400, now + 60, local)   # a local board has no merges: a closed item is a landing (commonroom#651)
    breakers = _breakers(ledger, name)
    if running:
        r = running[0]
        status = {"kind": "working", "text": f"working now: {r['role']} {r['task'] or ''}".strip()}
    elif breakers:
        status = {"kind": "stopped", "text": "stopped: " + "; ".join(b["words"] for b in breakers)}
    elif row is not None and row.share <= 0:
        status = {"kind": "off", "text": "off: its share is zero"}
    elif row is not None and row.headroom <= 0 and not ok:
        back = _back_under(row, win, slack) if win else None
        status = {"kind": "resting", "until": back or (win.resets_at if win else None),
                  "text": "resting: over its line, back under it about" if back
                  else "resting: over its line, until the week resets"}
    else:
        status = {"kind": "idle", "text": "nothing running now"}
    return {"status": status, "landed_7d": len(landed),
            "landed_recent": [r["task"] for r in sorted(landed, key=lambda r: -r["started_at"])[:RECENT_LANDINGS]],
            "breakers": breakers}


def _unread(ledger, reg, key: str, now: float) -> dict | None:
    """The project's unread inbox notes (commonroom#588): the count and the oldest; None if they can't be read."""
    try:
        return handshake.unread_summary(reg, reg.projects[key], ledger, now)
    except Exception:
        return None


def _trail(reg, key: str, now: float, board_trail) -> dict:
    """One project's trail (commonroom#408): the owner's notes of the last `TRAIL_DAYS`, newest first, each with the issues
    filed from it. A board that can't be read leaves the notes with no items and says why in `trail_error`."""
    p = reg.projects[key]
    try:
        notes = sorted(handshake.owner_notes(reg, p, now - handshake.TRAIL_DAYS * 86400, now), key=lambda n: -n["at"])
    except Exception as exc:
        return {"trail": [], "trail_error": f"the notes can't be read: {str(exc)[:120]}"}
    error, linked = None, {}
    if not notes:
        pass
    elif not handshake._readable(p):
        error = "no [project] repo in its room.toml"
    else:
        try:
            linked = board_trail(p, notes)
            if isinstance(linked.get("error"), str):   # the dashboard's cache hands back a failure as {"error": ...}
                error, linked = linked["error"][:120], {}
        except Exception as exc:
            error = f"the board can't be read: {str(exc)[:120]}"
    out = [{"name": n["name"], "at": n["at"], "first_line": handshake._first_line(n["text"]),
            "items": [{k: i[k] for k in ("number", "title", "state", "merged")} for i in linked.get(n["name"]) or []]}
           for n in notes]
    return {"trail": out, **({"trail_error": error} if error else {})}


def _local_tasks(local_board, items) -> list[dict]:
    """A local-board project's open `owner:human` items, shaped as the queue shapes them; the url is the item's folder."""
    return [{"number": i["number"], "title": i["title"], "due": board.due_date(i["body"]),
             "url": str(local_board.items / str(i["number"]))}
            for i in items if i["state"] == "OPEN" and any(l["name"] == board.OWNER_LABEL for l in i["labels"])]


def _source(text, repo, *, pr=False) -> dict:
    ref = re.search(r"(?:(PR)\s+)?#(\d+)", text, re.I)
    if not ref:
        return {}
    number = int(ref[2])
    kind = "pull" if pr or ref[1] else "issues"
    return {"number": number, **({"url": f"https://github.com/{repo}/{kind}/{number}"} if repo else {})}


def _activity(runs, cfg, items, waiting, remote, since, now) -> dict:
    local = config_mod.board_kind(cfg) == "local"
    repo = None if local else cfg["project"].get("repo")
    log = log_issue_number(cfg)
    log_repo = repo
    if not log:
        other, _, number = str((cfg.get("director") or {}).get("log_issue") or "").rpartition("#")
        if re.fullmatch(r"[\w.-]+/[\w.-]+", other) and number.isdecimal():
            log_repo, log = other, int(number)
    remote_log = (log_repo, log) if log_repo and log else None
    found = remote(repo, remote_log, since) if remote and (repo or remote_log) else {}
    error = found.get("error")
    landed, decisions, failed = [], [], []
    merged_numbers = {i["number"] for i in found.get("merged", [])}
    for rows, date, verb in ((found.get("merged", []), "mergedAt", "Merged"),
                             (items if local else found.get("closed", []), "closedAt", "Closed")):
        for i in rows:
            at = handshake._created(i.get(date))
            if at is not None and since < at <= now:
                landed.append({"at": at, "number": i["number"], "text": f"{verb} #{i['number']} {i['title']}",
                               **({"url": i["url"]} if i.get("url") else {})})
    comments = ([c for i in items if i["number"] == log for c in i["comments"]]
                if local and not remote_log else found.get("decisions", []))
    for c in comments:
        at = handshake._created(c.get("createdAt"))
        body = (c.get("body") or "").strip()
        marked = re.match(r"(?:\[room\]\s*)?\[agent:director\]\s*(.+)", body, re.S)
        login = ((c.get("author") or {}).get("login") or "").lower()
        if marked and login in config_mod.trusted(cfg) and at is not None and since < at <= now:
            text = marked[1].strip()
            decisions.append({"at": at, "text": text, **_source(f"#{log}", log_repo),
                              **({"url": c["url"]} if c.get("url") else {})})
    for r in runs:
        at, task = r["ended_at"], r["task"] or ""
        if not local and r["role"] == "merge" and r["status"] == "done" and (number := metrics.pr_of(r)):
            if number not in merged_numbers:
                landed.append({"at": at, "text": f"Merged PR #{number}", **_source(f"PR #{number}", repo)})
                merged_numbers.add(number)
        if r["role"] == "director" and not log:
            for o in r["outputs"]:
                if o.get("kind") == "director" and (text := o.get("ref")):
                    decisions.append({"at": at, "text": text, **_source(text, repo)})
        if r["status"] in ("failed", "blocked", "room-error"):
            failed.append({"at": at, "text": f"{r['role']} {task} ({r['status']})".replace("  ", " "),
                           **_source(task, repo)})
    waiting = [{**i, "url": None if local else i["url"],
                "text": f"#{i['number']} {i['title']}" + (f" (due {i['due']})" if i.get("due") else "")} for i in waiting]
    numbers = {i.get("number") for i in landed + decisions + failed + waiting}
    return {"landed": sorted(landed, key=lambda i: -i["at"]), "owner_tasks": waiting,
            "decisions": sorted(decisions, key=lambda i: -i["at"]), "failed": failed, "activity_error": error,
            "local_items": [{k: i[k] for k in ("number", "title", "body")} for i in items if i["number"] in numbers]}


def page_state(ledger, cfg: dict, now: float, reg=None, queue=None, transcripts: Path | None = None, trail=None,
               *, last_opened: float | None = None, activity=None, landed=None) -> dict:
    """The page as data. `reg`: the registry (default: the room home's); `queue(repo)`: the owner's open tasks there;
    `trail(project, notes)`: the board's issues for those notes. `activity(repo, (log_repo, log_number), since)` reads GitHub.
    `landed()`: issue numbers a merged PR closed (for the findings figure). `last_opened` is the build time of the previous export the owner actually opened, when supplied."""
    known_open = last_opened is not None and math.isfinite(last_opened) and 0 <= last_opened <= now
    since = last_opened if known_open else now - 86400
    problem = None
    try:
        reg = reg if reg is not None else registry_mod.load(registry_mod.default_path())
    except (registry_mod.RegistryError, OSError) as exc:
        reg, problem = registry_mod.Registry(), f"the project registry can't be read: {exc}"
    host = cfg["project"].get("name")
    slack = config_mod.DEFAULTS["budget"].get(PROVIDER, {}).get("weekly_slack", 0)
    report, names, error = None, {}, problem
    if reg.projects:
        try:
            names = standings.ledger_names(reg)
            report = standings.standings(ledger, reg, PROVIDER, now, transcripts)
        except Exception as exc:   # the page says so rather than going blank
            error = f"the pie can't be computed: {exc}"
    win = report.window if report else standings.window(ledger, PROVIDER, now)
    week = None
    if win:
        age = now - win.observed_at
        week = {"week_gone_pct": win.elapsed * 100, "plan_used_pct": win.used_pct, "resets_at": win.resets_at,
                "reading_at": win.observed_at, "reading_age_seconds": age,
                "stale": age > cfg.get("freshness_seconds", config_mod.DEFAULTS["freshness_seconds"])}
    gate_v = verdicts(ledger, cfg, now)[PROVIDER]
    holds = pie_holds(ledger, cfg, {PROVIDER: gate_v}, now, transcripts) if reg.projects else None
    gate = {"go": gate_v.allowed, "reason": gate_v.reason}
    if holds is None:
        pie_verdict = None
    elif not gate_v.allowed:
        pie_verdict = {"go": None, "reason": "not asked: the gate holds first"}
    else:
        pie_verdict = {"go": PROVIDER not in holds, "reason": holds.get(PROVIDER, "no hold on new model work")}
    rows, sections, allowed = [], [], {}
    if report:
        active = pie_active(ledger, names, PROVIDER, now)
        for s in report.rows:
            ok = pie.may_start(report.rows, active, s.name)[0]
            allowed[s.name] = ok
            rows.append({"name": s.name, "share": s.share, "spent_est": s.spent, "room_est": report.room(s.name),
                         "own_sessions_est": report.own.get(s.name, 0.0), "line": s.allowed, "state": _state_word(s, ok),
                         "when": s.when,
                         "work": reg.projects[s.name].work if s.name in reg.projects else None})
        rows.append({"name": "you (unassigned)", "share": report.owner_share, "spent_est": report.owner_use,
                     "room_est": None, "own_sessions_est": None, "line": report.owner_share * win.elapsed, "state": "yours",
                     "when": None, "work": None})
    elif not reg.projects:
        sections.append({"name": host or "this project", **_project(ledger, host, now, None, True, win, slack, config_mod.board_kind(cfg) == "local")})
    waiting, owner_by_repo = [], {}
    by_name = {s.name: s for s in report.rows} if report else {}
    for key, p in reg.projects.items():
        own, items, tasks = {}, [], []
        try:
            own = config_mod.load(Path(p.path) / "room.toml", follow_host=False)
            if config_mod.board_kind(own) == "local":
                local_board = LocalBoard(handshake.folder_of(p))
                items = local_board.all_issues()
                tasks = _local_tasks(local_board, items)
        except Exception:
            pass
        s = by_name.get(key)
        local = config_mod.board_kind(own) == "local"
        name = names.get(key)
        runs = ledger.finished_runs(name, since, now) if key in names else []
        if local:
            waiting.extend({"project": key, **t} for t in tasks)
        repo = own.get("project", {}).get("repo") if not local else None
        if repo and queue:
            if repo not in owner_by_repo:
                found = queue(repo)
                owner_by_repo[repo] = [
                    {"number": t["number"], "title": t["title"], "due": t.get("due"),
                     "url": t.get("url") or _source(f"#{t['number']}", repo)["url"]}
                    for t in found if isinstance(found, list)]
                waiting.extend({"project": key, **t} for t in owner_by_repo[repo])
            tasks = owner_by_repo[repo]
        summary = (_project(ledger, name, now, s, allowed.get(key, True), win, slack, local) if key in names
                   else {"status": {"text": "run status unavailable"}, "breakers": []})
        sections.append({"name": key, **summary,
                         "unread": _unread(ledger, reg, key, now),
                         **(_trail(reg, key, now, trail) if trail else {}),
                         **_activity(runs, own or {"project": {}}, items, tasks, activity, since, now)})
    if not reg.projects and queue and (repo := cfg["project"].get("repo")):
        found = queue(repo)
        if isinstance(found, list):
            waiting.extend({"project": host or "this project", **t} for t in found)
    try:
        routes = ledger.routes(30)
    except Exception:
        routes = []
    try:
        layer = glance.layer(ledger, now, landed, reg, transcripts)
    except Exception as e:
        layer = {"error": str(e)}
    return {"now": now, "routes": routes, "layer": layer, "weekly_activity": _weekly_activity(ledger, cfg, reg, names, now), "limits": limits.in_force(ledger.path.parent),
            "week": week, "gate": gate, "pie": pie_verdict, "rows": rows, "waiting": waiting,
            "projects": sections, "registered": bool(reg.projects), "error": error,
            "activity_since": since, "last_opened_known": known_open}
