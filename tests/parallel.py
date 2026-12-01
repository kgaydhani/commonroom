"""Run the test suite one module or test class per process, in parallel (standard library only).

    python tests/parallel.py [--jobs N] [--start DIR]

Discovers the same test_*.py modules as `python -m unittest discover -s tests`,
runs each with unittest in its own process, and prints unittest-style output:
failures with tracebacks and module names, then `Ran N tests in Xs` and
`OK` or `FAILED (...)`. Exits 0 only when every module passed.
"""
import argparse
import ast
import contextlib
import json
import os
import re
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAN = re.compile(r"^Ran (\d+) tests? in", re.M)
COUNTS = re.compile(r"^FAILED \((.*)\)\s*$", re.M)


DEFAULT_MAX_CLASS_TESTS = 20


def _source_sizes(path: Path) -> tuple[int, dict[str, int], dict[tuple[str, str], int]]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, {}, {}
    size = len(source.splitlines())
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return size, {}, {}
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    methods = {
        (cls.name, fn.name): fn.end_lineno - fn.lineno + 1
        for cls in classes for fn in cls.body
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    return size, {c.name: c.end_lineno - c.lineno + 1 for c in classes}, methods


def split_methods(sizes: dict[str, int], max_tests: int) -> list[list[str]]:
    """Batches of test method names, balanced by source lines (largest first)."""
    count = -(-len(sizes) // max(1, max_tests))
    batches = [[] for _ in range(count)]
    loads = [0] * count
    for name in sorted(sizes, key=lambda n: (-sizes[n], n)):
        i = loads.index(min(loads))
        batches[i].append(name)
        loads[i] += sizes[name]
    return [sorted(b) for b in batches]


class PlanningLoader(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.classes = {}
        self.modules = {}

    def loadTestsFromModule(self, module, *, pattern=None):
        suite = super().loadTestsFromModule(module, pattern=pattern)
        if getattr(module, "load_tests", None) is None:
            # Use the names on the discovered module, including aliases. A class
            # imported under two names is loaded twice by unittest.
            names = []
            for name in dir(module):
                value = getattr(module, name)
                if (isinstance(value, type) and issubclass(value, unittest.TestCase)
                        and value not in (unittest.TestCase, unittest.FunctionTestCase)):
                    names.append(name)
            self.classes[Path(module.__file__).resolve()] = names
            self.modules[Path(module.__file__).resolve()] = module
        return suite


def _discover_units(start: Path, max_class_tests: int = DEFAULT_MAX_CLASS_TESTS) -> tuple[list, int]:
    loader = PlanningLoader()
    suite = loader.discover(str(start))
    count = suite.countTestCases()
    if any(p.is_dir() and (p / "__init__.py").is_file() for p in start.iterdir()):
        # Package discovery can include hooks and tests under nested paths.
        return [(None, None, 0, None)], count
    units = []
    for path in start.glob("test_*.py"):
        size, class_sizes, method_sizes = _source_sizes(path)
        classes = loader.classes.get(path.resolve(), [])
        module = loader.modules.get(path.resolve())
        big = module is not None and any(
            len(loader.getTestCaseNames(getattr(module, n))) > max_class_tests
            for n in classes)
        if len(classes) > 1 or big:
            for name in classes:
                cls = getattr(loader.modules[path.resolve()], name)
                tests = loader.getTestCaseNames(cls)
                if len(tests) > max_class_tests:
                    sizes = {t: method_sizes.get((name, t), 1) for t in tests}
                    for batch in split_methods(sizes, max_class_tests):
                        units.append((path.name, name,
                                      sum(sizes[t] for t in batch), batch))
                else:
                    units.append((path.name, name, class_sizes.get(name, 1), None))
        else:
            units.append((path.name, None, size, None))
    units.sort(key=lambda unit: (-unit[2], unit[0], unit[1] or ""))
    return units, count


def _python_env(*paths: Path) -> dict:
    env = dict(os.environ)
    entries = [str(path) for path in paths]
    if env.get("PYTHONPATH"):
        entries.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def plan_units(start: Path, max_class_tests: int = DEFAULT_MAX_CLASS_TESTS) -> tuple[list, int]:
    # Keep discovery imports and any module globals out of the runner process.
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--plan", str(start),
         "--max-class-tests", str(max_class_tests)],
        env=_python_env(Path.cwd()), capture_output=True,
        encoding="utf-8", errors="replace", check=True,
    )
    units, count = json.loads(result.stdout)
    return [tuple(unit) for unit in units], count


def run_module(start: Path, name: str, cwd: Path, cls: str = None,
               methods: list = None) -> dict:
    env = None
    if cls:
        cmd = [sys.executable, "-P", "-m", "unittest", f"{name[:-3]}.{cls}"]
        if methods:
            cmd = cmd[:-1] + [f"{name[:-3]}.{cls}.{m}" for m in methods]
        env = _python_env(start, cwd)
    else:
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(start)]
        if name:
            cmd.extend(["-p", name])
    label = f"{name}::{cls}" if cls else name or "discovery"
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env)
        out, code = p.stderr + p.stdout, p.returncode
    except OSError as exc:
        out, code = f"could not start: {exc}\n", 1
    m = RAN.search(out)
    ran = int(m.group(1)) if m else 0
    if cls and m and ran == 0 and code == 5:
        code = 0  # a base class with no tests of its own, nothing to run
    fails = errs = 0
    c = COUNTS.search(out)
    if c:
        for key, val in re.findall(r"(\w+)=(\d+)", c.group(1)):
            if key == "failures":
                fails += int(val)
            elif key == "errors":
                errs += int(val)
    if code != 0 and not (fails or errs):
        errs = 1  # crashed without a unittest summary
    return {"module": label, "ran": ran, "failures": fails, "errors": errs,
            "code": code, "output": out}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 8))
    ap.add_argument("--start", default=str(Path(__file__).resolve().parent))
    ap.add_argument("--max-class-tests", type=int, default=DEFAULT_MAX_CLASS_TESTS,
                    help="classes with more test methods run as several processes")
    ap.add_argument("--plan", type=Path, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.plan is not None:
        with contextlib.redirect_stdout(sys.stderr):
            units, count = _discover_units(args.plan.resolve(), args.max_class_tests)
        print(json.dumps((units, count)))
        return 0
    start = Path(args.start).resolve()
    cwd = Path.cwd()
    t0 = time.perf_counter()
    try:
        units, _ = plan_units(start, args.max_class_tests)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr, file=sys.stderr, end="")
        print("Test discovery failed.", file=sys.stderr)
        return 1
    if not units:
        print(f"no test modules found in {start}", file=sys.stderr)
        return 1
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        results = list(ex.map(lambda u: run_module(start, u[0], cwd, u[1], u[3] if len(u) > 3 else None), units))
    elapsed = time.perf_counter() - t0
    ran = fails = errs = 0
    for r in results:
        ran += r["ran"]
        fails += r["failures"]
        errs += r["errors"]
        if r["code"] != 0:
            print("=" * 70)
            print(f"MODULE FAILED: {r['module']} (exit {r['code']})")
            print(r["output"].rstrip())
    print("-" * 70)
    print(f"Ran {ran} tests in {elapsed:.3f}s\n")
    bad = [r for r in results if r["code"] != 0]
    if not bad:
        print("OK")
        return 0
    parts = []
    if fails:
        parts.append(f"failures={fails}")
    if errs:
        parts.append(f"errors={errs}")
    print(f"FAILED ({', '.join(parts) or 'errors=1'})")
    print("Failing modules: " + ", ".join(r["module"] for r in bad))
    return 1


if __name__ == "__main__":
    sys.exit(main())
