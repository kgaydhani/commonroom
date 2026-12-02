"""No one machine's absolute paths in the status line, plugin or README (commonroom#569)."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\]|/Users/|/home/")


class NoMachinePaths(unittest.TestCase):
    def files(self):
        out = [ROOT / ".claude" / "settings.json", ROOT / "README.md"]
        out += [p for p in (ROOT / "plugin").rglob("*") if p.is_file() and p.suffix in {".json", ".py", ".md", ".toml"}]
        return out

    def test_no_drive_letters_or_home_folders(self):
        bad = []
        for p in self.files():
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if PATH_RE.search(line):
                    bad.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:80]}")
        self.assertEqual(bad, [])

    def test_status_line_resolves_from_project_folder(self):
        cmd = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))["statusLine"]["command"]
        self.assertIn("CLAUDE_PROJECT_DIR", cmd)
        self.assertTrue((ROOT / "room.py").exists())

    def test_readme_setup_order(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Setup", text)
        i, d, u = (text.index(f"room.py {c}`") for c in ("install", "doctor", "uninstall"))
        self.assertLess(i, d)
        self.assertLess(d, u)


if __name__ == "__main__":
    unittest.main()
