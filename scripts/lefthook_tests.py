"""Pre-commit helper: run only the unit tests affected by the staged files.

Follows DevSecNinja/.github ADR 0016 (scoped pre-commit tests). For each path:

1. ``tests/test_*.py`` selects itself.
2. Manifests, tool pins, the hook config, ``config/``, fixtures, shared test helpers and the
   shared ``models``/``__init__`` modules select the full suite.
3. ``src/wazzup/<module>.py`` selects every test that imports the module,
   directly or through other ``src/wazzup`` modules (derived with ``ast``).
4. A path that a test names as a string literal (``"public/app.js"``), or a
   path under a directory a test names, selects that test.
5. JavaScript-only paths select nothing; the ``js-tests`` hook covers them.
6. Unknown paths select the full suite.

CI always runs the full suite (``task ci``). ``tests/test_lefthook_tests.py``
guards this mapping against rot.

Usage: lefthook_tests.py [--print] <staged file>...
  --print  print the selected test modules (or "full") instead of running them
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "wazzup"
TESTS = ROOT / "tests"
TIMEOUT_SECONDS = 300

# Shared modules: imported by nearly every module.
SHARED_MODULES = {"__init__", "models"}
# Manifests, tool pins, runner config, fixtures and config read through src
# defaults: a change here runs the full suite.
FULL_SUITE_PATHS = {"requirements.txt", "pyproject.toml", ".python-version", ".mise.toml", "Taskfile.yml", ".lefthook.toml"}
FULL_SUITE_PREFIXES = ("config/", "tests/fixtures/")
# Covered by the js-tests hook, not by the Python tests.
JS_ONLY_PREFIXES = ("worker/src/", "worker/test/", "tests/js/")
# Run by the python-checks hook; no unit test covers them.
NO_TESTS = {"scripts/check_format.py", "scripts/lint.py"}
# The mapper's own test names many paths as test data, so it is mapped
# explicitly instead of through the literal-path rule.
SELF_TEST = "tests/test_lefthook_tests.py"
SELF_INPUTS = {"scripts/lefthook_tests.py"}

FULL = "full"


def _module_imports(path: Path) -> set[str]:
    """Return the wazzup module names imported by a Python file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "wazzup" and len(parts) > 1:
                    found.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = node.module.split(".")[0] if node.module else None
            elif node.module and node.module.split(".")[0] == "wazzup":
                parts = node.module.split(".")
                base = parts[1] if len(parts) > 1 else None
            else:
                continue
            if base:
                found.add(base)
            else:
                found.update(alias.name for alias in node.names)
    return {name for name in found if (SRC / f"{name}.py").exists()}


def _closure(modules: set[str], graph: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(modules)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        stack.extend(graph.get(name, ()))
    return seen


def _string_constants(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _test_index() -> dict[str, tuple[set[str], set[str]]]:
    """Map each test file to (wazzup modules it depends on, strings it contains).

    A test "names" a path when one of its string literals equals the path. The
    mapper's own test gets no names, so the literal-path rule skips it.
    """
    graph = {path.stem: _module_imports(path) for path in SRC.glob("*.py")}
    index = {}
    for path in sorted(TESTS.glob("test_*.py")):
        name = path.relative_to(ROOT).as_posix()
        names = set() if name == SELF_TEST else _string_constants(path)
        index[name] = (_closure(_module_imports(path), graph), names)
    return index


def _names(names: set[str], path: str) -> bool:
    """Whether a test names the path, or a directory it builds the path from.

    ``f".github/agents/{name}.agent.md"`` and ``Path(".github/workflows") / name``
    leave the directory as a string constant, so a staged file under it selects
    the test too.
    """
    if path in names:
        return True
    for name in names:
        directory = name.rstrip("/")
        if directory and path.startswith(directory + "/") and (ROOT / directory).is_dir():
            return True
    return False

def select(paths: list[str]) -> list[str] | str:
    """Return the test files to run, or FULL for the whole suite."""
    if not paths:
        return FULL
    index = _test_index()
    selected: set[str] = set()
    for raw in paths:
        path = raw.replace("\\", "/").removeprefix("./")
        if path in index:
            selected.add(path)
            continue
        if path in FULL_SUITE_PATHS or path.startswith(FULL_SUITE_PREFIXES):
            return FULL
        if path.startswith("tests/") and path.endswith(".py"):
            return FULL  # a shared test helper
        if path.startswith("src/wazzup/") and path.endswith(".py") and path.count("/") == 2:
            module = Path(path).stem
            if module in SHARED_MODULES:
                return FULL
            users = {test for test, (deps, _) in index.items() if module in deps}
            users |= {test for test, (_, names) in index.items() if path in names}
            if not users:
                return FULL
            selected |= users
            continue
        users = {test for test, (_, names) in index.items() if _names(names, path)}
        if path in SELF_INPUTS:
            users.add(SELF_TEST)
        if users:
            selected |= users
        elif path.startswith(JS_ONLY_PREFIXES) or path in NO_TESTS:
            continue
        else:
            return FULL
    return sorted(selected)


def main(argv: list[str]) -> int:
    print_only = bool(argv) and argv[0] == "--print"
    if print_only:
        argv = argv[1:]
    selection = select(argv)
    if print_only:
        print(selection if selection == FULL else "\n".join(selection))
        return 0
    if not selection:
        return 0
    if selection == FULL:
        command = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
    else:
        modules = [test.removesuffix(".py").replace("/", ".") for test in selection]
        command = [sys.executable, "-m", "unittest", *modules]
    env = {**os.environ, "PYTHONPATH": "src"}
    try:
        return subprocess.run(command, cwd=ROOT, env=env, timeout=TIMEOUT_SECONDS, check=False).returncode
    except subprocess.TimeoutExpired:
        print(f"Tests did not finish within {TIMEOUT_SECONDS} seconds.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
