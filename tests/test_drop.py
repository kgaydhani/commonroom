"""`room drop` (commonroom#592): a link or text lands as a note with its origin in a place's inbox; no place means home."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from commonroom import cli, drop, handshake, home, places


class DropTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "roomhome"
        self.notes = self.root / "notes"
        self.notes.mkdir()
        env = mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(self.home), "HOME": str(self.root),
                                           "USERPROFILE": str(self.root), "COMMONROOM_WORKER": ""})
        env.start()
        self.addCleanup(env.stop)
        data = places.load()
        data["places"][str(self.notes).lower()] = {"path": str(self.notes), "last": 1.0, "sessions": ["s"], "description": ""}
        places.save(data)
        home.create()

    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin)):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_link_to_a_named_place_lands_as_a_note_with_its_origin(self):
        before = sorted(p.name for p in self.notes.iterdir())
        code, out, _ = self.run_cli("drop", "notes", "https://example.com/chat/1", "--source", "phone app")
        self.assertEqual(code, 0, out)
        found = [n for d in (self.home / "place-inbox").iterdir() for n in handshake.read_notes(d)]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["from"], "drop")
        self.assertEqual(found[0]["text"], "https://example.com/chat/1")
        raw = next((self.home / "place-inbox").glob("*/inbox/*.md")).read_text(encoding="utf-8")
        self.assertIn("origin: link", raw)
        self.assertIn("source: phone app", raw)
        self.assertEqual(sorted(p.name for p in self.notes.iterdir()), before)   # nothing written into the owner's folder

    def test_no_place_goes_to_home_and_text_can_come_from_stdin(self):
        code, _, _ = self.run_cli("drop", "-", stdin="a paragraph\nfrom elsewhere\n")
        self.assertEqual(code, 0)
        notes = handshake.read_notes(self.home / "home")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["text"], "a paragraph\nfrom elsewhere")
        self.assertIn("origin: text", next((self.home / "home" / "inbox").glob("*.md")).read_text(encoding="utf-8"))

    def test_words_that_do_not_start_with_a_place_are_all_text(self):
        self.run_cli("drop", "remember", "the milk")
        self.assertEqual(handshake.read_notes(self.home / "home")[0]["text"], "remember the milk")

    def test_refusals(self):
        self.assertEqual(self.run_cli("drop", "-", stdin="  ")[0], 1)
        with mock.patch.dict(os.environ, {"COMMONROOM_HOME": str(self.root / "empty")}):
            code, _, err = self.run_cli("drop", "hello")
        self.assertEqual(code, 1)
        self.assertIn("room home", err)
        self.assertRaises(drop.DropError, drop.resolve, places.load(), "nowhere")


if __name__ == "__main__":
    unittest.main()
