"""commonroom#645: an off-schedule meter reset and an out-of-spread model weight become steward findings, and reach the
director through the ledger's findings like the others. Temporary ledger and home; nothing reads the live room."""
import json
import os
import time
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from commonroom import config, dispatch, handshake, person, registry, steward, weights
from commonroom.ledger import Ledger
from tests import notrials
from tests.test_dispatch import FakeBoard, cfg_with
from tests.test_steward import issue

setUpModule, tearDownModule = notrials.start, notrials.stop

DAY = 86400.0
T0 = 1_800_000_000.0


def reading(at, pct, resets):
    return {"first_seen": at, "observed_at": at, "used_pct": pct, "resets_at": resets}


def fit(date, dpp, spread=0.01):
    return {"date": date, "meter": "seven_day", "days": 8, "spread": 0.1, "reset_days": [], "left_out": [],
            "models": {"opus": {"dollars_per_point": dpp, "spread": spread}}}


class OffSchedule(unittest.TestCase):
    def test_alternating_sources_count_only_new_highs(self):
        start = T0 - T0 % DAY
        due = start + 5 * 3600
        for disagreement in (1, 2):
            with self.subTest(disagreement=disagreement):
                rs = []
                for i, pct in enumerate((31, 31, 33, 33 - disagreement, 33, 35, 35 - disagreement, 35)):
                    source = "stream" if i % 2 else "usage-screen"
                    rs.append(dict(reading(start + i * 1800, pct, due), source=source))
                self.assertEqual(steward.off_schedule_resets(rs, "five_hour", start), [])
                day = datetime.fromtimestamp(start, timezone.utc).date().isoformat()
                self.assertEqual(weights.daily_rises(rs), ({day: 4.0}, []))

    def test_ten_point_drop_two_hours_early_with_unchanged_due(self):
        due = T0 + 5 * 3600
        at = due - 2 * 3600
        rs = [reading(T0, 31, due), reading(at, 21, due), reading(at + 60, 24, due)]
        self.assert_early_reset(rs, at, expected_rise=3.0)

    def test_due_moves_early_even_though_meter_rises(self):
        due = T0 + 5 * 3600
        at = due - 2 * 3600
        rs = [reading(T0, 31, due), reading(at, 32, due + 3600)]
        self.assert_early_reset(rs, at)

    def assert_early_reset(self, readings, at, expected_rise=None):
        found = steward.off_schedule_resets(readings, "five_hour", T0)
        self.assertEqual([f["invariant"] for f in found], ["off-schedule-reset"])
        day = datetime.fromtimestamp(at, timezone.utc).date().isoformat()
        expected_rises = {} if expected_rise is None else {day: expected_rise}
        self.assertEqual(weights.daily_rises(readings), (expected_rises, [day]))

    def test_reset_two_days_early_is_a_finding_and_names_the_day(self):
        due = T0 + 4 * DAY
        rs = [reading(T0, 40.0, due), reading(T0 + 2 * DAY, 3.0, T0 + 9 * DAY)]
        found = steward.off_schedule_resets(rs, "seven_day", T0)
        self.assertEqual([f["invariant"] for f in found], ["off-schedule-reset"])
        self.assertIn("2.0 days before", found[0]["detail"])
        self.assertIn("seven_day", found[0]["detail"])

    def test_a_scheduled_reset_gives_none(self):
        due = T0 + 2 * DAY
        rs = [reading(T0, 40.0, due), reading(due + 60, 1.0, due + 7 * DAY), reading(due + DAY, 9.0, due + 7 * DAY)]
        self.assertEqual(steward.off_schedule_resets(rs, "seven_day", T0), [])

    def test_old_resets_age_out(self):
        rs = [reading(T0, 40.0, T0 + 4 * DAY), reading(T0 + 2 * DAY, 3.0, T0 + 9 * DAY)]
        self.assertEqual(steward.off_schedule_resets(rs, "seven_day", T0 + 3 * DAY), [])


class OddWeights(unittest.TestCase):
    base = [fit(f"2026-11-0{d}", v) for d, v in zip(range(1, 7), (1.0, 1.05, 0.95, 1.0, 1.02, 0.98))]

    def test_a_day_outside_the_spread_names_model_and_day(self):
        found = steward.odd_weights(self.base + [fit("2026-11-07", 2.0)], "seven_day")
        self.assertEqual(len(found), 1)
        self.assertIn("opus", found[0]["detail"])
        self.assertIn("2026-11-07", found[0]["detail"])

    def test_a_normal_day_gives_none(self):
        self.assertEqual(steward.odd_weights(self.base + [fit("2026-11-07", 1.03)], "seven_day"), [])

    def test_too_little_history_gives_none(self):
        self.assertEqual(steward.odd_weights([fit("2026-11-01", 1.0), fit("2026-11-02", 5.0)], "seven_day"), [])


class Reach(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.ledger = Ledger(self.home / "room.sqlite3")
        self.addCleanup(self.ledger.close)
        env = mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(config.HOST_ENV, None)
        self.reg = registry.Registry()
        self.dispatchers = []
        for n, name in enumerate(("alpha", "beta"), 1):
            root = self.home / name
            root.mkdir()
            (root / "room.toml").write_text(f'[project]\nname = "{name}"\n', encoding="utf-8")
            self.reg.projects[name] = registry.Project(name, str(root), 10)
            cfg = cfg_with(root)
            cfg["project"]["name"] = name
            board = FakeBoard([issue(n, milestone=cfg["goal"]["milestone"])])
            self.dispatchers.append(dispatch.Dispatcher(cfg, self.ledger, board=board, log=lambda *_: None))
        (self.home / registry.FILENAME).write_text(
            "".join(f'[projects.{p.name}]\npath = {json.dumps(p.path)}\nshare = 10\n'
                    for p in self.reg.projects.values()), encoding="utf-8")

    def seed_meters(self):
        now = time.time()
        for pct, at, resets in ((40.0, now - 2.5 * DAY, now + DAY), (3.0, now - DAY, now + 6 * DAY)):
            self.ledger.record_usage([{"provider": "claude", "window": "seven_day", "used_pct": pct, "resets_at": resets,
                                       "source": "test"}], now=at)
        rows = OddWeights.base + [fit("2026-11-07", 2.0)]
        (self.home / weights.FILENAME).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_shared_meters_are_recorded_once_and_other_findings_stay_project_local(self):
        host, guest = self.dispatchers
        with mock.patch.object(dispatch.Dispatcher, "collect_tokens"):
            host.housekeeping()
            guest.housekeeping()
            before = {d.project: self.ledger.findings(d.project) for d in self.dispatchers}
            self.seed_meters()
            guest.housekeeping()
            self.assertEqual(self.ledger.findings(steward.METER_SCOPE), [])
            host.housekeeping()
            meters = self.ledger.findings(steward.METER_SCOPE)
            self.assertCountEqual([f["invariant"] for f in meters], ["off-schedule-reset", "odd-weight"])
            guest.housekeeping()
        self.assertEqual(self.ledger.findings(steward.METER_SCOPE), meters)
        for n, d in enumerate(self.dispatchers, 1):
            self.assertEqual([(f["invariant"], f["number"]) for f in before[d.project]], [("unplaced", n)])
            self.assertEqual(self.ledger.findings(d.project), before[d.project])
            with mock.patch.object(handshake, "_self_sufficient", return_value=""):
                digest = handshake.build_digest(self.reg, self.reg.projects[d.project], self.ledger)
            for f in meters + before[d.project]:
                self.assertEqual(digest.count(f["detail"]), 1)
            other = guest if d is host else host
            self.assertNotIn(before[other.project][0]["detail"], digest)

    def test_a_stale_person_line_is_one_room_finding_and_the_file_is_untouched(self):
        """commonroom#694: raised once for the room, not once per project; an old line is raised, a new one is not."""
        host, guest = self.dispatchers
        person.add("old fact", self.home, date.today().replace(year=date.today().year - 2))
        person.add("new fact", self.home, date.today())
        before = person.path(self.home).read_bytes()
        with mock.patch.object(dispatch.Dispatcher, "collect_tokens"):
            guest.housekeeping()
            host.housekeeping()
            guest.housekeeping()
        stale = [f for f in self.ledger.findings(steward.METER_SCOPE) if f["invariant"] == "stale-person-line"]
        self.assertEqual([f["number"] for f in stale], [1])
        for d in self.dispatchers:
            self.assertEqual([f for f in self.ledger.findings(d.project) if f["invariant"] == "stale-person-line"], [])
            with mock.patch.object(handshake, "_self_sufficient", return_value=""):
                digest = handshake.build_digest(self.reg, self.reg.projects[d.project], self.ledger)
            self.assertEqual(digest.count(stale[0]["detail"]), 1)
        self.assertEqual(person.path(self.home).read_bytes(), before)

    def test_legacy_heartbeat_host_reports_and_a_different_room_home_is_ignored(self):
        first, host = self.dispatchers
        self.seed_meters()
        with mock.patch.dict(os.environ, {config.HOST_ENV: str(host.root)}):
            first.sweep([], [])
            with mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(self.home / "other")}):
                host.sweep([], [])
            self.assertEqual(self.ledger.findings(steward.METER_SCOPE), [])
            host.sweep([], [])
            self.assertCountEqual([f["invariant"] for f in self.ledger.findings(steward.METER_SCOPE)],
                                  ["off-schedule-reset", "odd-weight"])


if __name__ == "__main__":
    unittest.main()
