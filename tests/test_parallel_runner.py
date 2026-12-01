import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "parallel.py"

PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"
FAIL = "import unittest\nclass F(unittest.TestCase):\n    def test_broken(self): self.fail('boom')\n"
BADIMPORT = "import no_such_module_xyz\n"


def run(files, *, discover=False):
    with tempfile.TemporaryDirectory() as d:
        for name, body in files.items():
            path = Path(d) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8", newline="\n")
        args = (["-m", "unittest", "discover", "-s", d] if discover else
                [str(RUNNER), "--start", d, "--jobs", "2"])
        p = subprocess.run([sys.executable, *args], cwd=d, capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr


class ParallelRunnerTests(unittest.TestCase):
    def test_all_pass(self):
        code, out = run({"test_one.py": PASS, "test_two.py": PASS})
        self.assertEqual(code, 0, out)
        self.assertIn("Ran 4 tests", out)
        self.assertEqual(out.rstrip().splitlines()[-1], "OK")

    def test_failure_names_module_and_test(self):
        code, out = run({"test_one.py": PASS, "test_bad.py": FAIL})
        self.assertEqual(code, 1)
        self.assertIn("Ran 3 tests", out)
        self.assertIn("test_bad.py", out)
        self.assertIn("test_broken", out)
        self.assertIn("FAILED (failures=1)", out)

    def test_import_error_names_module(self):
        code, out = run({"test_one.py": PASS, "test_imp.py": BADIMPORT})
        self.assertEqual(code, 1)
        self.assertIn("test_imp.py", out)
        self.assertIn("FAILED", out)


TWO = (
    "import unittest\n"
    "class A(unittest.TestCase):\n    def test_a(self): pass\n"
    "class B(unittest.TestCase):\n    def test_b(self): pass\n"
    "    def test_c(self): self.fail('boom')\n"
)
BIG = ("class Big(unittest.TestCase):\n"
       + "".join(f"    def test_{i}(self): pass\n" for i in range(9)))


def load_runner():
    spec = importlib.util.spec_from_file_location("parallel_under_test", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def plan(files):
    with tempfile.TemporaryDirectory() as d:
        for name, body in files.items():
            (Path(d) / name).write_text(body, encoding="utf-8", newline="\n")
        return load_runner().plan_units(Path(d))[0]


class SplitTests(unittest.TestCase):
    def test_failure_in_one_class_names_module_and_class(self):
        code, out = run({"test_two.py": TWO, "test_one.py": PASS})
        self.assertEqual(code, 1, out)
        self.assertIn("Ran 5 tests", out)
        self.assertIn("MODULE FAILED: test_two.py::B", out)
        self.assertNotIn("test_two.py::A", out)
        self.assertIn("FAILED (failures=1)", out)

    def test_units_start_largest_first_and_single_class_stays_whole(self):
        units = plan({"test_two.py": TWO + BIG, "test_single.py": PASS})
        sizes = [u[2] for u in units]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual(units[0][:2], ("test_two.py", "Big"))
        self.assertEqual(len([u for u in units if u[0] == "test_two.py"]), 3)
        self.assertEqual([u[:2] for u in units if u[0] == "test_single.py"],
                         [("test_single.py", None)])

    def test_import_error_keeps_module_whole(self):
        body = ("import unittest\nfrom elsewhere import Base\n"
                "class A(unittest.TestCase):\n    def test_a(self): pass\n"
                "class B(Base):\n    pass\n")
        self.assertEqual([u[:2] for u in plan({"test_x.py": body})], [("test_x.py", None)])

    def test_imported_cases_match_discovery(self):
        local = TWO.replace("self.fail('boom')", "pass")
        files = {
            "pkg/shared.py": PASS,
            "helper.py": "from pkg.shared import T\nclass Base(T): pass\n",
            "test_direct.py": "from pkg.shared import T, T as Alias\n" + local,
            "test_indirect.py": "from helper import Base\n" + local,
        }
        serial_code, serial_out = run(files, discover=True)
        code, out = run(files)
        self.assertEqual(serial_code, 0, serial_out)
        self.assertEqual(code, 0, out)
        self.assertIn("Ran 12 tests", serial_out)
        self.assertIn("Ran 12 tests", out)

    def test_local_subclass_of_testcase_is_a_unit(self):
        body = ("import unittest\nclass Base(unittest.TestCase):\n    def test_a(self): pass\n"
                "class Sub(Base):\n    def test_b(self): pass\n")
        self.assertEqual(sorted(u[1] for u in plan({"test_x.py": body})), ["Base", "Sub"])

    def test_classes_built_on_a_sibling_modules_base_are_split(self):
        base = "import unittest\nclass Base(unittest.TestCase):\n    def test_a(self): pass\n"
        user = ("import unittest\nfrom test_base import Base\n"
                "class A(Base):\n    def test_b(self): pass\n"
                "class B(unittest.TestCase):\n    def test_c(self): pass\n")
        units = plan({"test_base.py": base, "test_user.py": user})
        self.assertEqual(sorted(u[1] for u in units if u[0] == "test_user.py"),
                         ["A", "B", "Base"])
        code, out = run({"test_base.py": base, "test_user.py": user})
        self.assertEqual(code, 0, out)
        self.assertIn("Ran 5 tests", out)  # same count as one process per module


MIXED = ("import unittest\n" + BIG
         + "class Small(unittest.TestCase):\n    def test_s(self): pass\n")
BIGFAIL = BIG.replace("def test_3(self): pass", "def test_3(self): self.fail('boom')")


def plan_with(files, limit):
    with tempfile.TemporaryDirectory() as d:
        for name, body in files.items():
            (Path(d) / name).write_text(body, encoding="utf-8", newline="\n")
        return load_runner().plan_units(Path(d), limit)[0]


class BatchTests(unittest.TestCase):
    def test_big_class_splits_into_method_batches_small_stays_whole(self):
        units = plan_with({"test_m.py": MIXED}, 4)
        big = [u for u in units if u[1] == "Big"]
        self.assertEqual(len(big), 3)
        self.assertEqual(sorted(m for u in big for m in u[3]),
                         sorted(f"test_{i}" for i in range(9)))
        self.assertTrue(all(len(u[3]) <= 4 for u in big))
        self.assertEqual([u[3] for u in units if u[1] == "Small"], [None])

    def test_class_at_threshold_is_not_split(self):
        units = plan_with({"test_m.py": MIXED}, 9)
        self.assertEqual([u[3] for u in units], [None, None])

    def test_single_class_module_over_threshold_splits(self):
        units = plan_with({"test_m.py": "import unittest\n" + BIG}, 4)
        self.assertEqual(len(units), 3)

    def test_batches_balanced_by_source_lines(self):
        sizes = {"a": 10, "b": 1, "c": 1, "d": 1, "e": 9, "f": 1}
        batches = load_runner().split_methods(sizes, 3)
        loads = sorted(sum(sizes[m] for m in b) for b in batches)
        self.assertEqual(len(batches), 2)
        self.assertLessEqual(loads[1] - loads[0], 9)

    def test_same_count_as_discover(self):
        files = {"test_m.py": MIXED}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "test_m.py").write_text(MIXED, encoding="utf-8", newline="\n")
            p = subprocess.run([sys.executable, str(RUNNER), "--start", d, "--jobs", "2",
                                "--max-class-tests", "4"], cwd=d, capture_output=True, text=True)
            q = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", d],
                               cwd=d, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Ran 10 tests", p.stdout)
        self.assertIn("Ran 10 tests", q.stderr)

    def test_failure_in_batch_prints_traceback_and_module(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "test_m.py").write_text("import unittest\n" + BIGFAIL,
                                               encoding="utf-8", newline="\n")
            p = subprocess.run([sys.executable, str(RUNNER), "--start", d, "--jobs", "2",
                                "--max-class-tests", "4"], cwd=d, capture_output=True, text=True)
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, 1, out)
        self.assertIn("MODULE FAILED: test_m.py::Big", out)
        self.assertIn("Traceback", out)
        self.assertIn("test_3", out)
        self.assertIn("Ran 9 tests", out)


if __name__ == "__main__":
    unittest.main()
