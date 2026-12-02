"""commonroom#326: housekeeping runs the steward's invariants every pass, keeps the findings in the ledger and the
digest, and wakes the director once for those an agent can fix. Fake board, temporary ledger and home."""
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from commonroom import config, dispatch, handshake, person, registry
from commonroom.ledger import Ledger
from tests import notrials
from tests.test_dispatch import FakeBoard, cfg_with, issue

setUpModule, tearDownModule = notrials.start, notrials.stop   # no shipped trial in a pass or digest (commonroom#449)


def pr(n, branch):
    return {"number": n, "headRefName": branch, "title": "t", "labels": [], "state": "OPEN"}


class Counting(FakeBoard):
    """Counts every board call a pass makes."""
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.calls = []

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if callable(value) and name in ("all_issues", "open_issues", "open_prs", "pr_detail", "set_labels", "comment"):
            object.__getattribute__(self, "calls").append(name)
        return value


class Sweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Ledger(Path(self.tmp.name) / "room.sqlite3")
        self.addCleanup(self.ledger.close)

    def dispatcher(self, board, **kw):
        return dispatch.Dispatcher(cfg_with(self.tmp.name), self.ledger, board=board, log=kw.get("log", lambda *_: None))

    def test_a_housekeeping_pass_records_findings_and_a_clean_pass_clears_them(self):
        lines = []
        board = FakeBoard([issue(5, ["bug"]), issue(6, [], state="CLOSED")], prs=[pr(60, "i6-done")], details={60: {"commits": [], "comments": [], "statusCheckRollup": []}})
        d = self.dispatcher(board, log=lines.append)
        d.housekeeping()
        found = {(f["invariant"], f["number"]) for f in self.ledger.findings("t")}
        self.assertEqual(found, {("unplaced", 5), ("orphan-pr", 60)})
        self.assertEqual(sum("steward:" in l for l in lines), 2)
        self.assertIsNotNone(self.ledger.marked("t", Ledger.SWEEP))
        board.issues[0]["labels"] = [{"name": "parked"}]
        board.prs.clear()
        d.housekeeping()
        self.assertEqual(self.ledger.findings("t"), [])

    def test_one_person_size_finding_while_either_target_is_exceeded(self):
        d = self.dispatcher(FakeBoard([]))
        home = Path(self.tmp.name)
        today = date.today().isoformat()
        short = f"{today} fact"
        long = f"{today} " + "word " * 648 + "end"
        for lines, expected in (
            ([short] * 61, ("61 lines", "target of 60")),
            ([long], ("814 estimated tokens", "target of 800")),
            ([long] + [short] * 60, ("61 lines", "target of 60", "1054 estimated tokens", "target of 800")),
            ([short] * 59, ()),
            ([short] * 60, ()),
        ):
            with self.subTest(expected=expected):
                person.save(lines, home)
                d.sweep([], [])
                findings = self.ledger.findings("t")
                self.assertEqual(len(findings), int(bool(expected)))
                if expected:
                    self.assertEqual(findings[0]["invariant"], "person-size")
                    for part in expected:
                        self.assertIn(part, findings[0]["detail"])

    def test_a_dry_run_records_nothing(self):
        d = dispatch.Dispatcher(cfg_with(self.tmp.name), self.ledger, board=FakeBoard([issue(5, ["bug"])]),
                                log=lambda *_: None, dry_run=True)
        d.housekeeping()
        self.assertEqual(self.ledger.findings("t"), [])

    def test_each_overdue_question_has_one_sweep_owner(self):
        home = Path(self.tmp.name)
        projects = {}
        dispatchers = []
        for name in ("oak", "elm"):
            root = home / (name + "-checkout")
            root.mkdir()
            ledger_name = name + "-board"
            (root / "room.toml").write_text(f'[project]\nname = "{ledger_name}"\n', encoding="utf-8")
            projects[name] = registry.Project(name, str(root), 10)
            cfg = cfg_with(root)
            cfg["project"]["name"] = ledger_name
            dispatchers.append(dispatch.Dispatcher(cfg, self.ledger, board=FakeBoard([]), log=lambda *_: None))
        # Write in beat order: the first configured project owns the home without a legacy host.
        (home / registry.FILENAME).write_text(
            "".join(f"[projects.{p.name}]\npath = '{Path(p.path).as_posix()}'\nshare = 10\n"
                    for p in projects.values()), encoding="utf-8")

        def question(origin, destination, due=2):
            return self.ledger.add_route("session", origin, destination, "A test question", "message", at=1, due=due)

        room_question = question(str(home / "elsewhere"), "unregistered")
        oak_questions = [question("oak", "elm"), question("OAK-BOARD", "unregistered")]
        elm_questions = [question("elm", "oak"), question("unregistered", "ELM"),
                         question("unregistered", Path(projects["elm"].path).as_posix().upper())]
        question("unregistered", "elm", due=None)
        question("oak", "unregistered", due=10**12)

        with mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(home)}):
            os.environ.pop(config.HOST_ENV, None)
            for host_index in (0, 1):
                if host_index:
                    os.environ[config.HOST_ENV] = projects["elm"].path
                for dispatcher in reversed(dispatchers):
                    dispatcher.sweep([], [])
                for index, (dispatcher, expected) in enumerate(zip(dispatchers, (oak_questions, elm_questions))):
                    with self.subTest(host=host_index, project=dispatcher.project):
                        ids = [f["number"] for f in self.ledger.findings(dispatcher.project)
                               if f["invariant"] == "unanswered-question"]
                        self.assertCountEqual(ids, expected + ([room_question] if index == host_index else []))

    def test_a_finding_that_stays_keeps_its_first_time(self):
        self.ledger.record_findings("t", [{"invariant": "unplaced", "number": 5, "detail": "a"}], now=100)
        self.ledger.record_findings("t", [{"invariant": "unplaced", "number": 5, "detail": "b"}], now=900)
        self.assertEqual([(f["detail"], f["since"]) for f in self.ledger.findings("t")], [("b", 100)])

    def test_the_sweep_adds_no_board_calls(self):
        board = Counting([issue(5, ["bug"]), issue(6, ["status:ready", "role:builder"])], prs=[pr(60, "x-other")])
        self.dispatcher(board).housekeeping()
        with_sweep = list(board.calls)
        board.calls.clear()
        with mock.patch.object(dispatch.steward, "check", side_effect=AssertionError("off")):
            self.dispatcher(board).housekeeping()
        self.assertEqual(with_sweep, board.calls)

    def test_a_failing_sweep_does_not_stop_the_pass(self):
        with mock.patch.object(dispatch.steward, "check", side_effect=RuntimeError("boom")):
            actions = self.dispatcher(FakeBoard([issue(5, ["bug"])])).housekeeping()
        self.assertFalse(any("failed" in a for a in actions))

    def test_the_director_is_told_of_an_unplaced_issue_once(self):
        board = FakeBoard([issue(5, ["bug"]), issue(8, ["status:ready", "role:builder"])])
        d = self.dispatcher(board)
        self.assertIsNone(d.director_trigger())
        d.housekeeping()
        self.assertIn("#5 is open in the milestone with no status", d.director_trigger())
        d.housekeeping()
        self.assertIn("#5", d.director_trigger())         # still new: no director has run since
        run = self.ledger.start_run("t", None, "director", "claude")
        self.ledger.finish_run(run, "done")
        d.housekeeping()                                  # unchanged finding: not repeated
        self.assertIsNone(d.director_trigger())

    def test_an_unreconciled_issue_wakes_the_director_and_a_mark_clears_it(self):
        old = issue(5, ["status:ready", "role:builder"])
        old["createdAt"] = "2020-01-01T00:00:00Z"
        board = FakeBoard([old])
        d = self.dispatcher(board)
        d.housekeeping()
        self.assertEqual(self.ledger.findings("t"), [])   # no direction mark: nothing new
        self.ledger.mark("t", handshake.DIRECTION, 1_700_000_000)
        d.housekeeping()
        self.assertIn("#5 was opened before", d.director_trigger())
        self.ledger.mark("t", "reconciled:5", 1_700_000_100)
        d.housekeeping()
        self.assertEqual(self.ledger.findings("t"), [])

    def test_overdue_and_stale_findings_do_not_wake_the_director(self):
        board = FakeBoard([issue(7, ["owner:human"], body="Due: 2020-01-01")])
        d = self.dispatcher(board)
        d.housekeeping()
        self.assertEqual([f["invariant"] for f in self.ledger.findings("t")], ["owner-overdue"])
        self.assertIsNone(d.director_trigger())


class Digest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(Path(tmp.name) / "home")})
        env.start()
        self.addCleanup(env.stop)
        folder = Path(tmp.name) / "alpha"
        folder.mkdir()
        (folder / "room.toml").write_text('[project]\nname = "alpha"\n', encoding="utf-8")
        self.reg = registry.Registry()
        self.reg.projects["alpha"] = registry.Project("alpha", str(folder), 30)
        self.ledger = Ledger()
        self.addCleanup(self.ledger.close)

    def digest(self):
        return handshake.build_digest(self.reg, self.reg.projects["alpha"], self.ledger, now=1_800_000_000)

    def test_no_sweep_recorded_leaves_the_digest_as_it_was(self):
        self.assertNotIn("Board check", self.digest())
        self.assertTrue(self.digest().endswith("\n") and not self.digest().endswith("\n\n"))

    def test_the_digest_caps_the_board_check_and_counts_the_rest(self):
        found = [{"invariant": "unplaced", "number": n, "detail": f"#{n} unplaced."} for n in range(1, 31)]
        found.append({"invariant": "owner-overdue", "number": 99, "detail": "#99 overdue."})
        self.ledger.record_findings("alpha", found)
        self.ledger.mark("alpha", Ledger.SWEEP)
        lines = self.digest().split("## Board check, latest sweep\n")[1].splitlines()
        self.assertEqual(len(lines), handshake.BOARD_CAP + 1)
        self.assertEqual(lines[0], "- #99 overdue.")
        self.assertIn(f"and {31 - handshake.BOARD_CAP} more", lines[-1])

    def test_the_digest_lists_the_latest_findings_or_says_nothing_is_stale(self):
        self.ledger.record_findings("alpha", [{"invariant": "unplaced", "number": 5, "detail": "#5 has no label."}])
        self.assertIn("## Board check, latest sweep\n- #5 has no label.\n", self.digest())
        self.ledger.record_findings("alpha", [])
        self.assertIn("## Board check, latest sweep\nNothing stale.\n", self.digest())


if __name__ == "__main__":
    unittest.main()
