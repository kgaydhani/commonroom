"""commonroom#738: `[dispatch] hold_while` and `hold_while_max_hours` are checked when room.toml loads."""
import tempfile
import unittest
from pathlib import Path

from commonroom import config


class HoldWhileConfig(unittest.TestCase):
    def load(self, dispatch_text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "room.toml"
            path.write_text('[project]\nname = "demo"\nrepo = "o/demo"\n[dispatch]\n' + dispatch_text, encoding="utf-8")
            return config.load(path)

    def refused(self, text, key):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load(text)
        self.assertIn(key, str(ctx.exception))

    def test_bad_hold_while_is_refused_at_load(self):
        for text in ('hold_while = "data/refresh.lock"\n', 'hold_while = ["/etc/x"]\n', 'hold_while = ["C:/x"]\n',
                     'hold_while = ["C:x"]\n', 'hold_while = ["../x"]\n', 'hold_while = ["a/../../x"]\n',
                     "hold_while = ['a\\..\\x']\n", 'hold_while = [3]\n', 'hold_while = [""]\n'):
            with self.subTest(text=text):
                self.refused(text, "[dispatch] hold_while")

    def test_bad_max_hours_is_refused_at_load(self):
        for text in ('hold_while_max_hours = 0\n', 'hold_while_max_hours = -1\n', 'hold_while_max_hours = "6"\n',
                     'hold_while_max_hours = true\n'):
            with self.subTest(text=text):
                self.refused(text, "hold_while_max_hours")

    def test_valid_settings_load_unchanged(self):
        cfg = self.load('hold_while = ["data/refresh.lock", "run.lock"]\nhold_while_max_hours = 2.5\n')
        self.assertEqual(cfg["dispatch"], {"hold_while": ["data/refresh.lock", "run.lock"], "hold_while_max_hours": 2.5})
        self.assertEqual(self.load("")["dispatch"], {"hold_while": [], "hold_while_max_hours": 6})

    def test_load_text_refuses_too(self):
        with self.assertRaises(config.ConfigError):
            config.load_text('[dispatch]\nhold_while = "x"\n')


if __name__ == "__main__":
    unittest.main()
