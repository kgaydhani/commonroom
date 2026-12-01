"""The dashboard's one page (commonroom#248): its state function on a temporary room home, never ~/.commonroom."""
import json
import os
import shutil
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from commonroom import dashboard, handshake, page, pageexport, registry
from commonroom.localboard import LocalBoard
from tests.test_dispatch import cfg_with
from tests.test_standings import H, Room


class PageState(Room):
    def cfg(self):
        cfg = cfg_with(self.root)
        cfg["project"]["name"] = "alpha-site"
        cfg["_root"] = str(self.root / "work" / "alpha")
        return cfg

    def state(self, queue=None, now=None):
        return page.page_state(self.ledger, self.cfg(), now or self.now, queue=queue)

    def test_two_projects_each_get_a_row_a_word_and_an_owner_row(self):
        self.week()
        self.register()
        self.reading(self.now - 60, 20)
        d = self.state(queue=lambda repo: [])
        rows = {r["name"]: r for r in d["rows"]}
        self.assertEqual(set(rows), {"alpha", "beta", "you (unassigned)"})
        self.assertEqual((rows["alpha"]["state"], rows["beta"]["state"]), ("under", "under"))
        self.assertAlmostEqual(rows["alpha"]["spent_est"], 4.5)
        self.assertAlmostEqual(rows["alpha"]["room_est"], 4.5)
        self.assertAlmostEqual(rows["alpha"]["line"], 23.2)
        self.assertEqual(rows["you (unassigned)"]["share"], 40)
        self.assertAlmostEqual(rows["you (unassigned)"]["spent_est"], 14.0)
        self.assertTrue(d["registered"])
        self.assertEqual([p["name"] for p in d["projects"]], ["alpha", "beta"])
        self.assertAlmostEqual(d["week"]["week_gone_pct"], 50)
        self.assertEqual(d["week"]["plan_used_pct"], 20)
        self.assertFalse(d["week"]["stale"])
        self.assertIn(d["pie"]["go"], (True, False, None))   # the pie's verdict is shown beside the gate's
        self.assertTrue(d["pie"]["reason"])
        self.assertIsNotNone(d["gate"]["reason"])
        json.dumps(d)

    def test_each_project_section_shows_its_unread_notes_count_and_oldest(self):
        self.week()
        reg = self.register()
        handshake.write_note(handshake.folder_of(reg.projects["alpha"]), "hello", "someone", now=self.now - 30 * 3600)
        sections = {p["name"]: p for p in self.state()["projects"]}
        self.assertEqual(sections["alpha"]["unread"]["count"], 1)
        self.assertAlmostEqual(sections["alpha"]["unread"]["oldest_at"], self.now - 30 * 3600, delta=2)
        self.assertEqual(sections["beta"]["unread"], {"count": 0, "oldest_at": None, "oldest_name": None})

    def test_a_project_over_its_line_says_over_and_when_it_is_back_under(self):
        self.week()
        self.register(alpha=2, beta=20)   # alpha spent 4.5 against a line of 2 x 0.5 + 8 x 0.02 = 1.16
        d = self.state()
        alpha = next(r for r in d["rows"] if r["name"] == "alpha")
        self.assertIn(alpha["state"], ("over", "lent"))
        status = d["projects"][0]["status"]
        if alpha["state"] == "over":
            self.assertEqual(status["kind"], "resting")
            self.assertGreater(status["until"], self.now)

    def test_a_share_of_zero_is_off(self):
        self.week()
        self.register(alpha=0)
        self.assertEqual(next(r for r in self.state()["rows"] if r["name"] == "alpha")["state"], "off")

    def test_an_old_reading_is_marked_stale_with_its_age(self):
        self.reading(self.now - 3 * 86400, 30)
        self.register()
        d = self.state()
        self.assertTrue(d["week"]["stale"])
        self.assertAlmostEqual(d["week"]["reading_age_seconds"], 3 * 86400, delta=5)

    def test_no_registry_shows_the_one_project_and_says_so(self):
        self.reading(self.now - H, 20)
        d = self.state()
        self.assertFalse(d["registered"])
        self.assertEqual(d["rows"], [])
        self.assertIsNone(d["pie"])
        self.assertEqual([p["name"] for p in d["projects"]], ["alpha-site"])
        self.assertEqual(d["week"]["plan_used_pct"], 20)

    def test_no_reading_at_all_is_a_null_week_not_an_error(self):
        d = self.state()
        self.assertIsNone(d["week"])
        self.assertIsNone(d["error"])

    def test_a_running_project_is_working_and_open_breakers_are_in_words(self):
        self.week()
        self.register()
        self.ledger.trip("alpha-site", "no_progress", "ten points spent and nothing merged")
        d = self.state()
        alpha = d["projects"][0]
        self.assertEqual(alpha["breakers"][0]["words"], "ten points spent and nothing merged")
        self.assertEqual(alpha["status"]["kind"], "stopped")

    def test_the_owners_tasks_come_from_every_projects_repo(self):
        self.week()
        self.register()
        for key in ("alpha", "beta"):
            (self.root / "work" / key / "room.toml").write_text(
                f'[project]\nname = "{key}-site"\nrepo = "o/{key}"\n', encoding="utf-8")
        asked = []

        def queue(repo):
            asked.append(repo)
            return [{"number": 7, "title": "decide", "due": None, "url": "https://x/7"}]
        d = self.state(queue=queue)
        self.assertEqual(sorted(asked), ["o/alpha", "o/beta"])
        self.assertEqual([(t["project"], t["number"]) for t in d["waiting"]], [("alpha", 7), ("beta", 7)])

    def test_the_page_is_one_static_file_with_no_external_resource(self):
        html = dashboard.PAGE
        self.assertNotIn("http://", html)
        self.assertNotIn("https://fonts", html)
        self.assertIn("/api/page", html)
        self.assertNotIn("innerHTML", html)


class ProjectActivity(Room):
    def test_two_boards_without_a_meter_and_with_a_previous_export(self):
        reg = self.register()
        self.now = 1_800_000_000
        alpha, beta = (Path(reg.projects[key].path) / "room.toml" for key in ("alpha", "beta"))
        alpha.write_text('[project]\nname = "alpha-site"\nrepo = "example/alpha"\nowner = "alice"\n'
                         '[director]\nlog_issue = 7\n', encoding="utf-8")
        beta.write_text('[project]\nname = "beta-site"\nboard = "local"\n', encoding="utf-8")
        local = LocalBoard(handshake.folder_of(reg.projects["beta"]))
        with mock.patch("commonroom.localboard.time.time", return_value=self.now - 60):
            done = local.create_issue("Local output", "A fictional result")
            local.owner_close(done)
            task = local.create_issue("Local request", "", ["owner:human"])
        for project, ref, role, status, outputs in (
            ("alpha-site", "PR #8", "builder", "failed", []),
            ("beta-site", f"#{task}", "operator", "blocked", []),
            ("beta-site", None, "director", "done", [{"kind": "director", "ref": f"Released #{task}"}]),
        ):
            run = self.ledger.start_run(project, ref, role, "codex", now=self.now - 4 * 86400)
            self.ledger.finish_run(run, status, outputs, now=self.now - 20)
        iso = lambda at: datetime.fromtimestamp(at, timezone.utc).isoformat()
        base = "https://github.com/example/alpha"
        comments = [{"body": "[agent:director] Approved the plan", "createdAt": iso(self.now - 30),
                     "author": {"login": login}, "url": base + "/issues/7#issuecomment-10"}
                    for login in ("alice", "stranger")]
        remote = mock.Mock(return_value={
            "merged": [{"number": 8, "title": "An output", "mergedAt": iso(self.now - 2 * 86400), "url": base + "/pull/8"}],
            "closed": [{"number": 3, "title": "Resolved", "closedAt": iso(self.now - 30), "url": base + "/issues/3"}],
            "decisions": comments})
        opened = self.now - 3 * 86400
        cfg = PageState.cfg(self)
        args = {"reg": reg, "activity": remote, "queue": lambda repo: [{"number": 4, "title": "Pick a date"}]}
        state = page.page_state(self.ledger, cfg, self.now, last_opened=opened, **args)
        remote.assert_called_once_with("example/alpha", ("example/alpha", 7), opened)
        self.assertEqual((state["last_opened_known"], state["activity_since"]), (True, opened))
        a, b = state["projects"]
        self.assertEqual([a["name"], b["name"]], ["alpha", "beta"])
        keys = ("landed", "owner_tasks", "decisions", "failed")
        self.assertEqual([[i["url"] for i in a[k]] for k in keys],
                         [[base + "/issues/3", base + "/pull/8"], [base + "/issues/4"],
                          [base + "/issues/7#issuecomment-10"], [base + "/pull/8"]])
        self.assertEqual([[i["number"] for i in b[k]] for k in keys], [[done], [task], [task], [task]])
        self.assertEqual([i["number"] for i in b["local_items"]], [done, task])
        fallback = page.page_state(self.ledger, cfg, self.now, **args)
        self.assertEqual((fallback["last_opened_known"], fallback["activity_since"]), (False, self.now - 86400))
        self.assertEqual([i["number"] for i in fallback["projects"][0]["landed"]], [3])
        self.assertEqual(local.issue_state(done), "CLOSED")

    @unittest.skipUnless(shutil.which("node"), "Node is optional for the dashboard render test")
    def test_export_renders_only_nonempty_lists_and_links_to_local_items(self):
        state = page.page_state(self.ledger, PageState.cfg(self), self.now, reg=self.register())
        state["projects"][0].update(landed=[{"number": 3, "text": "Closed #3"}],
                                    local_items=[{"number": 3, "title": "Local output", "body": "A result"}],
                                    failed=[{"text": "Build failed", "url": "https://github.com/example/alpha/pull/9"}])
        script = pageexport.build(state, self.now).split("<script>", 1)[1].split("</script>", 1)[0]
        dom = """
const root = {};
const make = tag => ({tag, style: {}, children: [], appendChild(child) { this.children.push(child); }});
const document = {createElement: make, getElementById(id) { return root[id] ??= make(id); }};
"""
        call = '\nconsole.log(JSON.stringify([root.projects, root["activity-since"]]));'
        rendered = subprocess.run(["node", "-"], input=dom + script + call, encoding="utf-8",
                                  capture_output=True, check=True, timeout=10, cwd=self.root)
        projects, since = json.loads(rendered.stdout)
        alpha, beta = [p["children"] for p in projects["children"]]
        self.assertEqual([e["textContent"] for e in alpha if e["tag"] == "h3"], ["Landed and closed", "Failed runs"])
        self.assertFalse(any(e["tag"] == "h3" for e in beta))
        self.assertEqual([e["children"][0]["children"][0]["href"] for e in alpha if e["tag"] == "ul"],
                         ["#item-alpha-3", "https://github.com/example/alpha/pull/9"])
        self.assertTrue(any(e.get("id") == "item-alpha-3" for e in alpha))
        self.assertIn("last 24 hours", since["textContent"])


class WeeklyActivity(Room):
    def setUp(self):
        super().setUp()
        user = self.root / "user"
        (user / ".claude" / "projects").mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(user), "USERPROFILE": str(user)}))
        self.now = 1_800_000_000

    def test_eight_weeks_from_notes_and_ledger_without_a_meter_reading(self):
        reg = self.register()
        beta = Path(reg.projects["beta"].path)
        (beta / "room.toml").write_text('[project]\nname = "beta-site"\nboard = "local"\n', encoding="utf-8")
        week = page.WEEK_SECONDS
        alpha_notes = handshake.folder_of(reg.projects["alpha"])
        for at, kind in ((self.now, "correction"), (self.now - week, "correction"),
                         (self.now - 8 * week, "correction"), (self.now + 1, "correction"),
                         (self.now - 1, "suggestion")):
            handshake.write_note(alpha_notes, "scratch note", "owner", now=at, kind=kind)
        handshake.write_note(handshake.folder_of(reg.projects["beta"]), "scratch note", "owner",
                             now=self.now - 7 * week, kind="correction")

        def landed(project, role, at, outputs=()):
            run = self.ledger.start_run(project, "#1", role, "claude", now=at)
            self.ledger.finish_run(run, "done", outputs=list(outputs), now=at)

        landed("alpha-site", "merge", self.now)
        landed("alpha-site", "merge", self.now - week)
        landed("alpha-site", "merge", self.now - 8 * week)
        landed("alpha-site", "merge", self.now + 1)
        landed("unregistered", "merge", self.now)
        landed("beta-site", "merge", self.now)
        landed("beta-site", "builder", self.now - 7 * week, [{"kind": "builder", "ref": "#1 closed"}])
        landed("beta-site", "builder", self.now)

        old = self.ledger.add_route("", "elsewhere", "alpha", "scratch", "note", at=self.now - 10 * week)
        self.assertTrue(self.ledger.undo_route(old, at=self.now - week))
        for _ in range(31):
            self.ledger.add_route("", "elsewhere", "beta", "scratch", "note", at=self.now)
        future = self.ledger.add_route("", "elsewhere", "alpha", "scratch", "note", at=self.now)
        self.assertTrue(self.ledger.undo_route(future, at=self.now + 1))

        changes = self.ledger.db.total_changes
        state = page.page_state(self.ledger, PageState.cfg(self), self.now)
        self.assertEqual(self.ledger.db.total_changes, changes)
        self.assertIsNone(state["week"])
        self.assertNotIn(old, [r["id"] for r in state["routes"]])
        weeks = state["weekly_activity"]
        self.assertEqual([w["until"] for w in weeks], [self.now - i * week for i in range(8)])
        self.assertEqual([(w["corrections"], w["undone_routes"], w["landings"]) for w in weeks],
                         [(1, 0, 1), (1, 1, 1)] + [(0, 0, 0)] * 5 + [(1, 0, 1)])

    def test_standalone_page_counts_the_host_and_shows_empty_weeks(self):
        run = self.ledger.start_run("alpha-site", "#1", "merge", "claude", now=self.now)
        self.ledger.finish_run(run, "done", now=self.now)
        state = page.page_state(self.ledger, PageState.cfg(self), self.now)
        self.assertEqual([w["landings"] for w in state["weekly_activity"]], [1] + [0] * 7)

    @unittest.skipUnless(shutil.which("node"), "Node is optional for the dashboard render test")
    def test_dashboard_renders_the_scratch_counts_with_their_sources(self):
        alpha = self.register().projects["alpha"]
        handshake.write_note(handshake.folder_of(alpha), "scratch note", "owner", now=self.now, kind="correction")
        run = self.ledger.start_run("alpha-site", "#1", "merge", "claude", now=self.now)
        self.ledger.finish_run(run, "done", now=self.now)
        rid = self.ledger.add_route("", "", "alpha", "scratch", "note", at=self.now)
        self.ledger.undo_route(rid, at=self.now)
        state = page.page_state(self.ledger, PageState.cfg(self), self.now)

        # Run the shipped script against a minimal DOM, with neither a server nor a live room.
        script = dashboard.PAGE.split("<script>", 1)[1].split("//<live>", 1)[0]
        dom = """
const root = {};
function element(tag) {
  return {tag, children: [], appendChild(child) { this.children.push(child); }};
}
const document = {
  createElement: element,
  getElementById(id) { return root[id] ??= element(id); }
};
"""
        call = f'\nrender({json.dumps(state)});\nconsole.log(JSON.stringify(root["weekly-activity"] ?? null));'
        rendered = subprocess.run(["node", "-"], input=dom + script + call, encoding="utf-8",
                                  capture_output=True, check=True, timeout=10, cwd=self.root)
        activity = json.loads(rendered.stdout)
        self.assertIsNotNone(activity, "The dashboard did not render the weekly activity")
        table, sources = activity["children"]
        head, body = table["children"]
        self.assertEqual([cell["textContent"] for cell in head["children"][0]["children"][1:]],
                         ["Correction notes", "Routes undone", "Landings"])
        self.assertEqual([[cell["textContent"] for cell in row["children"][1:]] for row in body["children"]],
                         [[1, 1, 1]] + [[0, 0, 0]] * 7)
        for source in ("inbox files marked correction", "ledger merge runs", "counted when marked undone"):
            self.assertIn(source, sources["textContent"])


class Trail(Room):
    """commonroom#408: each project's section carries the trail, from a fake board, never the network."""
    def setUp(self):
        super().setUp()
        reg = self.register()
        self.alpha = reg.projects["alpha"]
        (Path(self.alpha.path) / "room.toml").write_text('[project]\nname = "alpha-site"\nrepo = "me/alpha"\n', encoding="utf-8")
        self.calls = 0
        self.week()

    def note(self, text, sender="kieran", days_ago=1):
        return handshake.write_note(handshake.prepare(self.alpha), text, sender, None, self.now - days_ago * 86400).name

    def section(self, board):
        def fake(p, notes):
            self.calls += 1
            return board(p, notes)
        d = page.page_state(self.ledger, {**PageState.cfg(self), "project": {"name": "alpha-site"}}, self.now, trail=fake)
        return next(s for s in d["projects"] if s["name"] == "alpha"), d

    def test_a_note_with_an_open_and_a_landed_issue_shows_both_and_a_bare_note_has_none(self):
        named, bare = self.note("speed up the page\nmore"), self.note("think about colours", days_ago=3)
        sec, d = self.section(lambda p, notes: {n["name"]: [
            {"number": 5, "title": "open one", "state": "open", "merged": False},
            {"number": 6, "title": "done one", "state": "closed", "merged": True}] if n["name"] == named else [] for n in notes})
        self.assertNotIn("trail_error", sec)
        self.assertEqual([n["name"] for n in sec["trail"]], [named, bare])
        self.assertEqual(sec["trail"][0]["first_line"], "speed up the page")
        self.assertEqual([(i["number"], i["state"], i["merged"]) for i in sec["trail"][0]["items"]], [(5, "open", False), (6, "closed", True)])
        self.assertEqual(sec["trail"][1]["items"], [])
        json.dumps(d)

    def test_an_agents_note_is_not_in_the_trail(self):
        mine = self.note("mine")
        self.note("from the director", sender="director")
        sec, _ = self.section(lambda p, notes: {n["name"]: [] for n in notes})
        self.assertEqual([n["name"] for n in sec["trail"]], [mine])

    def test_a_board_that_raises_gives_trail_error_and_the_notes_with_no_items(self):
        self.note("a thing")
        def boom(p, notes):
            raise RuntimeError("github is down")
        sec, d = self.section(boom)
        self.assertIn("github is down", sec["trail_error"])
        self.assertEqual([n["items"] for n in sec["trail"]], [[]])
        self.assertIn("status", sec)

    def test_a_cached_failure_is_reported_as_an_error(self):
        self.note("a thing")
        sec, _ = self.section(lambda p, notes: {"error": "rate limited"})
        self.assertEqual(sec["trail_error"], "rate limited")

    def test_old_notes_and_no_notes_make_no_board_call(self):
        self.note("ancient", days_ago=30)
        sec, _ = self.section(lambda p, notes: {})
        self.assertEqual((sec["trail"], self.calls), ([], 0))

    def test_without_a_trail_function_sections_are_unchanged(self):
        self.note("a thing")
        d = page.page_state(self.ledger, PageState.cfg(self), self.now)
        self.assertTrue(all("trail" not in s and "trail_error" not in s for s in d["projects"]))

    def test_the_dashboard_caches_the_board_read_for_a_minute(self):
        self.note("a thing")
        notes = handshake.owner_notes(registry.load(), self.alpha, 0, self.now + 1)
        dashboard._cache.clear()
        with mock.patch.object(dashboard.handshake, "trail", return_value={notes[0]["name"]: []}) as t:
            dashboard._cached_trail(self.alpha, notes)
            dashboard._cached_trail(self.alpha, notes)
        self.assertEqual(t.call_count, 1)

    def test_the_page_renders_the_empty_case(self):
        html = (Path(dashboard.__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("no item yet", html)


if __name__ == "__main__":
    unittest.main()


class LocalBoardPage(Room):
    """commonroom#478: a local-board project's owner tasks and note trail show on the page."""
    def setUp(self):
        super().setUp()
        self.alpha = self.register().projects["alpha"]
        (Path(self.alpha.path) / "room.toml").write_text(
            '[project]\nname = "alpha-site"\nboard = "local"\n', encoding="utf-8")
        self.week()
        self.cfg = {**PageState.cfg(self), "project": {"name": "alpha-site"}}

    def test_an_open_owner_item_is_waiting_with_its_due_date_and_queue_is_not_asked(self):
        lb = LocalBoard(handshake.folder_of(self.alpha))
        lb.create_issue("pick a name", "Due: 2026-12-01\n", labels=("owner:human",))
        lb.create_issue("machine work", "x", labels=("role:builder",))
        done = lb.create_issue("old", "x", labels=("owner:human",))
        lb.close_issue(done, "done")
        asked = []
        d = page.page_state(self.ledger, self.cfg, self.now, queue=lambda repo: asked.append(repo) or [])
        mine = [t for t in d["waiting"] if t["project"] == "alpha"]
        self.assertEqual([(t["number"], t["title"], t["due"]) for t in mine], [(1, "pick a name", "2026-12-01")])
        self.assertEqual(asked, [])

    def test_the_trail_links_a_note_and_its_item_with_no_error(self):
        note = handshake.write_note(handshake.prepare(self.alpha), "make a logo", "kieran", None, self.now - 86400).name
        LocalBoard(handshake.folder_of(self.alpha)).create_issue("logo", f"From: {note}\n")
        d = page.page_state(self.ledger, self.cfg, self.now, trail=handshake.trail)
        sec = next(s for s in d["projects"] if s["name"] == "alpha")
        self.assertNotIn("trail_error", sec)
        self.assertEqual([(i["number"], i["title"]) for i in sec["trail"][0]["items"]], [(1, "logo")])

    def test_a_project_with_no_repo_and_no_local_board_keeps_its_message(self):
        (Path(self.alpha.path) / "room.toml").write_text('[project]\nname = "alpha-site"\n', encoding="utf-8")
        handshake.write_note(handshake.prepare(self.alpha), "hello", "kieran", None, self.now - 86400)
        d = page.page_state(self.ledger, self.cfg, self.now, trail=handshake.trail)
        sec = next(s for s in d["projects"] if s["name"] == "alpha")
        self.assertEqual(sec["trail_error"], "no [project] repo in its room.toml")
