"""Rot guard for scripts/lefthook_tests.py, the scoped pre-commit test mapper (ADR 0016)."""

from __future__ import annotations

import fnmatch
import importlib.util
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAPPER = ROOT / "scripts" / "lefthook_tests.py"

spec = importlib.util.spec_from_file_location("lefthook_tests", MAPPER)
mapper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mapper)

FULL = mapper.FULL


def hook_globs(command: str) -> list[str]:
    config = tomllib.loads((ROOT / ".lefthook.toml").read_text(encoding="utf-8"))
    return config["pre-commit"]["commands"][command]["glob"]


def matches(path: str, globs: list[str]) -> bool:
    # lefthook's default glob matcher lets `*` cross `/`, like fnmatch.
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in globs)


def tracked_files() -> list[str]:
    # Walk the tree instead of `git ls-files`, which fails in a linked worktree
    # whose .git file points at a path from another OS (Windows git, WSL tests).
    skip = {".git", "node_modules", "__pycache__", ".venv", ".wrangler", ".state"}
    files = []
    for path in ROOT.rglob("*"):
        relative = path.relative_to(ROOT)
        if path.is_file() and not skip.intersection(relative.parts) and relative.parts[:2] != ("public", "data"):
            files.append(relative.as_posix())
    return files


class LefthookTestsMapperTest(unittest.TestCase):
    def test_source_module_selects_its_importers(self) -> None:
        selection = mapper.select(["src/wazzup/scoring.py"])
        self.assertIn("tests/test_scoring.py", selection)
        self.assertIn("tests/test_pipeline.py", selection)  # imports scoring through pipeline
        self.assertNotIn("tests/test_stale_alarm.py", selection)

    def test_source_named_by_a_test_selects_it(self) -> None:
        self.assertIn("tests/test_pwa_assets.py", mapper.select(["src/wazzup/publisher.py"]))
        self.assertEqual(["tests/test_performance.py", "tests/test_pwa_assets.py"], mapper.select(["public/app.js"]))

    def test_path_under_a_directory_a_test_builds_paths_from_selects_it(self) -> None:
        # test_workflows reads f".github/agents/{name}.agent.md".
        selection = mapper.select([".github/agents/wazzup-writer.agent.md"])
        self.assertIn("tests/test_workflows.py", selection)
        self.assertIn("tests/test_ai.py", selection)

    def test_test_file_selects_itself(self) -> None:
        self.assertEqual(["tests/test_feeds.py"], mapper.select(["tests/test_feeds.py"]))

    def test_shared_and_unknown_paths_select_the_full_suite(self) -> None:
        for path in [
            "src/wazzup/models.py",
            "src/wazzup/__init__.py",
            "requirements.txt",
            "pyproject.toml",
            ".python-version",
            ".mise.toml",
            "Taskfile.yml",
            ".lefthook.toml",
            "config/sources.yml",
            "tests/fixtures/feed.xml",
            "tests/helpers.py",
            "some/unknown/path.txt",
        ]:
            with self.subTest(path=path):
                self.assertEqual(FULL, mapper.select([path]))
        self.assertEqual(FULL, mapper.select([]))

    def test_one_shared_path_in_a_mixed_commit_selects_the_full_suite(self) -> None:
        self.assertEqual(FULL, mapper.select(["src/wazzup/scoring.py", "requirements.txt"]))

    def test_javascript_and_checked_scripts_select_no_python_tests(self) -> None:
        self.assertEqual([], mapper.select(["worker/src/index.js", "tests/js/freshness.test.mjs", "scripts/lint.py"]))

    def test_print_mode(self) -> None:
        result = subprocess.run(
            [sys.executable, str(MAPPER), "--print", "src/wazzup/stale_alarm.py"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual("tests/test_stale_alarm.py", result.stdout.strip())

    def test_every_source_module_selects_tests(self) -> None:
        for path in sorted((ROOT / "src" / "wazzup").glob("*.py")):
            if path.stem in mapper.SHARED_MODULES:
                continue
            with self.subTest(module=path.name):
                selection = mapper.select([f"src/wazzup/{path.name}"])
                self.assertNotEqual(FULL, selection)
                self.assertTrue(selection, "no test imports or names this module; add one or list it as shared")

    def test_every_test_is_reachable_from_a_source_or_named_path(self) -> None:
        files = tracked_files()
        for test, (deps, names) in mapper._test_index().items():
            with self.subTest(test=test):
                if test == mapper.SELF_TEST:
                    for path in mapper.SELF_INPUTS:
                        self.assertIn(test, mapper.select([path]))
                    continue
                names_a_file = any(path in names for path in files if path != test)
                self.assertTrue(deps or names_a_file, "the mapper can only reach this test through the full suite")

    def test_hook_glob_covers_every_input(self) -> None:
        globs = hook_globs("python-tests")
        # Every file a test reads, including files under a directory it builds paths from.
        index = mapper._test_index()
        named = {
            path
            for path in tracked_files()
            if not path.startswith("src/")
            and any(mapper._names(names, path) for _, names in index.values())
        }
        required = (
            named
            | mapper.FULL_SUITE_PATHS
            | mapper.SELF_INPUTS
            | {"src/wazzup/scoring.py", "tests/test_feeds.py", "config/sources.yml", "tests/fixtures/feed.xml"}
        )
        for path in sorted(required):
            if path.startswith(mapper.JS_ONLY_PREFIXES):
                continue
            with self.subTest(path=path):
                self.assertTrue(matches(path, globs), "add this path to the python-tests glob in .lefthook.toml")

    def test_docs_only_changes_skip_the_hook(self) -> None:
        globs = hook_globs("python-tests")
        for path in ["README.md", "docs/architecture.md"]:
            with self.subTest(path=path):
                self.assertFalse(matches(path, globs))


if __name__ == "__main__":
    unittest.main()
