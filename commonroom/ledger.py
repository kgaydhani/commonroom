"""Durable record of usage readings, runs, their outputs and breaker trips."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

from commonroom import usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY,
    observed_at REAL NOT NULL,
    first_seen REAL NOT NULL,
    provider TEXT NOT NULL,
    window TEXT NOT NULL,
    used_pct REAL NOT NULL,
    resets_at REAL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_latest ON usage (provider, window, observed_at);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project TEXT,
    task TEXT,
    role TEXT,
    provider TEXT,
    model TEXT,
    effort TEXT,
    autonomous INTEGER NOT NULL DEFAULT 1,
    started_at REAL NOT NULL,
    ended_at REAL,
    status TEXT NOT NULL,
    session_id TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    outputs TEXT NOT NULL DEFAULT '[]',
    note TEXT,
    weekly_start REAL,
    weekly_end REAL,
    five_hour_start REAL
);
CREATE INDEX IF NOT EXISTS runs_recent ON runs (project, started_at);
CREATE TABLE IF NOT EXISTS breakers (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    project TEXT,
    kind TEXT NOT NULL,
    detail TEXT,
    cleared_at REAL
);
CREATE TABLE IF NOT EXISTS cooldowns (
    provider TEXT PRIMARY KEY,
    until REAL NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS marks (
    project TEXT NOT NULL,
    key TEXT NOT NULL,
    at REAL NOT NULL,
    PRIMARY KEY (project, key)
);
CREATE TABLE IF NOT EXISTS lineage (
    project TEXT NOT NULL,
    file TEXT NOT NULL,
    old_session TEXT NOT NULL,
    new_session TEXT NOT NULL,
    reason TEXT,
    context TEXT,
    branch TEXT,
    commit_id TEXT,
    at REAL NOT NULL,
    PRIMARY KEY (project, file)
);
CREATE TABLE IF NOT EXISTS findings (
    project TEXT NOT NULL,
    invariant TEXT NOT NULL,
    number INTEGER NOT NULL,
    detail TEXT NOT NULL,
    since REAL NOT NULL,
    PRIMARY KEY (project, invariant, number)
);
CREATE TABLE IF NOT EXISTS room_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    cwd TEXT NOT NULL,
    detail TEXT NOT NULL,
    words TEXT,
    outcome TEXT,
    issue INTEGER,
    reason TEXT,
    resolved_at REAL
);
CREATE TABLE IF NOT EXISTS routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    session TEXT NOT NULL DEFAULT '',
    from_place TEXT NOT NULL DEFAULT '',
    to_place TEXT NOT NULL,
    summary TEXT NOT NULL,
    how TEXT NOT NULL,
    undone_at REAL,
    due REAL,
    answer TEXT,
    answered_at REAL,
    delivered_at REAL
);
CREATE TABLE IF NOT EXISTS heartbeat_runs (
    project TEXT NOT NULL,
    command TEXT NOT NULL,
    at REAL NOT NULL,
    exit_code INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS readings (
    project TEXT NOT NULL,
    at REAL NOT NULL,
    label TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    line TEXT NOT NULL
);
"""


def _path_key(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def default_path() -> Path:
    home = Path(os.environ.get("COMMONROOM_HOME") or Path.home() / ".commonroom")
    return home / "room.sqlite3"


_SYNCHRONOUS = {"NORMAL": 1, "OFF": 0}        # FULL costs an fsync per commit; WAL is safe with NORMAL


class Ledger:
    def __init__(self, path: Path | str | None = None, synchronous: str = "NORMAL"):
        pragma = _SYNCHRONOUS[synchronous]
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(f"PRAGMA synchronous={pragma}")
        self.db.executescript(SCHEMA)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        for name, kind in (("weekly_start", "REAL"), ("weekly_end", "REAL"), ("pid", "INTEGER"), ("worktree", "TEXT"),
                           ("five_hour_start", "REAL"), ("unverified", "TEXT NOT NULL DEFAULT '[]'"),
                           ("actions_checked", "INTEGER"), ("cache_read_tokens", "INTEGER"),
                           ("cache_write_tokens", "INTEGER"), ("compactions", "INTEGER"), ("wake_reason", "TEXT")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {name} {kind}")
        routes = {r[1] for r in self.db.execute("PRAGMA table_info(routes)")}
        for name, kind in (("due", "REAL"), ("answer", "TEXT"), ("answered_at", "REAL"), ("delivered_at", "REAL")):
            if name not in routes:
                self.db.execute(f"ALTER TABLE routes ADD COLUMN {name} {kind}")

    @classmethod
    def reader(cls, path: Path | str | None = None, timeout: float = 1.0) -> "Ledger | None":
        """The ledger opened read-only: no schema is run and nothing is written (the session hook, commonroom#262).
        None when there is no ledger yet."""
        path = Path(path) if path else default_path()
        if not path.is_file():
            return None
        self = cls.__new__(cls)
        self.path = path
        self.db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout)
        self.db.row_factory = sqlite3.Row
        return self

    def close(self):
        self.db.close()

    # Usage -----------------------------------------------------------------
    def record_usage(self, observations: list[dict], now: float | None = None) -> int:
        """Insert changed readings; refresh `observed_at` on unchanged ones so freshness stays true."""
        now = time.time() if now is None else now
        changed = 0
        with self.db:
            for o in observations:
                last = self.db.execute(
                    "SELECT id, used_pct, resets_at FROM usage WHERE provider=? AND window=? "
                    "ORDER BY observed_at DESC LIMIT 1", (o["provider"], o["window"])).fetchone()
                same = (last is not None and abs(last["used_pct"] - o["used_pct"]) < 1e-6
                        and abs((last["resets_at"] or 0) - (o.get("resets_at") or 0)) < 90)
                if same:
                    self.db.execute("UPDATE usage SET observed_at=?, source=? WHERE id=?", (now, o["source"], last["id"]))
                else:
                    self.db.execute(
                        "INSERT INTO usage (observed_at, first_seen, provider, window, used_pct, resets_at, source) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (now, now, o["provider"], o["window"], o["used_pct"], o.get("resets_at"), o["source"]))
                    changed += 1
        return changed

    def latest_usage(self, provider: str) -> dict[str, dict]:
        """The current windows' latest rows. A window the provider's reader left out of its latest successful reading
        (and that nothing has reported since) is no longer current, so it is left out; its old rows stay in the
        ledger (commonroom#265). Without a reader reading, every window ever seen counts."""
        rows = self.db.execute(
            "SELECT window, used_pct, resets_at, observed_at, source FROM usage u WHERE provider=? AND observed_at = "
            "(SELECT MAX(observed_at) FROM usage WHERE provider=u.provider AND window=u.window)", (provider,)).fetchall()
        marks = ",".join("?" * len(usage.READER_SOURCES))
        reader = self.db.execute(f"SELECT MAX(observed_at) AS t FROM usage WHERE provider=? AND source IN ({marks})",
                                 (provider, *usage.READER_SOURCES)).fetchone()["t"]
        return {r["window"]: dict(r) for r in rows if reader is None or r["observed_at"] >= reader}

    def windows_seen(self, provider: str, since: float) -> list[str]:
        """Every window of `provider` with a reading seen since `since`."""
        return [r["window"] for r in self.db.execute(
            "SELECT DISTINCT window FROM usage WHERE provider=? AND observed_at>=? ORDER BY window", (provider, since))]

    def usage_history(self, provider: str, window: str, since: float) -> list[dict]:
        rows = self.db.execute(
            "SELECT first_seen, observed_at, used_pct, resets_at FROM usage WHERE provider=? AND window=? "
            "AND observed_at>=? ORDER BY first_seen", (provider, window, since)).fetchall()
        return [dict(r) for r in rows]

    # Runs ------------------------------------------------------------------
    def start_run(self, project: str | None, task: str | None, role: str, provider: str, model: str | None = None,
                  effort: str | None = None, autonomous: bool = True, session_id: str | None = None,
                  now: float | None = None, exclusive: bool = False, wake_reason: str | None = None) -> str | None:
        """With `exclusive`, claim the task atomically across dispatchers: None if it is already running.
        `wake_reason` is why a director run was woken (commonroom#495), so a query can count runs by reason."""
        run_id = uuid.uuid4().hex[:12]
        now_ts = time.time() if now is None else now
        with self.db:
            if exclusive:
                if self.db.in_transaction:
                    self.db.commit()
                self.db.execute("BEGIN IMMEDIATE")  # write lock first: two dispatchers can't both pass the check
                # A worker never runs past an hour; older 'running' rows are crashed dispatchers, not claims.
                if self.db.execute("SELECT 1 FROM runs WHERE project IS ? AND task=? AND status='running' AND started_at>?",
                                   (project, task, now_ts - 7200)).fetchone():
                    return None
            self.db.execute(
                "INSERT INTO runs (id, project, task, role, provider, model, effort, autonomous, started_at, status, session_id, pid, wake_reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, project, task, role, provider, model, effort, int(autonomous), now_ts, "running", session_id, os.getpid(),
                 wake_reason))
        return run_id

    def running_tasks(self, project: str | None, now: float | None = None) -> set[str]:
        now = time.time() if now is None else now
        rows = self.db.execute("SELECT task FROM runs WHERE project IS ? AND status='running' AND started_at>? AND task IS NOT NULL",
                               (project, now - 7200)).fetchall()
        return {r["task"] for r in rows}

    def finish_run(self, run_id: str, status: str, outputs: list[dict] | None = None, input_tokens: int | None = None,
                   output_tokens: int | None = None, cost_usd: float | None = None, note: str | None = None,
                   session_id: str | None = None, now: float | None = None):
        with self.db:
            self.db.execute(
                "UPDATE runs SET ended_at=?, status=?, outputs=?, input_tokens=?, output_tokens=?, cost_usd=?, note=?, "
                "session_id=COALESCE(?, session_id) WHERE id=?",
                (time.time() if now is None else now, status, json.dumps(outputs or []), input_tokens, output_tokens,
                 cost_usd, note, session_id, run_id))

    def recent_runs(self, project: str | None = None, limit: int = 20, autonomous: bool | None = None,
                    finished: bool = False, provider: str | None = None, since: float | None = None) -> list[dict]:
        clauses, params = [], []
        if project is not None:
            clauses.append("project=?"); params.append(project)
        if provider is not None:
            clauses.append("provider=?"); params.append(provider)
        if autonomous is not None:
            clauses.append("autonomous=?"); params.append(int(autonomous))
        if finished:
            # Room-side errors, provider usage limits and gate stops say nothing about the work, so breakers ignore them.
            clauses.append("status NOT IN ('running', 'room-error', 'limited', 'stopped')")
        if since is not None:
            clauses.append("ended_at > ?"); params.append(since)   # only runs that finished after `since`
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute(f"SELECT * FROM runs {where} ORDER BY started_at DESC LIMIT ?", (*params, limit)).fetchall()
        result = []
        for r in rows:
            row = dict(r)
            row["outputs"] = json.loads(row["outputs"] or "[]")
            row["unverified"] = json.loads(row["unverified"] or "[]")
            result.append(row)
        return result

    def task_runs(self, project: str | None, task: str, limit: int = 3, exclude: str | None = None) -> list[dict]:
        """The task's latest runs in this project, newest first (`exclude` leaves out the run being started)."""
        rows = self.db.execute("SELECT * FROM runs WHERE project IS ? AND task=? AND id IS NOT ? ORDER BY started_at DESC LIMIT ?",
                               (project, task, exclude, limit)).fetchall()
        return [dict(r) for r in rows]

    def role_runs(self, project: str | None, role: str, limit: int = 3, exclude: str | None = None) -> list[dict]:
        """A role's latest runs that had no task (the auditor's), newest first."""
        rows = self.db.execute("SELECT * FROM runs WHERE project IS ? AND task IS NULL AND role=? AND id IS NOT ? "
                               "ORDER BY started_at DESC LIMIT ?", (project, role, exclude, limit)).fetchall()
        return [dict(r) for r in rows]

    def record_cache_tokens(self, worktree, cache_read: int | None, cache_write: int | None,
                            now: float | None = None) -> bool:
        """The cached part of a running run's input (commonroom#211): `input_tokens` stays the total, and the uncached
        part is what's left. Found by its working copy (the newest running run there), so the worker can record it
        before the dispatcher closes the run; `finish_run` leaves these columns alone. Older rows keep NULL (n/a)."""
        now = time.time() if now is None else now
        with self.db:
            # Only the newest running row there: an orphan left by a dead dispatcher must not get this run's split.
            return self.db.execute("UPDATE runs SET cache_read_tokens=?, cache_write_tokens=? WHERE id=(SELECT id FROM runs "
                                   "WHERE worktree=? AND status='running' AND started_at>? ORDER BY started_at DESC LIMIT 1)",
                                   (cache_read, cache_write, _path_key(worktree), now - 7200)).rowcount > 0

    def record_compactions(self, worktree, count: int, now: float | None = None) -> bool:
        """How many times a running Claude run compacted its context (commonroom#411): the count of `compact_boundary`
        events in its stream. Found like `record_cache_tokens`; `finish_run` leaves it alone. Older rows keep NULL."""
        now = time.time() if now is None else now
        with self.db:
            return self.db.execute("UPDATE runs SET compactions=? WHERE id=(SELECT id FROM runs "
                                   "WHERE worktree=? AND status='running' AND started_at>? ORDER BY started_at DESC LIMIT 1)",
                                   (count, _path_key(worktree), now - 7200)).rowcount > 0

    def runs_since(self, project: str | None, since: float) -> list[dict]:
        """Every run of a project started since `since`, oldest first, outputs decoded (no row limit)."""
        rows = self.db.execute("SELECT * FROM runs WHERE project IS ? AND started_at>=? ORDER BY started_at",
                               (project, since)).fetchall()
        result = []
        for r in rows:
            row = dict(r)
            row["outputs"] = json.loads(row["outputs"] or "[]")
            result.append(row)
        return result

    def finished_runs(self, project: str | None, since: float, until: float) -> list[dict]:
        """Completed runs in the time window, including runs that started before it."""
        rows = self.db.execute("SELECT * FROM runs WHERE project IS ? AND ended_at>? AND ended_at<=? "
                               "ORDER BY ended_at DESC", (project, since, until))
        return [{**r, "outputs": json.loads(r["outputs"] or "[]")} for r in rows]

    def record_claims(self, run_id: str, checked: int, unverified: list[str]):
        """How many of a run's ACTIONS claims were checked against GitHub, and the ones that didn't check out."""
        with self.db:
            self.db.execute("UPDATE runs SET actions_checked=?, unverified=? WHERE id=?",
                            (checked, json.dumps(unverified), run_id))

    def projects(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT DISTINCT project FROM runs WHERE project IS NOT NULL")}

    def worker_dirs(self, since: float) -> list[str]:
        """Folders where room workers of any project ran at some point since `since` (still running or ended later)."""
        rows = self.db.execute("SELECT DISTINCT worktree FROM runs WHERE worktree IS NOT NULL AND (status='running' OR ended_at>=?)",
                               (since,)).fetchall()
        return [r["worktree"] for r in rows]

    def running_runs(self, project: str | None) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE project IS ? AND status='running'", (project,))]

    def runs_during(self, provider: str, start: float, end: float) -> list[dict]:
        """Every project's runs on `provider` that overlap start..end: started by `end`, and open or ended after
        `start`. Oldest first; outputs left encoded."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM runs WHERE provider=? AND started_at<=? AND (ended_at IS NULL OR ended_at>?) ORDER BY started_at",
            (provider, end, start))]

    def close_orphan(self, run_id: str, note: str, now: float | None = None) -> bool:
        """Close a run whose dispatcher died. True only for the one caller that closed it."""
        with self.db:
            return self.db.execute("UPDATE runs SET status='stopped', ended_at=?, note=? WHERE id=? AND status='running'",
                                   (time.time() if now is None else now, note, run_id)).rowcount == 1

    def set_worktree(self, run_id: str, path) -> None:
        with self.db:
            self.db.execute("UPDATE runs SET worktree=? WHERE id=?", (_path_key(path), run_id))

    def worktree_in_use(self, path, exclude_run: str | None = None, now: float | None = None) -> dict | None:
        """The running run (if any) whose working copy is `path`: nobody may remove it from under a live worker."""
        now = time.time() if now is None else now
        row = self.db.execute("SELECT * FROM runs WHERE worktree=? AND status='running' AND started_at>? AND id IS NOT ?",
                              (_path_key(path), now - 7200, exclude_run)).fetchone()
        return dict(row) if row else None

    def room_error_streaks(self, project: str | None, now: float | None = None) -> dict[str, tuple[int, float]]:
        """Per task, how many of its latest runs in a row were room-errors, and when the last one ended."""
        now = time.time() if now is None else now
        streaks: dict[str, tuple[int, float]] = {}
        settled = set()
        for r in self.db.execute("SELECT task, status, ended_at FROM runs WHERE project IS ? AND task IS NOT NULL "
                                 "AND status != 'running' AND started_at > ? ORDER BY started_at DESC",
                                 (project, now - 86400)):
            if r["task"] in settled:
                continue
            if r["status"] != "room-error":
                settled.add(r["task"])
                continue
            count, last = streaks.get(r["task"], (0, r["ended_at"] or 0))
            streaks[r["task"]] = (count + 1, last)
        return streaks

    def task_failures(self, project: str | None, task: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM runs WHERE project IS ? AND task=? AND status IN ('failed', 'blocked')",
                               (project, task)).fetchone()[0]

    # Breakers --------------------------------------------------------------
    def trip(self, project: str | None, kind: str, detail: str, now: float | None = None):
        if any(b["kind"] == kind for b in self.open_breakers(project)):
            return
        with self.db:
            self.db.execute("INSERT INTO breakers (at, project, kind, detail) VALUES (?,?,?,?)",
                            (time.time() if now is None else now, project, kind, detail))

    def open_breakers(self, project: str | None) -> list[dict]:
        rows = self.db.execute("SELECT * FROM breakers WHERE project IS ? AND cleared_at IS NULL ORDER BY at",
                               (project,)).fetchall()
        return [dict(r) for r in rows]

    def breakers_since(self, project: str | None, since: float) -> list[dict]:
        """Breakers opened for a project at or after `since`, cleared or not."""
        rows = self.db.execute("SELECT * FROM breakers WHERE project IS ? AND at >= ? ORDER BY at", (project, since)).fetchall()
        return [dict(r) for r in rows]

    def clear_breakers(self, project: str | None, kind: str | None = None, now: float | None = None) -> int:
        now = time.time() if now is None else now
        query, params = "UPDATE breakers SET cleared_at=? WHERE project IS ? AND cleared_at IS NULL", [now, project]
        if kind:
            query += " AND kind=?"; params.append(kind)
        with self.db:
            cleared = self.db.execute(query, params).rowcount
        # The no_output breaker is recomputed from recent runs, so a reset must also draw a line under them.
        self.mark(project, f"breaker_reset:{kind}" if kind else "breaker_reset", at=now)
        return cleared

    def breaker_reset_at(self, project: str | None, *kinds: str) -> float | None:
        """When the breakers were last reset for a project: all kinds, or any of the given kinds."""
        times = [self.marked(project, key) for key in ["breaker_reset", *(f"breaker_reset:{k}" for k in kinds)]]
        return max((t for t in times if t is not None), default=None)

    # Cooldowns: a provider refused work (usage limit hit) and must not be asked again until `until`.
    def set_cooldown(self, provider: str, until: float, reason: str):
        with self.db:
            self.db.execute("INSERT INTO cooldowns (provider, until, reason) VALUES (?,?,?) "
                            "ON CONFLICT(provider) DO UPDATE SET until=excluded.until, reason=excluded.reason",
                            (provider, until, reason))

    def cooldown(self, provider: str, now: float | None = None) -> dict | None:
        row = self.db.execute("SELECT * FROM cooldowns WHERE provider=?", (provider,)).fetchone()
        now = time.time() if now is None else now
        return dict(row) if row and row["until"] > now else None

    # Meter-reader cooldown, shared by every process (commonroom#235). The hidden terminal that reads /usage costs a
    # little allowance each launch, so after a try only one process may try again per `cooldown` seconds, whatever
    # process it is. The claim is the mark; a successful reading clears it. A crashed prober frees it after `cooldown`.
    def reader_claim(self, provider: str, now: float, cooldown: float) -> bool:
        """True if this process may launch the reader for `provider` now. Atomic: one claimant wins."""
        with self.db:
            cur = self.db.execute("INSERT INTO marks (project, key, at) VALUES ('', ?, ?) "
                                  "ON CONFLICT(project, key) DO UPDATE SET at=excluded.at WHERE ? - marks.at >= ?",
                                  (f"reader_cooldown:{provider}", now, now, cooldown))
            return cur.rowcount == 1

    def reader_clear(self, provider: str):
        with self.db:
            self.db.execute("DELETE FROM marks WHERE project='' AND key=?", (f"reader_cooldown:{provider}",))

    # Marks: when the room last did a once-only thing for a project (notified the owner of #N, opened a scheduled
    # issue), so it isn't done twice (commonroom#151).
    def mark(self, project: str | None, key: str, at: float | None = None):
        with self.db:
            self._put_mark(project, key, at)

    def _put_mark(self, project: str | None, key: str, at: float | None = None):
        """Write a mark inside the caller's transaction."""
        self.db.execute("INSERT INTO marks (project, key, at) VALUES (?,?,?) "
                        "ON CONFLICT(project, key) DO UPDATE SET at=excluded.at",
                        (project or "", key, time.time() if at is None else at))

    def marked(self, project: str | None, key: str) -> float | None:
        row = self.db.execute("SELECT at FROM marks WHERE project=? AND key=?", (project or "", key)).fetchone()
        return row["at"] if row else None

    def record_reading(self, project: str | None, label: str, exit_code: int, line: str, at: float | None = None):
        with self.db:
            self.db.execute("INSERT INTO readings (project, at, label, exit_code, line) VALUES (?,?,?,?,?)",
                            (project or "", time.time() if at is None else at, label, exit_code, line))

    def readings(self, project: str | None, limit: int = 5) -> list[dict]:
        """The project's latest measure readings (commonroom#324), newest first."""
        rows = self.db.execute("SELECT at, label, exit_code, line FROM readings WHERE project=? ORDER BY at DESC LIMIT ?",
                               (project or "", limit)).fetchall()
        return [dict(r) for r in rows]

    HEARTBEAT_KEEP = 20   # runs kept per command

    def record_heartbeat(self, project: str | None, command: str, exit_code: int, at: float | None = None):
        """One run of a `[heartbeat] commands` entry (commonroom#587); -1 when it couldn't start or timed out."""
        with self.db:
            self.db.execute("INSERT INTO heartbeat_runs (project, command, at, exit_code) VALUES (?,?,?,?)",
                            (project or "", command, time.time() if at is None else at, exit_code))
            self.db.execute("DELETE FROM heartbeat_runs WHERE project=? AND command=? AND rowid NOT IN (SELECT rowid "
                            "FROM heartbeat_runs WHERE project=? AND command=? ORDER BY at DESC, rowid DESC LIMIT ?)",
                            (project or "", command, project or "", command, self.HEARTBEAT_KEEP))

    def heartbeat_runs(self, project: str | None) -> dict[str, list[int]]:
        """Each command's exit codes, newest first."""
        out: dict[str, list[int]] = {}
        for r in self.db.execute("SELECT command, exit_code FROM heartbeat_runs WHERE project=? ORDER BY at DESC, rowid DESC",
                                 (project or "",)):
            out.setdefault(r["command"], []).append(r["exit_code"])
        return out

    SWEEP = "steward-sweep"   # mark: when the steward last swept the project's board

    def record_findings(self, project: str | None, found: list[dict], now: float | None = None):
        """Keep the latest sweep's findings, replacing the previous sweep's. A finding still there keeps its `since`."""
        now = time.time() if now is None else now
        with self.db:
            old = {(r["invariant"], r["number"]): r["since"] for r in self.db.execute(
                "SELECT invariant, number, since FROM findings WHERE project=?", (project or "",))}
            self.db.execute("DELETE FROM findings WHERE project=?", (project or "",))
            self.db.executemany("INSERT OR REPLACE INTO findings (project, invariant, number, detail, since) VALUES (?,?,?,?,?)",
                                [(project or "", f["invariant"], f["number"], f["detail"],
                                  old.get((f["invariant"], f["number"]), now)) for f in found])
        self.mark(project, self.SWEEP, at=now)

    def findings(self, project: str | None) -> list[dict]:
        """The latest sweep's findings (invariant, number, detail, since), oldest first."""
        return [dict(r) for r in self.db.execute(
            "SELECT invariant, number, detail, since FROM findings WHERE project=? ORDER BY since, invariant, number",
            (project or "",))]

    # Session reports about the room itself survive steward sweeps and director runs.
    def add_room_finding(self, cwd: str, detail: str, words: str | None) -> int:
        with self.db:
            cur = self.db.execute("INSERT INTO room_findings (at, cwd, detail, words) VALUES (?,?,?,?)",
                                  (time.time(), cwd, detail, words))
        return cur.lastrowid

    def room_findings(self, *, pending: bool, limit: int = -1) -> list[dict]:
        where = "WHERE resolved_at IS NULL" if pending else ""
        return [dict(row) for row in self.db.execute(f"SELECT * FROM room_findings {where} ORDER BY id LIMIT ?", (limit,))]

    def resolve_room_finding(self, n: int, outcome: str, issue: int | None, reason: str | None) -> bool:
        with self.db:
            cur = self.db.execute(
                "UPDATE room_findings SET outcome=?, issue=?, reason=?, resolved_at=? WHERE id=? AND resolved_at IS NULL",
                (outcome, issue, reason, time.time(), n))
        return cur.rowcount == 1

    # Routes: where a session sent something (commonroom#576, docs/layer.md). Recorded by the session's own command,
    # never classified by a model; one can be marked undone, and stays in the list.
    def add_route(self, session: str, from_place: str, to_place: str, summary: str, how: str,
                  at: float | None = None, due: float | None = None) -> int:
        """`due` makes it a question: the time an answer is expected by (commonroom#577)."""
        with self.db:
            cur = self.db.execute("INSERT INTO routes (at, session, from_place, to_place, summary, how, due) VALUES (?,?,?,?,?,?,?)",
                                  (time.time() if at is None else at, session or "", from_place or "", to_place, summary, how, due))
        return cur.lastrowid

    def routes(self, limit: int | None = None) -> list[dict]:
        """Every route, newest first."""
        sql = "SELECT id, at, session, from_place, to_place, summary, how, undone_at, due, answer, answered_at, delivered_at FROM routes ORDER BY at DESC, id DESC"
        return [dict(r) for r in self.db.execute(sql + (f" LIMIT {int(limit)}" if limit else ""))]

    def route_undos(self, since: float, until: float) -> list[float]:
        """Times routes were marked undone in (since, until], regardless of when they were sent."""
        return [r[0] for r in self.db.execute(
            "SELECT undone_at FROM routes WHERE undone_at > ? AND undone_at <= ?", (since, until))]

    def undo_route(self, route_id: int, at: float | None = None) -> bool:
        """Mark a route undone. False when there is no such route or it was already undone."""
        with self.db:
            cur = self.db.execute("UPDATE routes SET undone_at=? WHERE id=? AND undone_at IS NULL",
                                  (time.time() if at is None else at, route_id))
        return cur.rowcount == 1

    def answer_route(self, route_id: int, text: str, at: float | None = None) -> bool:
        """Close a question with its answer. False when it is not a question, is undone, or was already answered."""
        with self.db:
            cur = self.db.execute("UPDATE routes SET answer=?, answered_at=? WHERE id=? AND due IS NOT NULL "
                                  "AND undone_at IS NULL AND answered_at IS NULL",
                                  (text, time.time() if at is None else at, route_id))
        return cur.rowcount == 1

    def waiting_answers(self, session: str, limit: int = 2) -> list[dict]:
        """The answers to `session`'s questions not yet delivered, oldest first. Only reads."""
        if not session:
            return []
        return [dict(r) for r in self.db.execute(
            "SELECT id, to_place, summary, answer FROM routes WHERE session=? AND answered_at IS NOT NULL "
            "AND delivered_at IS NULL AND undone_at IS NULL ORDER BY answered_at, id LIMIT ?", (session, limit))]

    def take_answers(self, session: str, limit: int = 2) -> list[dict]:
        """`waiting_answers`, each marked delivered as it is taken, so it reaches the session once."""
        rows = self.waiting_answers(session, limit)
        taken = []
        with self.db:
            for r in rows:
                if self.db.execute("UPDATE routes SET delivered_at=? WHERE id=? AND delivered_at IS NULL",
                                   (time.time(), r["id"])).rowcount == 1:
                    taken.append(r)
        return taken

    def overdue_questions(self, now: float) -> list[dict]:
        """Questions past their time with no answer (not undone), oldest first."""
        return [dict(r) for r in self.db.execute(
            "SELECT id, from_place, to_place, summary, due FROM routes WHERE due IS NOT NULL AND due < ? "
            "AND answered_at IS NULL AND undone_at IS NULL ORDER BY due, id", (now,))]

    def record_lineage(self, project: str, file: str, old: str, new: str, reason: str = "", context: str = "",
                       branch: str = "", commit: str = "", at: float | None = None, mark: str | None = None) -> bool:
        """Link a new session to the one whose handoff brief it took (#366). False, writing nothing, when the brief was taken.
        With `mark`, that mark is written in the same transaction, so both land or neither (#382)."""
        with self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO lineage (project, file, old_session, new_session, reason, context, "
                                  "branch, commit_id, at) VALUES (?,?,?,?,?,?,?,?,?)",
                                  (project, file, old, new, reason, context, branch, commit,
                                   time.time() if at is None else at))
            if cur.rowcount != 1:
                return False
            if mark:
                self._put_mark(project, mark, time.time() if at is None else at)
            return True

    def lineage(self, project: str, file: str | None = None) -> list[dict]:
        """A project's lineage records (one brief's, with `file`), newest first."""
        q, args = "SELECT * FROM lineage WHERE project=?", [project]
        if file is not None:
            q, args = q + " AND file=?", args + [file]
        return [dict(r) for r in self.db.execute(q + " ORDER BY at DESC", args)]

    def marks(self, project: str | None, prefix: str) -> list[tuple[str, float]]:
        """Every mark of a project whose key starts with `prefix`, as (rest of the key, at), newest first."""
        rows = self.db.execute("SELECT key, at FROM marks WHERE project=? AND substr(key, 1, ?)=? ORDER BY at DESC",
                               (project or "", len(prefix), prefix)).fetchall()
        return [(r["key"][len(prefix):], r["at"]) for r in rows]
