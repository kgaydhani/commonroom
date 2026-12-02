"""The ledger invariants as pure functions (commonroom#322, axiom A3: code holds obligations, models hold none).

Each takes a board snapshot (the issues and PRs as `gh` lists them, with `state`, `labels`, `body`) and returns
findings: dicts with `invariant` (a slug), `number` and `detail` (one plain sentence a person can act on). Nothing here
calls `gh`, reads the clock or changes anything; `now` is an argument. Wiring into the beat is a separate issue."""
from __future__ import annotations

import datetime
import re

from commonroom import dispatch, person, weights

PLACED = {"status:ready", "status:in-progress", "status:review", "status:blocked", "parked", "needs:director",
          "owner:human", "claim:external"}   # the last is dispatch.EXTERNAL (dispatch imports this module: no cycle at load)
DUE = re.compile(r"^\s*Due:\s*(\d{4}-\d{2}-\d{2})\b", re.I | re.M)
METER_SCOPE = "@room/meters"
METER_INVARIANTS = {"off-schedule-reset", "odd-weight", "stale-person-line"}


def finding(invariant: str, number: int, detail: str) -> dict:
    return {"invariant": invariant, "number": number, "detail": detail}


def _open(issue: dict) -> bool:
    return issue.get("state", "OPEN") == "OPEN"


def unplaced(issues: list[dict], milestone: str | None = None) -> list[dict]:
    """Open issues in the goal milestone (the only ones the dispatcher reads) with none of the placing labels.
    With no milestone configured it reports nothing: issues outside it are a backlog, not a fault."""
    if not milestone:
        return []
    return [finding("unplaced", i["number"], f"#{i['number']} is open in the milestone with no status or parking label, "
                    "so the dispatcher can't see it.")
            for i in issues if _open(i) and (i.get("milestone") or {}).get("title") == milestone
            and not dispatch.labels(i) & PLACED
            and "kind:follow-up" not in dispatch.labels(i)]   # a reviewer follow-up waits for the director's release (#485)


def _epoch(stamp: str | None) -> float | None:
    try:
        return datetime.datetime.fromisoformat((stamp or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def unreconciled(issues: list[dict], direction_at: float, reconciled: dict[int, float],
                 milestone: str | None = None) -> list[dict]:
    """Open goal-milestone issues created before the latest direction with no `reconciled:<n>` mark at or after it
    (`reconciled` maps issue number to the mark's time): the owner changed course and nobody ruled on them (commonroom#355)."""
    if not milestone:
        return []
    return [finding("unreconciled", i["number"], f"#{i['number']} was opened before the latest change of direction "
                    "and has no verdict since: keep, park or cancel it with `room reconcile`.")
            for i in issues if _open(i) and (i.get("milestone") or {}).get("title") == milestone
            and (c := _epoch(i.get("createdAt"))) is not None and c < direction_at
            and reconciled.get(i["number"], float("-inf")) < direction_at]


def blocked_on_nothing(issues: list[dict]) -> list[dict]:
    """`status:blocked` with no director or owner hold, and no dependency still open (or none named)."""
    state = {i["number"]: i.get("state", "OPEN") for i in issues}
    found = []
    for i in issues:
        names = dispatch.labels(i)
        if not _open(i) or "status:blocked" not in names or names & {"needs:director", "owner:human"}:
            continue
        deps = dispatch.dependencies(i.get("body"))
        if all(state.get(d) == "CLOSED" for d in deps):
            why = "every issue it depends on is closed" if deps else "it names no issue it waits for"
            found.append(finding("blocked-on-nothing", i["number"], f"#{i['number']} is blocked but {why}."))
    return found


def orphan_prs(issues: list[dict], prs: list[dict]) -> list[dict]:
    """Open PRs on an `i<N>-*` branch whose issue #N is closed."""
    closed = {i["number"] for i in issues if not _open(i)}
    found = []
    for pr in prs:
        m = dispatch.BRANCH.match(pr.get("headRefName") or "")
        if m and int(m.group(1)) in closed and pr.get("state", "OPEN") == "OPEN":
            found.append(finding("orphan-pr", pr["number"], f"PR #{pr['number']} is open but its issue "
                                 f"#{m.group(1)} is closed."))
    return found


def stale_claim_findings(issues: list[dict], prs: list[dict], running_runs: list[dict], now: float) -> list[dict]:
    return [finding("stale-claim", c["number"], f"#{c['number']} has been in progress for {c['minutes']} minutes "
                    "with no run holding it.") for c in dispatch.stale_claims(issues, prs, running_runs, now)]


def owner_overdue(issues: list[dict], now: float) -> list[dict]:
    """Open `owner:human` issues whose `Due: YYYY-MM-DD` line is before today (UTC)."""
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    found = []
    for i in issues:
        if not _open(i) or "owner:human" not in dispatch.labels(i) or not (m := DUE.search(i.get("body") or "")):
            continue
        try:
            due = datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if due < today:
            found.append(finding("owner-overdue", i["number"], f"#{i['number']} was due on {due} and is still open."))
    return found


def trial_final(reports: list, ) -> list[dict]:
    """A finding for each active trial whose verdict is final and which has no `ended` date: the director adopts or
    reverts it (commonroom#353). `reports` is `trials.report(...)`; a running trial gives none."""
    return [finding("trial-final", n, f"Trial {t.name} has a final verdict, {res['verdict']}, and no ended date: "
                    "adopt or revert it, then set `ended` in trials.toml.")
            for n, (t, res) in enumerate(reports, 1) if res["verdict"] != "running" and t.ended is None]


def unread_notes(unread: list[dict], now: float, hours: int) -> list[dict]:
    """One finding for each note in `unread` (a project's unread inbox notes, `handshake.unread`) older than `hours`
    (commonroom#588): a note nobody has read wakes nobody. The number is the note's own time, so each keeps its `since`."""
    return [finding("unread-note", int(n["at"]), f"The note {n['name']}"
                    + (f" from {n['from']}" if n.get("from") else "")
                    + f" has waited {int((now - n['at']) // 3600)} hours unread in the inbox: read it with `room notes`.")
            for n in sorted(unread, key=lambda n: n["at"]) if now - n["at"] > hours * 3600]


def overdue_questions(rows: list[dict], now: float) -> list[dict]:
    """One finding for each question sent to a place (`room route ... --ask`) still unanswered past its time
    (commonroom#577). The number is the route's own, so each keeps its `since`."""
    return [finding("unanswered-question", r["id"], f"The question to {r['to_place']} (route {r['id']}: {r['summary'][:80]!r}) "
                    f"is {int((now - r['due']) // 3600)} hours past its time with no answer: ask again, or close it with "
                    f"`room route undo {r['id']}`.") for r in rows]


def person_size(lines: list[str]) -> list[dict]:
    """One finding for the file while either size target is exceeded."""
    overages = person.target_overages(len(lines), person.tokens(lines))
    return [finding("person-size", 0, "Person file: " + ", ".join(overages) + ".")] if overages else []


def stale_person_lines(old: list[tuple[int, str]], days: int) -> list[dict]:
    """One finding for each person-file line older than `days` (`person.stale`, commonroom#574). It only flags: the
    owner confirms the line by removing and re-adding it, or removes it with `room person remove <n>`."""
    return [finding("stale-person-line", n, f"Person file line {n} is more than {days} days old: {line[:80]!r}. "
                    f"Still true? Remove it with `room person remove {n}`, or re-add it to date it again.")
            for n, line in old]


def heartbeat_failing(runs: dict[str, list[int]], needed: int, configured: list[str]) -> list[dict]:
    """A finding for each heartbeat command whose last `needed` runs all exited non-zero; one success clears it
    (commonroom#587). `runs` maps a command to its exit codes, newest first; `configured` is the project's current commands, joined as
    `services.tick` records them: a command no longer configured has no finding. The number is its place in `configured`."""
    return [finding("heartbeat-failing", n, f"Heartbeat command `{cmd}` exited non-zero {needed} times running; "
                    f"last exit code {codes[0]}.")
            for n, cmd in enumerate(configured, 1) if (codes := runs.get(cmd, []))
            if len(codes) >= needed and all(c != 0 for c in codes[:needed])]


def off_schedule_resets(readings: list[dict], meter: str, since: float) -> list[dict]:
    """A finding for each time a meter reset before its scheduled time, seen at or after `since` (commonroom#645).
    `readings` are the meter's ledger readings (first_seen, used_pct, resets_at). A fall at the old reset time is the
    schedule, not a finding. The number is the moment it was seen, so a finding keeps its `since` until it ages out."""
    found = []
    prev = None
    for r in sorted(readings, key=lambda r: (r["first_seen"], r.get("observed_at") or 0)):
        due = prev and prev.get("resets_at")
        if (due and since <= r["first_seen"] < due - weights.ROLLOVER_SLACK
                and weights.window_changed(prev, r)):
            early = (due - r["first_seen"]) / 86400
            found.append(finding("off-schedule-reset", int(r["first_seen"]),
                                 f"The {meter} meter reset on {weights._day(r['first_seen'])}, {early:.1f} days before its "
                                 "scheduled time: the vendor changed it, so check the budget's windows and what it assumes."))
        prev = r
    return found


def odd_weights(history: list[dict], meter: str, spreads: float = 3.0, prior: int = 4) -> list[dict]:
    """A finding for each model whose weight in the latest recorded fit for `meter` (`weights.read_history`) is more
    than `spreads` standard deviations from its earlier fits (commonroom#645). Needs `prior` earlier fits; the band is
    never narrower than the fit's own recorded spread. The number is the day (YYYYMMDD) times 100 plus the model's place, so each model and day is one finding."""
    rows = sorted((r for r in history if r.get("meter") == meter), key=lambda r: r["date"])
    if len(rows) <= prior:
        return []
    latest, earlier = rows[-1], rows[:-1]
    found = []
    for n, (model, v) in enumerate(sorted(latest["models"].items())):
        now = v.get("dollars_per_point")
        before = [e["models"][model]["dollars_per_point"] for e in earlier
                  if (e["models"].get(model) or {}).get("dollars_per_point") is not None]
        if now is None or len(before) < prior:
            continue
        mean = sum(before) / len(before)
        band = spreads * max((sum((x - mean) ** 2 for x in before) / len(before)) ** 0.5, v.get("spread") or 0.0)
        if abs(now - mean) > band:
            found.append(finding("odd-weight", int(latest["date"].replace("-", "")) * 100 + n,
                                 f"On {latest['date']} {model} cost ${now:.2f} per {meter} point, against ${mean:.2f} on "
                                 f"earlier days: a model change or a new weighting may have started, so check the "
                                 "weights with `room weights`."))
    return found


def check(issues: list[dict], prs: list[dict], running_runs: list[dict], now: float,
          milestone: str | None = None, direction_at: float | None = None,
          reconciled: dict[int, float] | None = None) -> list[dict]:
    """Every invariant over one snapshot; an empty list means the board is clean. `direction_at` is the project's
    latest direction mark, None when it has none (then nothing about directions is checked)."""
    found = (unplaced(issues, milestone) + blocked_on_nothing(issues) + orphan_prs(issues, prs)
             + stale_claim_findings(issues, prs, running_runs, now) + owner_overdue(issues, now))
    if direction_at is not None:
        found += unreconciled(issues, direction_at, reconciled or {}, milestone)
    return found
