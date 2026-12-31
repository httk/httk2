"""Mocked-command tests for :mod:`tools.release_final`."""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import release_batch, release_final


def _git(repo: Path, *args: str) -> str:
    """Run a checked fixture Git command."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], text=True, capture_output=True, check=True
    ).stdout.strip()


class FinalCheckTests(unittest.TestCase):
    """Exercise the final check with tagged local repositories and mocked commands."""

    def setUp(self) -> None:
        """Create tagged module repositories and stand in for every command."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.modules = self.root / "modules"
        self.metapackage = self.root / "httk2"
        root = patch.object(release_batch, "RELEASE_ROOT", self.root / "release")
        root.start()
        self.addCleanup(root.stop)
        self.calls: list[tuple[list[str], Path, dict[str, str], Path]] = []
        self.freeze = "httk-core==1.0.0\nhttk_store==2.0.0\nhttk2==2.1.0\nnumpy==2.0\n"
        self.imported = "{purelib}/httk/core/__init__.py"
        for module in (release_final, release_batch):
            runner = patch.object(module, "run", side_effect=self.run_command)
            runner.start()
            self.addCleanup(runner.stop)
        self.repo("httk-core", "1.0.0", "ci:\n\t@true\ntest-all:\n\t@true\n")
        self.repo("httk-store", "2.0.0", "ci:\n\t@true\n")

    def repo(self, name: str, version: str, makefile: str) -> None:
        """Create a module repository tagged ``v<version>``."""
        repo = self.modules / name
        package = repo / "src/httk" / name.removeprefix("httk-")
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (repo / "pyproject.toml").write_text(
            f"[project]\nname = '{name}'\nversion = '{version}'\n"
        )
        (repo / "Makefile").write_text(makefile)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.invalid")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "release")
        _git(repo, "tag", f"v{version}")

    def run_command(
        self, command: list[str], cwd: Path, env: dict[str, str], log: Path
    ) -> None:
        """Record a command and write the output the real one would."""
        self.calls.append((command, cwd, env, log))
        log.parent.mkdir(parents=True, exist_ok=True)
        purelib = Path(env["VIRTUAL_ENV"]) / "lib/python3.12/site-packages"
        output = ""
        if command[:2] == ["uv", "venv"]:
            Path(command[-1], "bin").mkdir(parents=True)
        elif command[:3] == ["uv", "pip", "freeze"]:
            output = self.freeze
        elif "sysconfig" in command[-1]:
            output = f"{release_batch._PROBE}{purelib}\n"
        elif command[-1].startswith("import "):
            output = release_batch._PROBE + self.imported.format(purelib=purelib) + "\n"
        log.write_text(output)

    def check(self, names: list[str] | None = None) -> str:
        """Run the final check and return what it printed."""
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            release_final.final_check(self.metapackage, self.modules, names)
        return printed.getvalue()

    def test_installs_from_pypi_then_runs_test_all_from_release_tags(self) -> None:
        """The metapackage, then the extras, then each module's tagged test-all."""
        printed = self.check()
        work = self.root / "release/final-check"
        python = str(work / "venv/bin/python")
        commands = [command for command, *_ in self.calls]
        self.assertEqual(
            commands[:4],
            [
                ["uv", "venv", "--seed", "--python", "3.12", str(work / "venv")],
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    python,
                    f"{self.metapackage}[codes]",
                ],
                ["uv", "pip", "freeze", "--python", python],
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    python,
                    "httk-core[dev,ci]==1.0.0",
                    "httk-store[dev,ci]==2.0.0",
                ],
            ],
        )
        self.assertIn(
            "import httk.core; print('HTTK-PROBE-PATH:' + httk.core.__file__)",
            commands[5],
        )
        self.assertEqual(
            commands[6], ["make", "test-all", "TEST_PYTHONPATH=", f"PYTHON={python}"]
        )
        self.assertEqual(len(commands), 7)
        source = work / "sources/httk-core"
        self.assertEqual(self.calls[6][1], source)
        self.assertEqual(self.calls[6][3], work / "logs/httk-core-test-all.log")
        self.assertTrue((source / "Makefile").is_file())
        self.assertIn("httk-store v2.0.0: no test-all target; skipped", printed)
        self.assertIn("passed for 1 module(s): httk-core", printed)
        self.assertIn("Installed: httk-core==1.0.0, httk-store==2.0.0\n", printed)
        self.assertNotIn(
            "--find-links", [item for command in commands for item in command]
        )

    def test_npm_ci_runs_before_test_all_where_a_lockfile_is_tagged(self) -> None:
        """A module with JavaScript tests gets npm ci in its snapshot first."""
        repo = self.modules / "httk-core"
        (repo / "package-lock.json").write_text("{}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "javascript")
        _git(repo, "tag", "-f", "v1.0.0")
        self.check()
        work = self.root / "release/final-check"
        steps = [(command[:2], cwd, log.name) for command, cwd, _env, log in self.calls]
        source = work / "sources/httk-core"
        self.assertEqual(
            steps[-3:],
            [
                (["npm", "ci"], source, "httk-core-npm.log"),
                (steps[-2][0], source, "httk-core-import.log"),
                (["make", "test-all"], source, "httk-core-test-all.log"),
            ],
        )
        self.assertEqual(sum(step[0] == ["npm", "ci"] for step in steps), 1)

    def test_names_filter_and_unknown_names(self) -> None:
        """Named modules narrow the tests run, not the extras installed; a name the metapackage lacks is refused."""
        self.check(["httk_store"])
        self.assertIn("httk-store[dev,ci]==2.0.0", self.calls[3][0])
        self.assertIn("httk-core[dev,ci]==1.0.0", self.calls[3][0])
        self.assertFalse(any(command[0] == "make" for command, *_ in self.calls))
        with self.assertRaisesRegex(ValueError, "not installed by .*: httk-absent$"):
            self.check(["httk-core", "httk-absent"])

    def test_local_file_httk_distribution_is_rejected(self) -> None:
        """Every httk distribution must come from PyPI."""
        self.freeze = (
            "httk-core @ file:///tmp/wheels/httk_core-1.0.0-py3-none-any.whl\n"
        )
        with self.assertRaisesRegex(
            ValueError,
            "^httk-core: installed from file:///tmp/wheels/.*, not from PyPI$",
        ):
            self.check()

    def test_missing_tag_is_actionable(self) -> None:
        """An installed version without its local tag names the fix."""
        self.freeze = "httk-core==1.0.1\n"
        with self.assertRaisesRegex(
            ValueError,
            r"^httk-core: tag v1\.0\.1 is not in .*/modules/httk-core; fetch tags "
            r"\(make fetch\) or clone it$",
        ):
            self.check()

    def test_import_from_the_snapshot_fails(self) -> None:
        """Tests must exercise the installed package, not the tagged source."""
        self.imported = str(
            self.root
            / "release/final-check/sources/httk-core/src/httk/core/__init__.py"
        )
        with self.assertRaisesRegex(
            ValueError, "^httk-core: httk.core imports from .*/sources/"
        ):
            self.check()
        self.assertFalse(any(command[0] == "make" for command, *_ in self.calls))

    def test_test_all_passes_ci_and_httk_test_variables_through(self) -> None:
        """GitHub's CI flag and opt-in HTTK_TEST_* paths reach make test-all."""
        variables = {
            "CI": "true",
            "HTTK_TEST_COD_PATH": "/data/cod",
            "HTTK_OTHER": "x",
            "TEST_TIMEOUT_SECONDS": "900",
        }
        with patch.dict(os.environ, variables):
            self.check()
        env = self.calls[6][2]
        self.assertEqual((env["CI"], env["HTTK_TEST_COD_PATH"]), ("true", "/data/cod"))
        self.assertEqual(env["TEST_TIMEOUT_SECONDS"], "900")
        self.assertNotIn("HTTK_OTHER", env)
        self.assertEqual(
            env["VIRTUAL_ENV"], str(self.root / "release/final-check/venv")
        )


if __name__ == "__main__":
    unittest.main()
