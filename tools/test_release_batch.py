"""Focused Git-fixture tests for :mod:`tools.release_batch`."""

import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

_SPEC = importlib.util.spec_from_file_location(
    "release_batch", Path(__file__).with_name("release_batch.py")
)
release_batch = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(release_batch)


def _git(repo: Path, *args: str) -> str:
    """Run a checked fixture Git command."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], text=True, capture_output=True, check=True
    ).stdout.strip()


class ReleaseBatchTests(unittest.TestCase):
    """Exercise selection and evidence using disposable local repositories."""

    def setUp(self) -> None:
        """Create an isolated fixtures directory."""
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.modules = self.root / "modules"
        self.modules.mkdir()
        # Never the real fixed directory, which a release check may be using.
        self.release = self.root / "release"
        patcher = patch.object(release_batch, "RELEASE_ROOT", self.release)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Commands get CI=true only from the tool (as GitHub's runner sets it itself).
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CI", None)

    def tearDown(self) -> None:
        """Remove fixture repositories."""
        self.temporary.cleanup()

    def repo(self, name: str = "mod", version: str = "1.0.0") -> Path:
        """Create a module repository with an initial main commit."""
        repo = self.modules / name
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.invalid")
        _git(repo, "config", "user.name", "Test")
        self.write_project(repo, name, version)
        (repo / "src" / "httk" / name.replace("-", "_")).mkdir(parents=True)
        (repo / "src" / "httk" / name.replace("-", "_") / "__init__.py").write_text("")
        (repo / "Makefile").write_text("ci:\n\t@true\nci-all: ci\ntest-all:\n\t@true\n")
        (repo / "tools").mkdir()
        (repo / "tools/check_test_layout.py").write_bytes(
            release_batch._CHECKER.read_bytes()
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial")
        return repo

    def write_project(self, repo: Path, name: str, version: str) -> None:
        """Write minimal package metadata, including the requested extras."""
        (repo / "pyproject.toml").write_text(
            "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
            f"[project]\nname = '{name}'\nversion = '{version}'\n"
            "[project.optional-dependencies]\ndev = []\ndefault = []\n"
        )

    def commit(self, repo: Path, message: str = "change") -> str:
        """Commit all fixture changes and return the commit ID."""
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", message)
        return _git(repo, "rev-parse", "HEAD")

    def test_selects_clean_rc0_at_develop(self) -> None:
        """A single matching rc0 on clean develop wins over stable fallback."""
        repo = self.repo(version="1.0.0")
        _git(repo, "tag", "v1.0.0")
        _git(repo, "switch", "-c", "develop")
        self.write_project(repo, "mod", "1.1.0")
        commit = self.commit(repo, "candidate")
        _git(repo, "tag", "v1.1.0-rc0")

        selection = release_batch.select_modules(self.modules, ["mod"])[0]

        self.assertEqual(selection.commit, commit)
        self.assertTrue(selection.candidate)
        self.assertEqual(selection.tag, "v1.1.0-rc0")

    def test_selects_clean_rc0_at_main_only_head(self) -> None:
        """Without a develop branch, an rc0 at clean main HEAD is the candidate."""
        repo = self.repo(version="1.0.0")
        commit = _git(repo, "rev-parse", "HEAD")
        _git(repo, "tag", "v1.0.0-rc0")

        selection = release_batch.select_modules(self.modules, ["mod"])[0]

        self.assertEqual(release_batch.development_branch(repo), "main")
        self.assertEqual(selection.commit, commit)
        self.assertTrue(selection.candidate)
        self.assertEqual(selection.tag, "v1.0.0-rc0")
        (repo / "untracked.py").write_text("x = 1\n")
        with self.assertRaisesRegex(ValueError, "clean checkout"):
            release_batch.select_modules(self.modules, ["mod"])

    def test_main_only_without_rc0_or_stable_release_is_actionable(self) -> None:
        """Every never-released repository is listed with how to select or exclude it."""
        self.repo("one")
        self.repo("two")
        with self.assertRaises(ValueError) as raised:
            release_batch.select_modules(self.modules, ["one", "two", "absent"])
        lines = str(raised.exception).splitlines()
        self.assertEqual(3, len(lines))
        for line, name in zip(lines, ("one", "two")):
            self.assertRegex(
                line,
                rf"^{name}: no stable release .*; to release it tag "
                r"vX\.Y\.Z-rc0 at main HEAD, or exclude it with HTTK_MODULES",
            )
        self.assertRegex(lines[2], "^absent: repository is missing")

    def test_stale_local_develop_cannot_hide_rc0_at_checked_out_head(self) -> None:
        """An rc0 off the development branch is an error, not a stable fallback."""
        repo = self.repo(version="1.0.0")
        _git(repo, "tag", "v1.0.0")
        _git(repo, "branch", "develop")
        self.write_project(repo, "mod", "1.1.0")
        self.commit(repo, "candidate")
        _git(repo, "tag", "v1.1.0-rc0")
        with self.assertRaisesRegex(
            ValueError,
            "mod: v1.1.0-rc0 is at the checked-out HEAD but the development "
            "branch is develop",
        ):
            release_batch.select_modules(self.modules, ["mod"])
        _git(repo, "tag", "v1.1.0")  # A finalised rc0 at HEAD is history.
        self.assertIsNone(release_batch._candidate("mod", repo))

    def test_remote_develop_keeps_develop_workflow(self) -> None:
        """origin/develop without a local branch is not reclassified as main-only."""
        repo = self.repo()
        _git(repo, "tag", "v1.0.0")
        _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
        self.assertEqual("develop", release_batch.development_branch(repo))
        self.assertIsNone(release_batch._candidate("mod", repo))
        self.assertEqual("v1.0.0", release_batch._stable("mod", repo).tag)

    def test_verify_main_only_candidate_requires_main_descent(self) -> None:
        """Main-only evidence holds while main descends from the rc0 commit."""
        repo = self.repo()
        candidate = _git(repo, "rev-parse", "HEAD")
        _git(repo, "tag", "v1.0.0-rc0")
        selection = release_batch.Selection(
            "mod", repo, candidate, "1.0.0", True, "v1.0.0-rc0"
        )
        source = self.root / "source"
        release_batch.snapshot(selection, source)
        state = {
            "schema": 1,
            "status": "code-passed",
            "rehearsal": "passed",
            "work": str(self.root),
            "selections": [
                {
                    "name": "mod",
                    "repo": str(repo),
                    "commit": candidate,
                    "version": "1.0.0",
                    "candidate": True,
                    "tag": "v1.0.0-rc0",
                    "code_fingerprint": release_batch.fingerprint(
                        source, code_only=True
                    ),
                }
            ],
        }
        (repo / "docs").mkdir()
        (repo / "docs" / "note.rst").write_text("note\n")
        self.commit(repo, "docs only")
        self.assertEqual(release_batch.verify_code(state)[0].commit, candidate)
        _git(repo, "switch", "--orphan", "rewritten")
        (repo / "other.py").write_text("other = True\n")
        self.commit(repo, "unrelated history")
        _git(repo, "branch", "-f", "main", "rewritten")
        with self.assertRaisesRegex(ValueError, "main no longer descends from"):
            release_batch.verify_code(state)

    def test_falls_back_to_newest_first_parent_origin_main(self) -> None:
        """Stable fallback prefers origin/main and ignores a later local main tag."""
        repo = self.repo(version="1.0.0")
        first = _git(repo, "rev-parse", "HEAD")
        _git(repo, "tag", "v1.0.0")
        _git(repo, "update-ref", "refs/remotes/origin/main", first)
        self.write_project(repo, "mod", "2.0.0")
        second = self.commit(repo, "local main")
        _git(repo, "tag", "v2.0.0")

        selection = release_batch._stable("mod", repo)

        self.assertEqual(selection.commit, first)
        self.assertEqual(selection.tag, "v1.0.0")
        self.assertFalse(selection.candidate)
        self.assertNotEqual(selection.commit, second)

    def test_rejects_empty_or_all_stable_batches(self) -> None:
        """A release batch needs at least one active rc0 candidate."""
        repo = self.repo()
        _git(repo, "tag", "v1.0.0")
        with self.assertRaisesRegex(ValueError, "no release modules"):
            release_batch.select_modules(self.modules, [])
        with self.assertRaisesRegex(ValueError, "no active rc0"):
            release_batch.select_modules(self.modules, ["mod"])

    def test_rejects_dirty_or_version_mismatched_candidate(self) -> None:
        """Candidate branch cleanliness and tag/metadata agreement are mandatory."""
        repo = self.repo()
        _git(repo, "switch", "-c", "develop")
        _git(repo, "tag", "v1.0.0-rc0")
        (repo / "untracked.py").write_text("x = 1\n")
        with self.assertRaisesRegex(ValueError, "clean checkout"):
            release_batch.select_modules(self.modules, ["mod"])
        (repo / "untracked.py").unlink()
        _git(repo, "tag", "-d", "v1.0.0-rc0")
        _git(repo, "tag", "v9.9.9-rc0")
        with self.assertRaisesRegex(ValueError, "does not match"):
            release_batch.select_modules(self.modules, ["mod"])

    def test_rc0_behind_development_head_by_documentation_stays_the_candidate(
        self,
    ) -> None:
        """Documentation commits after rc0 keep it; a code change is an error, not a fallback."""
        repo = self.repo(version="1.0.0")
        _git(repo, "tag", "v1.0.0")
        _git(repo, "switch", "-c", "develop")
        self.write_project(repo, "mod", "1.1.0")
        candidate = self.commit(repo, "candidate")
        _git(repo, "tag", "v1.1.0-rc0")
        (repo / "docs").mkdir()
        (repo / "docs" / "requirements.lock").write_text("updated\n")
        (repo / "README.md").write_text("updated\n")
        self.commit(repo, "Docs update for release")
        (selection,) = release_batch.select_modules(self.modules, ["mod"])
        # Checked at the rc0 commit, whose code the branch HEAD keeps.
        self.assertEqual(
            (selection.commit, selection.version, selection.candidate, selection.tag),
            (candidate, "1.1.0", True, "v1.1.0-rc0"),
        )
        (repo / "src" / "code.py").write_text("changed = True\n")
        head = self.commit(repo, "Late fix")
        with self.assertRaisesRegex(
            ValueError,
            rf"mod: v1\.1\.0-rc0 is at {candidate[:12]}, but develop HEAD "
            rf"{head[:12]} changes code since then \(src/code\.py\); move it "
            r"there \(git tag -f v1\.1\.0-rc0 develop\)",
        ):
            release_batch.select_modules(self.modules, ["mod"])
        # An rc0 off the branch's history is never a candidate.
        _git(repo, "switch", "-c", "side", "v1.0.0")
        (repo / "side.txt").write_text("side\n")
        self.commit(repo, "side")
        _git(repo, "tag", "-f", "v1.1.0-rc0")
        _git(repo, "switch", "develop")
        with self.assertRaisesRegex(ValueError, r"\(\(not a descendant\)\)"):
            release_batch.select_modules(self.modules, ["mod"])
        # An rc0 for another version stays an old marker, as documented.
        _git(repo, "tag", "-d", "v1.1.0-rc0")
        _git(repo, "tag", "v1.0.1-rc0", "v1.0.0")
        self.assertIsNone(release_batch._candidate("mod", repo))
        # Once finalised, the version's rc0 is history wherever it is.
        _git(repo, "tag", "v1.1.0-rc0", "HEAD~1")
        _git(repo, "tag", "v1.1.0", "HEAD~1")
        self.assertIsNone(release_batch._candidate("mod", repo))

    def test_finalised_rc0_is_not_an_active_candidate(self) -> None:
        """A matching final tag makes the rc0 historical rather than selectable."""
        repo = self.repo()
        _git(repo, "tag", "v1.0.0")
        _git(repo, "switch", "-c", "develop")
        _git(repo, "tag", "v1.0.0-rc0")

        self.assertIsNone(release_batch._candidate("mod", repo))
        with self.assertRaisesRegex(ValueError, "no active rc0"):
            release_batch.select_modules(self.modules, ["mod"])

    def test_fingerprint_excludes_only_documentation_scope_and_records_gitlinks(
        self,
    ) -> None:
        """Docs prose is reusable; source/nested prose and gitlink heads are not."""
        repo = self.repo()
        (repo / "README.md").write_text("one\n")
        (repo / "docs").mkdir()
        (repo / "docs" / "guide.py").write_text("one\n")
        (repo / "nested").mkdir()
        (repo / "nested" / "README.md").write_text("one\n")
        self.commit(repo, "docs")
        original = release_batch.fingerprint(repo, code_only=True)
        (repo / "README.md").write_text("two\n")
        (repo / "docs" / "guide.py").write_text("two\n")
        self.assertEqual(original, release_batch.fingerprint(repo, code_only=True))
        (repo / "nested" / "README.md").write_text("two\n")
        self.assertNotEqual(original, release_batch.fingerprint(repo, code_only=True))

        child = repo / "child"
        child.mkdir()
        _git(child, "init")
        _git(child, "config", "user.email", "test@example.invalid")
        _git(child, "config", "user.name", "Test")
        (child / "entry").write_text("one\n")
        _git(child, "add", ".")
        _git(child, "commit", "-m", "one")
        _git(
            repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{_git(child, 'rev-parse', 'HEAD')},child",
        )
        _git(repo, "commit", "-m", "gitlink")
        linked = release_batch.fingerprint(repo)
        (child / "entry").write_text("two\n")
        _git(child, "add", ".")
        _git(child, "commit", "-m", "two")
        self.assertNotEqual(linked, release_batch.fingerprint(repo))

    def test_verify_rejects_moved_tag_but_allows_documentation_commit(self) -> None:
        """Candidate evidence permits docs-only develop descendants, never moved tags."""
        repo = self.repo()
        _git(repo, "switch", "-c", "develop")
        candidate = _git(repo, "rev-parse", "HEAD")
        _git(repo, "tag", "v1.0.0-rc0")
        source = self.root / "source"
        release_batch.snapshot(
            release_batch.Selection(
                "mod", repo, candidate, "1.0.0", True, "v1.0.0-rc0"
            ),
            source,
        )
        state = {
            "schema": 1,
            "status": "code-passed",
            "rehearsal": "passed",
            "work": str(self.root),
            "selections": [
                {
                    "name": "mod",
                    "repo": str(repo),
                    "commit": candidate,
                    "version": "1.0.0",
                    "candidate": True,
                    "tag": "v1.0.0-rc0",
                    "code_fingerprint": release_batch.fingerprint(
                        source, code_only=True
                    ),
                }
            ],
        }
        (repo / "docs").mkdir()
        (repo / "docs" / "note.rst").write_text("note\n")
        self.commit(repo, "docs only")
        self.assertEqual(release_batch.verify_code(state)[0].commit, candidate)
        with self.assertRaisesRegex(ValueError, "no passed rehearsal"):
            release_batch.verify_code({**state, "rehearsal": None})
        _git(repo, "tag", "-f", "v1.0.0-rc0")
        with self.assertRaisesRegex(ValueError, "moved"):
            release_batch.verify_code(state)

    def test_snapshot_gate_mutation_rejects_unignored_additions(self) -> None:
        """Snapshot gates may add ignored cache files, never source inputs."""
        repo = self.repo()
        source = self.root / "source"
        selection = release_batch.Selection(
            "mod", repo, _git(repo, "rev-parse", "HEAD"), "1.0.0", False, "v1.0.0"
        )
        release_batch.snapshot(selection, source)
        original = release_batch._manifest(source, release_batch._source_paths(source))
        (repo / ".gitignore").write_text("generated/\n")
        self.commit(repo, "ignore generated")
        (source / "generated").mkdir()
        (source / "generated" / "cache").write_text("cache\n")
        release_batch._assert_source_unchanged(repo, source, original)
        (source / "new.py").write_text("new\n")
        with self.assertRaisesRegex(ValueError, "added source files"):
            release_batch._assert_source_unchanged(repo, source, original)

    def test_archive_attributes_cannot_silently_change_checked_source(self) -> None:
        """Both archive omissions and content substitution reject the snapshot."""
        repo = self.repo()
        (repo / "runtime.py").write_text('VERSION = "$Format:%H$"\n')
        for attribute, message in (
            ("export-ignore", "omitted"),
            ("export-subst", "changed"),
        ):
            with self.subTest(attribute=attribute):
                (repo / ".gitattributes").write_text(f"runtime.py {attribute}\n")
                commit = self.commit(repo, attribute)
                selected = release_batch.Selection(
                    "mod", repo, commit, "1.0.0", False, "v1.0.0"
                )
                with self.assertRaisesRegex(
                    ValueError, f"archive {message} tracked file runtime.py"
                ):
                    release_batch.snapshot(selected, self.root / attribute)

    def test_failed_run_replaces_prior_success_and_gates_never_request_docs(
        self,
    ) -> None:
        """A new attempt invalidates success; the code command plan contains no docs target."""
        repo = self.repo()
        commit = _git(repo, "rev-parse", "HEAD")
        selection = release_batch.Selection(
            "mod", repo, commit, "1.0.0", False, "v1.0.0"
        )
        state_path = self.root / "state.json"
        release_batch.save_state(
            state_path,
            {"schema": 1, "status": "code-passed", "work": "old", "selections": []},
        )
        with (
            self.assertRaises(subprocess.CalledProcessError),
            patch.object(
                release_batch,
                "snapshot",
                side_effect=subprocess.CalledProcessError(1, ["git"]),
            ),
        ):
            release_batch.check_batch([selection], state_path)
        self.assertEqual(release_batch.load_state(state_path)["status"], "failed")

        commands: list[list[str]] = []
        work = self.release / "check"

        with (
            patch.object(release_batch, "run", side_effect=self.capture(commands)),
            patch.object(release_batch, "_wheel_gate", return_value=work / "wheels"),
            patch.object(release_batch, "_rehearse_ci") as rehearse_ci,
            patch.object(release_batch, "_rehearse_final") as rehearse_final,
        ):
            release_batch.check_batch([selection], state_path)
        rendered = [" ".join(command) for command in commands]
        self.assertTrue(
            any(command.startswith("make test-all PYTHON=") for command in rendered)
        )
        self.assertTrue(
            any("uv pip install" in command and "-e" in command for command in rendered)
        )
        self.assertFalse(any("docs" in command for command in rendered))
        self.assertEqual(release_batch.load_state(state_path)["status"], "code-passed")
        self.assertEqual(release_batch.load_state(state_path)["rehearsal"], "passed")
        for rehearsal in (rehearse_ci, rehearse_final):
            rehearsal.assert_called_once()
            self.assertEqual(rehearsal.call_args.args[-1], work / "wheels")

    @staticmethod
    def capture(
        commands: list[list[str]],
    ) -> Callable[[list[str], Path, dict[str, str], Path], None]:
        """Return a ``run`` stand-in that records commands and makes the venvs they name."""

        def run(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> None:
            commands.append(command)
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("logged\n")
            if command[:2] == ["uv", "venv"]:
                Path(command[-1], "bin").mkdir(parents=True)

        return run

    def test_a_check_replaces_the_fixed_directory_and_keeps_only_logs_and_wheels(
        self,
    ) -> None:
        """The previous run's directory goes; passed lanes leave only their logs."""
        repo = self.repo()
        selection = release_batch.Selection(
            "mod", repo, _git(repo, "rev-parse", "HEAD"), "1.0.0", True, "v1.0.0-rc0"
        )
        (self.release / "check/venvs/3.13").mkdir(parents=True)
        (self.release / "docs-old").mkdir()
        (self.release / "tmp/pytest-of-someone").mkdir(parents=True)
        commands: list[list[str]] = []
        work = self.release / "check"
        with (
            patch.object(release_batch, "run", side_effect=self.capture(commands)),
            patch.object(release_batch, "_wheel_gate", return_value=work / "wheels"),
            patch.object(release_batch, "_rehearse_ci"),
            patch.object(release_batch, "_rehearse_final"),
        ):
            release_batch.check_batch([selection], self.root / "state.json", ["3.12"])
        self.assertEqual(
            sorted(p.name for p in self.release.iterdir()), ["check", "tmp"]
        )
        self.assertEqual(list((self.release / "tmp").iterdir()), [])
        self.assertEqual(
            sorted(p.name for p in work.iterdir()),
            ["constraints.txt", "logs", "sources"],
        )
        self.assertTrue((work / "logs/3.12-mod-ci.log").is_file())
        self.assertEqual(os.stat(self.release).st_mode & 0o777, 0o700)

    def test_the_fixed_directory_is_removed_only_when_it_is_this_users_directory(
        self,
    ) -> None:
        """A symlink or a file there is refused and left alone; without fresh nothing goes."""
        kept = self.root / "kept"
        kept.mkdir()
        (kept / "precious").write_text("keep")
        self.release.symlink_to(kept)
        with self.assertRaisesRegex(ValueError, "not a directory owned by this user"):
            release_batch.release_root(fresh=True)
        self.assertEqual((kept / "precious").read_text(), "keep")
        self.release.unlink()
        self.release.write_text("a file")
        with self.assertRaisesRegex(ValueError, "not a directory owned by this user"):
            release_batch.release_root(fresh=True)
        self.assertEqual(self.release.read_text(), "a file")
        self.release.unlink()
        self.assertEqual(release_batch.release_root(), self.release)
        (self.release / "docs-1").mkdir()
        release_batch.release_root()
        self.assertTrue((self.release / "docs-1").is_dir())
        release_batch.release_root(fresh=True)
        self.assertEqual([p.name for p in self.release.iterdir()], ["tmp"])
        env = release_batch.environment(self.root / "venv")
        self.assertEqual(env["TMPDIR"], str(self.release / "tmp"))

    def test_python_lanes_are_a_nonempty_subset_in_matrix_order(self) -> None:
        """A narrowed matrix is a non-empty subset of the full one, in its order."""
        self.assertEqual(release_batch.python_lanes(), release_batch.PYTHONS)
        self.assertEqual(
            release_batch.python_lanes(["3.15", "3.12", "3.15"]), ("3.12", "3.15")
        )
        with self.assertRaisesRegex(ValueError, "3.11 is not in the code matrix"):
            release_batch.python_lanes(["3.12", "3.11"])
        self.assertEqual(release_batch.python_lanes(["3.15"]), ("3.15",))
        with self.assertRaisesRegex(ValueError, "at least one"):
            release_batch.python_lanes([])

    def test_a_narrowed_check_runs_and_records_only_the_named_pythons(self) -> None:
        """Only the named versions get environments, and the state records them."""
        repo = self.repo()
        selection = release_batch.Selection(
            "mod", repo, _git(repo, "rev-parse", "HEAD"), "1.0.0", True, "v1.0.0-rc0"
        )
        state_path = self.root / "state.json"
        work = self.release / "check"
        commands: list[list[str]] = []

        with (
            patch.object(release_batch, "run", side_effect=self.capture(commands)),
            patch.object(release_batch, "_wheel_gate", return_value=work / "wheels"),
            patch.object(release_batch, "_rehearse_ci"),
            patch.object(release_batch, "_rehearse_final"),
        ):
            state = release_batch.check_batch([selection], state_path, ["3.15"])
        venvs = [command[4] for command in commands if command[:2] == ["uv", "venv"]]
        self.assertEqual(venvs, ["3.15"])
        self.assertEqual(state["pythons"], ["3.15"])
        self.assertEqual(release_batch.load_state(state_path)["pythons"], ["3.15"])
        self.assertEqual(state["status"], "code-passed")

    def test_code_gate_installs_declared_dev_ci_and_default_extras(self) -> None:
        """The code gate requests dev, ci and default where declared, never docs or release."""
        repo = self.repo()
        (repo / "pyproject.toml").write_text(
            "[project]\nname = 'mod'\nversion = '1.0.0'\n"
            "[project.optional-dependencies]\n"
            "default = []\ndev = []\nci = []\ndocs = []\nrelease = []\n"
        )
        self.assertEqual(release_batch._extras(repo), "dev,ci,default")
        (repo / "pyproject.toml").write_text(
            "[project]\nname = 'mod'\nversion = '1.0.0'\n"
            "[project.optional-dependencies]\ndev = []\n"
        )
        self.assertEqual(release_batch._extras(repo), "dev")

    def test_gate_failure_stops_before_later_commands(self) -> None:
        """The first failed isolated command is fail-fast evidence."""
        repo = self.repo()
        selection = release_batch.Selection(
            "mod", repo, _git(repo, "rev-parse", "HEAD"), "1.0.0", True, "v1.0.0-rc0"
        )
        state = self.root / "state.json"
        calls = []

        def fail(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> None:
            calls.append(command)
            raise subprocess.CalledProcessError(1, command)

        with (
            patch.object(release_batch, "run", side_effect=fail),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            release_batch.check_batch([selection], state)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["uv", "venv", "--seed"])

    def test_wheel_smoke_uses_built_wheel_paths_and_documented_roots(self) -> None:
        """Smoke installation names local wheels directly and imports docs roots."""
        source = self.root / "source"
        source.mkdir()
        self.write_project(source, "mod", "1.0.0")
        (source / "docs").mkdir()
        (source / "docs" / "versioning.toml").write_text(
            '[site]\nimport-roots = ["httk/serve"]\n'
        )
        work = self.root / "work"
        work.mkdir()
        constraints = work / "constraints.txt"
        constraints.write_text("mod==1.0.0\n")
        selection = release_batch.Selection(
            "mod", source, "unused", "1.0.0", True, "v1.0.0-rc0"
        )
        commands = []

        def capture(
            command: list[str], cwd: Path, env: dict[str, str], log: Path
        ) -> None:
            commands.append(command)
            if command[1:4] == ["-m", "build", "--outdir"]:
                wheels = Path(command[4])
                wheels.mkdir(exist_ok=True)
                (wheels / "mod-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
                (wheels / "mod-1.0.0.tar.gz").write_bytes(b"sdist")

        with patch.object(release_batch, "run", side_effect=capture):
            release_batch._wheel_gate([selection], work, {"mod": source}, constraints)
        # Each lane's environment is gone once it passed: the gate makes its own first.
        self.assertEqual(
            commands[0],
            ["uv", "venv", "--seed", "--python", "3.12", str(work / "venvs/3.12")],
        )
        install = next(
            command
            for command in commands
            if command[:3] == ["uv", "pip", "install"]
            and any(str(item).endswith(".whl") for item in command)
        )
        self.assertNotIn("--find-links", install)
        self.assertEqual(install[install.index("--refresh-package") + 1], "mod")
        self.assertTrue(any(str(item).endswith(".whl") for item in install))
        imports = next(
            command
            for command in commands
            if command[1:3] == ["-c", "import httk.serve"]
        )
        self.assertEqual(imports[-1], "import httk.serve")

    def workflow(self, source: Path, name: str, text: str) -> None:
        """Write a GitHub workflow file into a source tree."""
        (source / ".github/workflows").mkdir(parents=True, exist_ok=True)
        (source / ".github/workflows" / name).write_text(text)

    def test_ci_legs_read_the_real_install_line_shapes(self) -> None:
        """Matrix, repeated, constrained, extended and release-only installs all parse."""
        shapes = {
            "httk-analyse": (
                "ci.yaml",
                (
                    "    strategy:\n      matrix:\n"
                    "        extras: [dev, 'dev,ci,default', 'dev,crysviz']\n"
                    "      - run: |\n          python -m pip install --upgrade pip\n"
                    "          pip install -e '.[${{ matrix.extras }}]'\n"
                ),
                ["dev", "dev,ci,default", "dev,crysviz"],
            ),
            "httk-store": (
                "ci.yaml",
                (
                    "          pip install -e .[dev,ci]\n"
                    '        run: pip install -e ".[dev,ci]"\n'
                    '        run: pip install -c constraints/clickhouse-p5.txt -e ".[dev,ci]"\n'
                    '        run: pip install -e ".[ci, dev]"\n'
                ),
                ["dev,ci"],
            ),
            "httk-serve": (
                "ci.yml",
                (
                    "      - run: pip install -e .[dev,ci]\n"
                    '        run: pip install -e ".[dev,ci]" "httk-store[postgresql]"\n'
                ),
                ["dev,ci"],
            ),
            "httk-workflow-vasp": (
                "release.yml",
                (
                    '        run: python -m pip install -e ".[dev,ci,docs,release]"\n'
                    "          /tmp/wheel-test/bin/python -m pip install dist/*.whl\n"
                ),
                ["dev,ci,docs,release"],
            ),
        }
        for name, (filename, text, legs) in shapes.items():
            with self.subTest(name=name):
                source = self.root / name
                self.workflow(source, filename, text)
                self.assertEqual(release_batch.ci_legs(source), legs)
        source = self.root / "httk-serve"
        self.workflow(source, "ci.yaml", "      - run: pip install -e .\n")
        with self.assertRaisesRegex(
            ValueError, "httk-serve: no CI install line found in .*ci.yaml"
        ):
            release_batch.ci_legs(source)
        with self.assertRaisesRegex(ValueError, "no CI install line found in"):
            release_batch.ci_legs(self.root / "nothing")

    def test_code_matrix_runs_ci_all_for_candidates_and_only_tests_for_stables(
        self,
    ) -> None:
        """Candidates run ci-all; stable tags run test-all, or test where they lack it."""
        candidate = self.repo()
        stable = self.repo("old")
        split = self.repo("split")
        (stable / "Makefile").write_text("test:\n\t@true\ntest-all := ignored\n")
        self.assertFalse(release_batch._has_target(stable, "test-all"))
        (stable / "Makefile").write_text("test:\n\t@true\ntest-all : test\n")
        self.assertTrue(release_batch._has_target(stable, "test-all"))
        (stable / "Makefile").write_text("ci:\n\t@true\ntest:\n\t@true\n")
        selections = [
            release_batch.Selection(
                "mod",
                candidate,
                _git(candidate, "rev-parse", "HEAD"),
                "1.0.0",
                True,
                "v1.0.0-rc0",
            ),
            release_batch.Selection(
                "old", stable, self.commit(stable, "unsplit"), "1.0.0", False, "v1.0.0"
            ),
            release_batch.Selection(
                "split",
                split,
                _git(split, "rev-parse", "HEAD"),
                "1.0.0",
                False,
                "v1.0.0",
            ),
        ]
        calls: list[tuple[list[str], Path]] = []
        record = self.capture([])

        def run(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> None:
            calls.append((command, cwd))
            record(command, cwd, env, log)

        work = self.release / "check"
        with (
            patch.object(release_batch, "run", side_effect=run),
            patch.object(release_batch, "_wheel_gate", return_value=work / "wheels"),
            patch.object(release_batch, "_rehearse_ci"),
            patch.object(release_batch, "_rehearse_final"),
        ):
            release_batch.check_batch(selections, self.root / "state.json", ["3.12"])
        python = work / "venvs/3.12/bin/python"
        self.assertEqual(
            [(command[1], cwd.name) for command, cwd in calls if command[0] == "make"],
            [("ci-all", "mod"), ("test", "old"), ("test-all", "split")],
        )
        self.assertTrue((work / "logs/3.12-mod-ci.log").is_file())
        self.assertIn(["make", "test", f"PYTHON={python}"], [c for c, _ in calls])

    def test_candidates_without_ci_all_or_test_all_are_refused_first(self) -> None:
        """A candidate lacking a uniform target fails before any gate; stables pass."""
        repo = self.repo()
        (repo / "Makefile").write_text("ci:\n\t@true\nci-all: ci\ntest-all := x\n")
        commit = self.commit(repo, "unsplit")
        commands: list[list[str]] = []
        with (
            patch.object(release_batch, "run", side_effect=self.capture(commands)),
            self.assertRaisesRegex(
                ValueError,
                "^mod: candidate Makefile has no test-all target; split its tests",
            ),
        ):
            release_batch.check_batch(
                [release_batch.Selection("mod", repo, commit, "1.0.0", True, "v1-rc0")],
                self.root / "state.json",
            )
        self.assertEqual(commands, [])
        (repo / "Makefile").write_text("ci:\n\t@true\n")
        sources = {"mod": repo}
        with self.assertRaisesRegex(ValueError, "no ci-all or test-all target"):
            release_batch._check_targets(
                [release_batch.Selection("mod", repo, commit, "1.0.0", True, "t")],
                sources,
            )
        release_batch._check_targets(
            [release_batch.Selection("mod", repo, commit, "1.0.0", False, "t")],
            sources,
        )

    def test_candidates_must_carry_the_identical_checker(self) -> None:
        """Candidates need a byte-identical checker copy; stable selections are exempt."""
        master = release_batch._CHECKER.read_bytes()
        sources = {}
        for name, content in (
            ("same", master),
            ("differs", master + b"\n"),
            ("missing", None),
        ):
            sources[name] = self.root / name
            (sources[name] / "tools").mkdir(parents=True)
            if content is not None:
                (sources[name] / "tools/check_test_layout.py").write_bytes(content)

        def selection(name: str, candidate: bool) -> Any:
            return release_batch.Selection(
                name, self.root, "c", "1.0.0", candidate, "v1.0.0"
            )

        release_batch._check_checker(
            [
                selection("same", True),
                selection("differs", False),
                selection("missing", False),
            ],
            sources,
        )
        for name in ("differs", "missing"):
            with self.assertRaisesRegex(
                ValueError,
                f"^{name}: tools/check_test_layout.py is missing or differs from "
                "httk2's copy; copy httk2/tools/check_test_layout.py",
            ):
                release_batch._check_checker([selection(name, True)], sources)
        repo = self.repo()
        (repo / "tools/check_test_layout.py").write_text("stale\n")
        commit = self.commit(repo, "stale checker")
        commands: list[list[str]] = []
        with (
            patch.object(release_batch, "run", side_effect=self.capture(commands)),
            self.assertRaisesRegex(ValueError, "^mod: tools/check_test_layout.py"),
        ):
            release_batch.check_batch(
                [
                    release_batch.Selection(
                        "mod", repo, commit, "1.0.0", True, "v1.0.0-rc0"
                    )
                ],
                self.root / "state.json",
            )
        self.assertEqual(commands, [])

    def rehearsal_batch(
        self,
    ) -> tuple[Path, Path, Path, dict[str, Path], list[Any]]:
        """Create rehearsal work, wheels and sources: two candidates and a stable."""
        work = self.root / "work"
        wheels = work / "wheels"
        wheels.mkdir(parents=True)
        constraints = work / "constraints.txt"
        constraints.write_text("")
        sources = {}
        for name in ("httk-core", "httk-workflow-vasp", "httk-old"):
            sources[name] = self.root / "sources" / name
            sources[name].mkdir(parents=True)
            (sources[name] / "pyproject.toml").write_text(
                f"[project]\nname = '{name}'\nversion = '1.0.0'\n"
                "[project.optional-dependencies]\ndev = []\nci = []\ndefault = []\n"
            )
            (sources[name] / "Makefile").write_text("ci:\n\t@true\n")
        self.workflow(
            sources["httk-workflow-vasp"],
            "ci.yaml",
            '        extras: [dev, "dev,ci"]\n'
            "          pip install -e '.[${{ matrix.extras }}]'\n",
        )
        for name, roots in (
            ("httk-core", '"httk/core"'),
            ("httk-workflow-vasp", '"httk/codes", "httk/codes/vasp"'),
        ):
            package = sources[name] / "src" / roots.split('"')[-2]
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            (sources[name] / "docs").mkdir()
            (sources[name] / "docs/versioning.toml").write_text(
                f"[site]\nimport-roots = [{roots}]\n"
            )
        selections = [
            release_batch.Selection(name, self.root, "c", "1.0.0", candidate, tag)
            for name, candidate, tag in (
                ("httk-core", True, "v1.0.0-rc0"),
                ("httk-workflow-vasp", True, "v1.0.0-rc0"),
                ("httk-old", False, "v0.9.0"),
            )
        ]
        return work, wheels, constraints, sources, selections

    @staticmethod
    def rehearsal_run(
        calls: list[tuple[list[str], Path, dict[str, str], Path]],
        freeze: str,
        imported: str = "{purelib}/httk/mod/__init__.py",
    ) -> Callable[[list[str], Path, dict[str, str], Path], None]:
        """Return a ``run`` stand-in writing fake venvs, freeze and probe output."""

        def run(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> None:
            calls.append((command, cwd, env, log))
            log.parent.mkdir(parents=True, exist_ok=True)
            output = "logged\n"
            venv = Path(env["VIRTUAL_ENV"])
            purelib = venv / "lib/python3.12/site-packages"
            if command[:2] == ["uv", "venv"]:
                Path(command[-1], "bin").mkdir(parents=True)
            elif command[:3] == ["uv", "pip", "freeze"]:
                output = freeze
            elif "sysconfig" in command[-1]:
                output = f"a warning\n{release_batch._PROBE}{purelib}\ntrailing noise\n"
            elif command[-1].startswith("import "):
                probed = imported.format(purelib=purelib)
                output = f"{release_batch._PROBE}{probed}\nan atexit warning\n"
            log.write_text(output)

        return run

    def test_ci_rehearsal_installs_each_candidate_leg_against_the_batch_wheels(
        self,
    ) -> None:
        """Each leg: own venv, editable source with batch wheels, freeze, CI make ci."""
        work, wheels, constraints, sources, selections = self.rehearsal_batch()
        self.workflow(
            sources["httk-core"], "release.yml", 'pip install -e ".[dev,ci]"\n'
        )
        freeze = (
            f"httk_core @ file://{wheels}/httk_core-1.0.0-py3-none-any.whl\n"
            "-e file:///somewhere/the-source\n"
            "httk-workflow-vasp @ "
            f"file://{wheels}/httk_workflow_vasp-1.0.0-py3-none-any.whl\n"
            "httk-old==0.9.0\nnumpy==2.0.0\n"
        )
        calls: list[tuple[list[str], Path, dict[str, str], Path]] = []
        with patch.object(
            release_batch, "run", side_effect=self.rehearsal_run(calls, freeze)
        ):
            release_batch._rehearse_ci(selections, work, sources, constraints, wheels)
        vasp = [call for call in calls if "httk-workflow-vasp-" in str(call[3])]
        self.assertEqual(len(calls), 12)  # httk-old is stable: not rehearsed
        source = sources["httk-workflow-vasp"]
        for number, leg in ((1, "dev"), (2, "dev,ci")):
            venv = work / f"venvs/rehearsal-httk-workflow-vasp-{number}"
            python = str(venv / "bin/python")
            logs = work / f"logs/rehearsal/httk-workflow-vasp-{number}"
            steps = vasp[4 * (number - 1) : 4 * number]
            self.assertEqual(
                [(command, log) for command, _cwd, _env, log in steps],
                [
                    (
                        ["uv", "venv", "--seed", "--python", "3.12", str(venv)],
                        Path(f"{logs}-venv.log"),
                    ),
                    (
                        [
                            "uv",
                            "pip",
                            "install",
                            "--python",
                            python,
                            "--find-links",
                            str(wheels),
                            "--constraint",
                            str(constraints),
                            *release_batch._refresh(selections),
                            "-e",
                            f"{source}[{leg}]",
                        ],
                        Path(f"{logs}-install.log"),
                    ),
                    (
                        ["uv", "pip", "freeze", "--python", python],
                        Path(f"{logs}-freeze.log"),
                    ),
                    (["make", "ci", f"PYTHON={python}"], Path(f"{logs}-ci.log")),
                ],
            )
            _command, cwd, env, _log = steps[3]
            self.assertEqual(
                (cwd, env["CI"], env["VIRTUAL_ENV"]), (source, "true", str(venv))
            )
            self.assertNotIn("CI", steps[1][2])
            self.assertFalse(venv.exists())

        calls.clear()
        with (
            patch.object(
                release_batch,
                "run",
                side_effect=self.rehearsal_run(
                    calls, freeze.replace("httk_core @ file://", "httk_core @ https://")
                ),
            ),
            self.assertRaisesRegex(
                ValueError,
                "httk-workflow-vasp leg dev: httk-core did not resolve from the batch wheels",
            ),
        ):
            release_batch._rehearse_ci(selections, work, sources, constraints, wheels)
        # httk-core's own rehearsal ignores its own line; httk-workflow-vasp's fails.
        self.assertEqual(
            [log.name for command, _cwd, _env, log in calls if command[0] == "make"],
            ["httk-core-1-ci.log"],
        )

        calls.clear()
        with (
            patch.object(
                release_batch,
                "run",
                side_effect=self.rehearsal_run(
                    calls, "httk-core==1.0.0\nhttk-workflow-vasp==1.0.0\n"
                ),
            ),
            self.assertRaisesRegex(
                ValueError,
                "^httk-core leg dev,ci: httk-workflow-vasp did not resolve from the "
                "batch wheels$",
            ),
        ):
            release_batch._rehearse_ci(selections, work, sources, constraints, wheels)

    def test_find_links_freeze_form_is_accepted_only_for_the_batch_wheel(
        self,
    ) -> None:
        """uv freezes a --find-links wheel as name==version: the batch wheel must exist."""
        work, wheels, _constraints, _sources, selections = self.rehearsal_batch()
        freeze = work / "freeze.log"
        freeze.write_text("httk_core==1.0.0\n")
        with self.assertRaisesRegex(ValueError, "httk-core did not resolve"):
            release_batch._assert_from_wheels(selections, freeze, wheels, "x")
        (wheels / "httk_core-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
        release_batch._assert_from_wheels(selections, freeze, wheels, "x")
        with self.assertRaisesRegex(
            ValueError, "^x: httk-workflow-vasp did not resolve"
        ):
            release_batch._assert_from_wheels(
                selections, freeze, wheels, "x", required=True
            )
        freeze.write_text("httk-core==1.0.1\n")
        with self.assertRaisesRegex(ValueError, "httk-core did not resolve"):
            release_batch._assert_from_wheels(selections, freeze, wheels, "x")

    def test_final_rehearsal_runs_test_all_against_installed_wheels(self) -> None:
        """One wheel venv; each module imports from it, then runs make test-all."""
        work, wheels, constraints, sources, selections = self.rehearsal_batch()
        for name in ("httk-core", "httk-workflow-vasp"):
            (sources[name] / "Makefile").write_text(
                "ci:\n\t@true\ntest-all:\n\t@true\n"
            )
        freeze = (
            f"httk-core @ file://{wheels}/httk_core-1.0.0-py3-none-any.whl\n"
            f"httk-workflow-vasp @ file://{wheels}/httk_workflow_vasp-1.0.0-py3-none-any.whl\n"
            "httk-old==0.9.0\n"
        )
        calls: list[tuple[list[str], Path, dict[str, str], Path]] = []
        printed = io.StringIO()
        overrides = {"TEST_TIMEOUT_SECONDS": "900", "HTTK_FOO": "x"}
        with (
            patch.object(
                release_batch, "run", side_effect=self.rehearsal_run(calls, freeze)
            ),
            patch.dict(os.environ, overrides),
            contextlib.redirect_stdout(printed),
        ):
            release_batch._rehearse_final(
                selections, work, sources, constraints, wheels
            )
        venv = work / "venvs/rehearsal-final"
        python = str(venv / "bin/python")
        commands = [command for command, *_ in calls]
        self.assertEqual(
            commands[1],
            [
                "uv",
                "pip",
                "install",
                "--python",
                python,
                "--find-links",
                str(wheels),
                "--constraint",
                str(constraints),
                "--refresh-package",
                "httk-core",
                "--refresh-package",
                "httk-workflow-vasp",
                "--refresh-package",
                "httk-old",
                "httk-core[dev,ci]",
                "httk-workflow-vasp[dev,ci]",
                "httk-old[dev,ci]",
            ],
        )
        probe = release_batch._PROBE
        self.assertIn(
            f"import httk.core; print('{probe}' + httk.core.__file__)", commands[4]
        )
        self.assertIn(
            f"import httk.codes.vasp; print('{probe}' + httk.codes.vasp.__file__)",
            commands[6],
        )
        test_all = ["make", "test-all", "TEST_PYTHONPATH=", f"PYTHON={python}"]
        for command, _cwd, env, _log in calls:
            self.assertNotIn("HTTK_FOO", env)
            if command == test_all:
                self.assertEqual(env["TEST_TIMEOUT_SECONDS"], "900")
            else:
                self.assertNotIn("TEST_TIMEOUT_SECONDS", env)
        self.assertEqual(
            [
                (cwd, log.name)
                for command, cwd, _env, log in calls
                if command == test_all
            ],
            [
                (sources["httk-core"], "final-httk-core-test-all.log"),
                (
                    sources["httk-workflow-vasp"],
                    "final-httk-workflow-vasp-test-all.log",
                ),
            ],
        )
        self.assertIn(
            "httk-old: no test-all target at v0.9.0; not part of the final rehearsal",
            printed.getvalue(),
        )
        self.assertFalse(venv.exists())
        self.assertTrue((work / "logs/rehearsal/final-freeze.log").is_file())
        serve = self.root / "httk-serve"
        (serve / "src/httk/serve/web").mkdir(parents=True)
        (serve / "src/httk/serve/web/__init__.py").write_text("")
        (serve / "docs").mkdir()
        (serve / "docs/versioning.toml").write_text(
            '[site]\nimport-roots = ["httk/serve", "httk/serve/web"]\n'
        )
        # The first documented root that is a regular package, not a namespace.
        self.assertEqual(release_batch._import_root(serve), "httk.serve.web")

        for case, imported, freeze_text, message in (
            (
                "snapshot import",
                f"{sources['httk-core']}/src/httk/core/__init__.py",
                freeze,
                "httk-core: httk.core imports from .*/sources/httk-core/src",
            ),
            (
                "candidate missing from wheels",
                "{purelib}/httk/core/__init__.py",
                freeze.splitlines()[0],
                "final rehearsal: httk-workflow-vasp did not resolve from the batch wheels",
            ),
        ):
            with (
                self.subTest(case=case),
                patch.object(
                    release_batch,
                    "run",
                    side_effect=self.rehearsal_run([], freeze_text, imported),
                ),
                self.assertRaisesRegex(ValueError, message),
            ):
                shutil.rmtree(work / "venvs")
                release_batch._rehearse_final(
                    selections, work, sources, constraints, wheels
                )
        log = work / "probe.log"
        log.write_text("only a warning\n")
        with self.assertRaisesRegex(ValueError, "^no HTTK-PROBE-PATH: line in "):
            release_batch._probed(log)


if __name__ == "__main__":
    unittest.main()
