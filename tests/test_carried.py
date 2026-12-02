"""Glance 2 (commonroom#586): context share and other-places' share per week, from fixture transcripts in a scratch home."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from commonroom import carried, glance, registry
from commonroom.ledger import Ledger

NOW = datetime(2026, 12, 2, 12, 0).timestamp()       # a Wednesday
LAST = datetime(2026, 11, 25, 12, 0).timestamp()


def line(at, mid, cwd, usage, tools=()):
    content = [{"type": "tool_use", "id": f"{mid}-{i}", "name": "Read", "input": inp} for i, inp in enumerate(tools)]
    return json.dumps({"type": "assistant", "timestamp": datetime.fromtimestamp(at).astimezone().isoformat(), "sessionId": "s",
                       "cwd": cwd, "message": {"id": mid, "model": "m", "content": content, "usage": usage}})


class Carried(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.b = self.root / "alpha", self.root / "beta"
        for d in (self.a, self.b, self.root / "projects" / "x"):
            d.mkdir(parents=True)
        self.places = {"places": {carried.sessions.path_key(self.a): {}, carried.sessions.path_key(self.b): {}}, "files": {}}
        carried._cache.clear()

    def run_weekly(self, lines):
        (self.root / "projects" / "x" / "s.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return carried.weekly(NOW, registry.Registry(), self.root / "projects", self.places)

    def test_context_share_per_week_counts_each_call_once(self):
        u1 = {"input_tokens": 10, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 80, "output_tokens": 999}
        u2 = {"input_tokens": 50, "cache_read_input_tokens": 50}
        r = self.run_weekly([line(NOW - 60, "m1", str(self.a), u1), line(NOW - 59, "m1", str(self.a), u1),
                             line(LAST, "m2", str(self.a), u2)])
        this, last = r["context"]["weeks"][0], r["context"]["weeks"][1]
        self.assertEqual((this["cache_read"], this["input"], this["share"]), (80, 100, 0.8))
        self.assertEqual((last["cache_read"], last["input"], last["share"]), (50, 100, 0.5))
        self.assertIsNone(r["context"]["weeks"][2]["share"])
        self.assertTrue(r["context"]["how"] and r["context"]["leaves_out"])

    def test_calls_into_another_places_folder_are_counted(self):
        u = {"input_tokens": 1}
        mine, other = str(self.a / "f.py"), str(self.b / "g.py")
        r = self.run_weekly([line(NOW - 5, "m1", str(self.a), u, [{"file_path": mine}, {"file_path": other}, {"command": "ls"},
                                                              {"file_path": "rel.py"}, {"path": str(self.root / "nowhere" / "z")}])])
        w = r["foreign"]["weeks"][0]
        self.assertEqual((w["foreign"], w["calls"]), (1, 4))   # the shell call names no path; the unknown folder is no place
        self.assertEqual(w["share"], 0.25)
        self.assertTrue(r["foreign"]["how"] and "no path" in r["foreign"]["leaves_out"])

    def test_session_in_no_known_place_and_worker_lines_are_left_out(self):
        u = {"input_tokens": 1}
        r = self.run_weekly([line(NOW - 5, "m1", str(self.root / "elsewhere"), u, [{"file_path": str(self.b / "g")}])])
        self.assertEqual(r["foreign"]["weeks"][0]["calls"], 0)

    def test_page_layer_carries_it_and_a_failure_is_said(self):
        home = self.root / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(home)}):
            ledger = Ledger(synchronous="OFF")
            self.addCleanup(ledger.close)
            c = glance.layer(ledger, NOW, reg=registry.Registry(), transcripts=self.root / "projects")["carried"]
            self.assertEqual(len(c["context"]["weeks"]), carried.WEEKS)
            with mock.patch.object(carried, "weekly", side_effect=OSError("x")):
                self.assertIn("error", glance.layer(ledger, NOW)["carried"])


if __name__ == "__main__":
    unittest.main()
