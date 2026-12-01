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


def _source_sizes(path: Path) -> tuple[int, dict[str, int]]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, {}
    size = len(source.splitlines())
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return size, {}
    return size, {
        node.name: node.end_lineno - node.lineno + 1
        for node in tree.body if isinstance(node, ast.ClassDef)
    }


class PlanningLoader(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.classes = {}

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
        return suite


def _discover_units(start: Path) -> tuple[list, int]:
    loader = PlanningLoader()
    suite = loader.discover(str(start))
    count = suite.countTestCases()
    if any(p.is_dir() and (p / "__init__.py").is_file() for p in start.iterdir()):
        # Package discovery can include hooks and tests under nested paths.
        return [(None, None, 0)], count
    units = []
    for path in start.glob("test_*.py"):
        size, class_sizes = _source_sizes(path)
        classes = loader.classes.get(path.resolve(), [])
        if len(classes) > 1:
            units.extend((path.name, name, class_sizes.get(name, 1)) for name in classes)
        else:
            units.append((path.name, None, size))
    units.sort(key=lambda unit: (-unit[2], unit[0], unit[1] or ""))
    return units, count


def _python_env(*paths: Path) -> dict:
    env = dict(os.environ)
    entries = [str(path) for path in paths]
    if env.get("PYTHONPATH"):
        entries.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def plan_units(start: Path) -> tuple[list, int]:
    # Keep discovery imports and any module globals out of the runner process.
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--plan", str(start)],
        env=_python_env(Path.cwd()), capture_output=True,
        encoding="utf-8", errors="replace", check=True,
    )
    units, count = json.loads(result.stdout)
    return [tuple(unit) for unit in units], count


def run_module(start: Path, name: str, cwd: Path, cls: str = None) -> dict:
    env = None
    if cls:
        cmd = [sys.executable, "-P", "-m", "unittest", f"{name[:-3]}.{cls}"]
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
    ap.add_argument("--plan", type=Path, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.plan is not None:
        with contextlib.redirect_stdout(sys.stderr):
            units, count = _discover_units(args.plan.resolve())
        print(json.dumps((units, count)))
        return 0
    start = Path(args.start).resolve()
    cwd = Path.cwd()
    t0 = time.perf_counter()
    try:
        units, _ = plan_units(start)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr, file=sys.stderr, end="")
        print("Test discovery failed.", file=sys.stderr)
        return 1
    if not units:
        print(f"no test modules found in {start}", file=sys.stderr)
        return 1
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        results = list(ex.map(lambda u: run_module(start, u[0], cwd, u[1]), units))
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
