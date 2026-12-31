"""Local-Git regression tests for final batch publication."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import release_batch, release_publish
from tools.release_batch import Selection, development_branch, fingerprint, git


def _run(*args: str, cwd: Path | None = None) -> str:
    """Run a checked command for a disposable Git fixture."""

    return subprocess.run(
        args, cwd=cwd, text=True, check=True, capture_output=True
    ).stdout.strip()


class PublicationFixture(unittest.TestCase):
    """A small batch with bare origins and an aggregate gitlink snapshot."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.modules: list[Selection] = []
        self.module_repos: dict[str, Path] = {}
        # Never the real fixed directory, which a release check may be using.
        root = patch.object(release_batch, "RELEASE_ROOT", self.root / "release")
        root.start()
        self.addCleanup(root.stop)
        # Commands get CI=true only from the tool (as GitHub's runner sets it itself).
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CI", None)
        self.events: list[tuple[Path, tuple[str, ...]]] = []
        self.envs: list[dict[str, str]] = []
        self.freeze = "numpy==2.0.0\n"
        self.fail_on: str | None = None
        runner = patch.object(release_publish, "run", side_effect=self._run)
        runner.start()
        self.addCleanup(runner.stop)

    def _run(
        self, command: list[str], cwd: Path, env: dict[str, str], log: Path
    ) -> None:
        """Stand in for ``run``: record, fake venvs and freeze output, or fail."""

        self.events.append((cwd, ("run", *command)))
        self.envs.append(env)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(self.freeze if command[:3] == ["uv", "pip", "freeze"] else "")
        if self.fail_on is not None and self.fail_on in " ".join(command):
            raise subprocess.CalledProcessError(1, command)
        if command[:2] == ["uv", "venv"]:
            Path(command[-1], "bin").mkdir(parents=True)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _release(self, state: Path) -> None:
        """Run both stages for the next group: PyPI-resolved CI, then publication."""

        release_publish.pypi_ci(state)
        release_publish.publish(state, "Test User", "test@example.invalid")

    def _repository(
        self, name: str, dependencies: list[str] | None = None, main_only: bool = False
    ) -> Selection:
        """Create a main/develop (or main-only) candidate repository and its bare origin."""

        remote = self.root / f"{name}.git"
        repo = self.root / name
        _run("git", "init", "--bare", str(remote))
        _run("git", "init", "-b", "main", str(repo))
        _run("git", "config", "user.name", "Test User", cwd=repo)
        _run("git", "config", "user.email", "test@example.invalid", cwd=repo)
        dependencies = dependencies or []
        project = [
            "[project]",
            f'name = "{name}"',
            'version = "1.0.0"',
            "dependencies = [",
            *(f'  "{dependency}",' for dependency in dependencies),
            "]",
            "[project.optional-dependencies]",
            "docs = []",
        ]
        (repo / "pyproject.toml").write_text("\n".join(project) + "\n")
        (repo / "code.py").write_text("main = True\n")
        (repo / ".github/workflows").mkdir(parents=True)
        (repo / ".github/workflows/ci.yaml").write_text(
            "      - run: pip install -e .[dev]\n"
        )
        _run("git", "add", ".", cwd=repo)
        _run("git", "commit", "-m", "main", cwd=repo)
        _run("git", "remote", "add", "origin", str(remote), cwd=repo)
        _run("git", "push", "-u", "origin", "main", cwd=repo)
        branch = "main" if main_only else "develop"
        if not main_only:
            _run("git", "switch", "-c", "develop", cwd=repo)
        (repo / "code.py").write_text("candidate = True\n")
        _run("git", "commit", "-am", "candidate", cwd=repo)
        commit = _run("git", "rev-parse", "HEAD", cwd=repo)
        _run("git", "tag", "v1.0.0-rc0", cwd=repo)
        _run("git", "push", "-u", "origin", branch, cwd=repo)
        selection = Selection(name, repo, commit, "1.0.0", True, "v1.0.0-rc0")
        self.modules.append(selection)
        self.module_repos[name] = repo
        return selection

    def _site(self) -> Path:
        """Create a clean, pushed aggregate site pinned to all candidates."""

        remote = self.root / "site.git"
        site = self.root / "site"
        _run("git", "init", "--bare", str(remote))
        _run("git", "init", "-b", "main", str(site))
        _run("git", "config", "user.name", "Test User", cwd=site)
        _run("git", "config", "user.email", "test@example.invalid", cwd=site)
        (site / "README.md").write_text("site\n")
        _run("git", "add", "README.md", cwd=site)
        _run("git", "commit", "-m", "site", cwd=site)
        for selection in self.modules:
            path = f"submodules/{selection.name}"
            _run(
                "git",
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                str(selection.repo),
                path,
                cwd=site,
            )
            nested = site / path
            commit = (
                git(selection.repo, "rev-parse", development_branch(selection.repo))
                if selection.candidate
                else selection.commit
            )
            _run("git", "checkout", "--detach", commit, cwd=nested)
            _run("git", "add", path, cwd=site)
        _run("git", "commit", "-m", "pins", cwd=site)
        _run("git", "remote", "add", "origin", str(remote), cwd=site)
        _run("git", "push", "-u", "origin", "main", cwd=site)
        return site

    def _state(self, site: Path) -> Path:
        """Write successful code/docs evidence matching the fixture."""

        records = []
        for selection in self.modules:
            records.append(
                {
                    "name": selection.name,
                    "repo": str(selection.repo),
                    "commit": selection.commit,
                    "version": selection.version,
                    "candidate": selection.candidate,
                    "tag": selection.tag,
                    "code_fingerprint": fingerprint(selection.repo, code_only=True),
                }
            )
        state = {
            "schema": 1,
            "status": "code-passed",
            "rehearsal": "passed",
            "selections": records,
            "docs": {
                "status": "passed",
                "fingerprints": {
                    selection.name: fingerprint(selection.repo)
                    for selection in self.modules
                },
                "site": {
                    "repo": str(site),
                    "fingerprint": fingerprint(site),
                    "heads": {
                        selection.name: git(
                            selection.repo,
                            "rev-parse",
                            development_branch(selection.repo),
                        )
                        if selection.candidate
                        else selection.commit
                        for selection in self.modules
                    },
                },
            },
        }
        path = self.root / "state.json"
        path.write_text(json.dumps(state))
        return path

    def _unsigned_signer(
        self, commands: list[tuple[Path, tuple[str, ...]]] | None = None
    ):
        """Replace only signing with an annotated tag for disposable test keys."""

        original = release_publish.git

        def fake(repo: Path, *args: str) -> str:
            if commands is not None:
                commands.append((repo, args))
            if "tag" in args and "-s" in args:
                tag_at = args.index("tag")
                tag = args[tag_at + 4]
                commit = args[tag_at + 5]
                return original(repo, "tag", "-a", "-m", tag, tag, commit)
            if args[:1] == ("verify-tag",):
                return ""
            return original(repo, *args)

        return fake

    def test_late_dirty_candidate_changes_no_refs(self) -> None:
        """A later preflight failure leaves an earlier candidate untouched."""

        first = self._repository("first")
        second = self._repository("second")
        site = self._site()
        state = self._state(site)
        (second.repo / "docs").mkdir()
        (second.repo / "docs" / "note.txt").write_text("untracked but code-only safe\n")
        evidence = json.loads(state.read_text())
        evidence["docs"]["fingerprints"]["second"] = fingerprint(second.repo)
        state.write_text(json.dumps(evidence))
        before_main = git(first.repo, "rev-parse", "refs/heads/main")

        with self.assertRaises(release_publish.PublicationError):
            self._release(state)

        self.assertEqual(before_main, git(first.repo, "rev-parse", "refs/heads/main"))
        self.assertEqual(
            before_main,
            _run(
                "git", "ls-remote", "origin", "refs/heads/main", cwd=first.repo
            ).split()[0],
        )
        self.assertIsNone(release_publish._local_tag_commit(first.repo, "v1.0.0"))

    def test_stale_local_main_can_fast_forward(self) -> None:
        """Pulling develop need not advance an older local main checkout ref."""
        selection = self._repository("only")
        git(selection.repo, "push", "origin", "develop:main")
        (selection.repo / "README.md").write_text("Verified docs commit\n")
        git(selection.repo, "add", "README.md")
        git(selection.repo, "commit", "-m", "docs")
        git(selection.repo, "push", "origin", "develop")
        final = git(selection.repo, "rev-parse", "HEAD")
        state = self._state(self._site())
        with patch.object(release_publish, "git", side_effect=self._unsigned_signer()):
            self._release(state)
        self.assertEqual(git(selection.repo, "rev-parse", "main"), final)

    def test_groups_include_new_versions_pinned_through_stable_dependencies(
        self,
    ) -> None:
        """A generated docs lock needs transitive candidate versions published."""
        core = self._repository("httk-core")
        bridge = self._repository("httk-bridge", ["httk-core>=0.9"])
        stable_bridge = Selection(
            bridge.name, bridge.repo, bridge.commit, bridge.version, False, "v1.0.0"
        )
        consumer = self._repository("httk-consumer", ["httk-bridge>=1.0"])
        (consumer.repo / "docs").mkdir()
        (consumer.repo / "docs/requirements.lock").write_text(
            "httk-core==1.0.0\nhttk-bridge==1.0.0\n"
        )
        self.assertEqual(
            release_publish.release_groups([consumer, stable_bridge, core]),
            [["httk-core"], ["httk-consumer"]],
        )

    def test_stale_documentation_evidence_is_rejected(self) -> None:
        """A changed committed aggregate snapshot cannot authorize release refs."""

        candidate = self._repository("only")
        site = self._site()
        state = self._state(site)
        (site / "README.md").write_text("changed\n")
        _run("git", "commit", "-am", "changed", cwd=site)
        _run("git", "push", cwd=site)

        with self.assertRaisesRegex(
            release_publish.PublicationError, "fingerprint is stale"
        ):
            self._release(state)

        self.assertIsNone(release_publish._remote_tag_commit(candidate.repo, "v1.0.0"))

    def test_docs_only_commit_after_rc0_is_the_final_tag(self) -> None:
        """The final tag follows the validated docs commit, not the original rc0."""

        candidate = self._repository("only")
        (candidate.repo / "docs").mkdir()
        (candidate.repo / "docs" / "release.md").write_text("release notes\n")
        _run("git", "add", "docs", cwd=candidate.repo)
        _run("git", "commit", "-m", "docs", cwd=candidate.repo)
        final = git(candidate.repo, "rev-parse", "HEAD")
        _run("git", "push", cwd=candidate.repo)
        site = self._site()
        state = self._state(site)

        with patch.object(release_publish, "git", self._unsigned_signer()):
            self._release(state)

        self.assertNotEqual(candidate.commit, final)
        self.assertEqual(
            final, release_publish._remote_tag_commit(candidate.repo, "v1.0.0")
        )

    def test_local_lightweight_final_tag_is_rejected_before_main_changes(self) -> None:
        """An exact but unsigned local final tag cannot be silently reused."""

        candidate = self._repository("only")
        site = self._site()
        state = self._state(site)
        _run("git", "tag", "v1.0.0", cwd=candidate.repo)
        before_main = git(candidate.repo, "rev-parse", "refs/heads/main")

        with self.assertRaisesRegex(
            release_publish.PublicationError, "annotated signed"
        ):
            self._release(state)

        self.assertEqual(
            before_main, git(candidate.repo, "rev-parse", "refs/heads/main")
        )
        self.assertEqual(
            before_main,
            _run(
                "git", "ls-remote", "origin", "refs/heads/main", cwd=candidate.repo
            ).split()[0],
        )

    def test_remote_lightweight_final_tag_is_rejected_before_main_changes(self) -> None:
        """A remote-only lightweight final tag cannot be silently reused."""

        candidate = self._repository("only")
        site = self._site()
        state = self._state(site)
        _run("git", "tag", "v1.0.0", cwd=candidate.repo)
        _run(
            "git",
            "push",
            "origin",
            "refs/tags/v1.0.0:refs/tags/v1.0.0",
            cwd=candidate.repo,
        )
        _run("git", "tag", "-d", "v1.0.0", cwd=candidate.repo)
        before_main = git(candidate.repo, "rev-parse", "refs/heads/main")

        with self.assertRaisesRegex(
            release_publish.PublicationError, "annotated signed"
        ):
            self._release(state)

        self.assertEqual(
            before_main, git(candidate.repo, "rev-parse", "refs/heads/main")
        )
        self.assertEqual(
            before_main,
            _run(
                "git", "ls-remote", "origin", "refs/heads/main", cwd=candidate.repo
            ).split()[0],
        )
        self.assertIsNone(release_publish._local_tag_commit(candidate.repo, "v1.0.0"))

    def test_retry_completes_half_published_batch_without_force(self) -> None:
        """A retry preserves the first atomic result and finishes the remainder."""

        first = self._repository("first")
        second = self._repository("second")
        site = self._site()
        state = self._state(site)
        commands: list[tuple[Path, tuple[str, ...]]] = []
        signer = self._unsigned_signer(commands)
        failed = False

        def fail_second_push(repo: Path, *args: str) -> str:
            nonlocal failed
            if repo == second.repo and args[:1] == ("push",) and not failed:
                failed = True
                raise subprocess.CalledProcessError(1, ["git", *args])
            return signer(repo, *args)

        with (
            patch.object(release_publish, "git", fail_second_push),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self._release(state)
        self.assertEqual(
            first.commit, release_publish._remote_tag_commit(first.repo, "v1.0.0")
        )
        self.assertIsNone(release_publish._remote_tag_commit(second.repo, "v1.0.0"))

        with patch.object(release_publish, "git", signer):
            self._release(state)
        self.assertEqual(
            second.commit, release_publish._remote_tag_commit(second.repo, "v1.0.0")
        )
        pushes = [args for _, args in commands if args[:1] == ("push",)]
        self.assertTrue(pushes)
        self.assertTrue(all("--force" not in args for args in pushes))

    def test_main_only_candidate_publishes_only_the_tag(self) -> None:
        """A main-only candidate gets its signed tag; origin/main is never pushed."""

        candidate = self._repository("only", main_only=True)
        state = self._state(self._site())
        commands: list[tuple[Path, tuple[str, ...]]] = []

        with patch.object(release_publish, "git", self._unsigned_signer(commands)):
            self._release(state)

        remote_main = release_publish._remote_ref(candidate.repo, "refs/heads/main")
        self.assertEqual(candidate.commit, remote_main)
        self.assertEqual(
            candidate.commit,
            release_publish._remote_tag_commit(candidate.repo, "v1.0.0"),
        )
        pushes = [args for _, args in commands if args[:1] == ("push",)]
        self.assertEqual(
            [("push", "--atomic", "origin", "refs/tags/v1.0.0:refs/tags/v1.0.0")],
            pushes,
        )
        self.assertFalse(any(args[:1] == ("update-ref",) for _, args in commands))

        commands.clear()
        output = io.StringIO()
        with (
            patch.object(release_publish, "git", self._unsigned_signer(commands)),
            contextlib.redirect_stdout(output),
        ):
            self._release(state)
        self.assertIn("Every release group is published", output.getvalue())
        self.assertFalse(any(args[:1] == ("push",) for _, args in commands))

    def test_main_only_docs_commit_after_rc0_is_the_final_tag(self) -> None:
        """A pushed main-only docs commit is tagged; only that tag is pushed."""

        candidate = self._repository("only", main_only=True)
        (candidate.repo / "docs").mkdir()
        (candidate.repo / "docs" / "release.md").write_text("release notes\n")
        _run("git", "add", "docs", cwd=candidate.repo)
        _run("git", "commit", "-m", "docs", cwd=candidate.repo)
        _run("git", "push", cwd=candidate.repo)
        final = git(candidate.repo, "rev-parse", "HEAD")
        state = self._state(self._site())
        commands: list[tuple[Path, tuple[str, ...]]] = []

        with patch.object(release_publish, "git", self._unsigned_signer(commands)):
            self._release(state)

        self.assertNotEqual(candidate.commit, final)
        self.assertEqual(
            final, release_publish._remote_tag_commit(candidate.repo, "v1.0.0")
        )
        self.assertEqual(
            final, release_publish._remote_ref(candidate.repo, "refs/heads/main")
        )
        pushes = [args for _, args in commands if args[:1] == ("push",)]
        self.assertEqual(
            [("push", "--atomic", "origin", "refs/tags/v1.0.0:refs/tags/v1.0.0")],
            pushes,
        )

    def test_main_only_candidate_requires_pushed_main(self) -> None:
        """An unpushed main-only commit stops preflight before any tag is made."""

        candidate = self._repository("only", main_only=True)
        (candidate.repo / "README.md").write_text("docs\n")
        _run("git", "add", "README.md", cwd=candidate.repo)
        _run("git", "commit", "-m", "docs", cwd=candidate.repo)

        with self.assertRaisesRegex(
            release_publish.PublicationError, "main differs from origin/main"
        ):
            release_publish._preflight_candidate(candidate)
        self.assertIsNone(release_publish._local_tag_commit(candidate.repo, "v1.0.0"))

    def test_mixed_batch_publishes_develop_and_main_only(self) -> None:
        """Develop candidates fast-forward main; main-only candidates are only tagged."""

        developed = self._repository("developed")
        main_only = self._repository("mainonly", main_only=True)
        state = self._state(self._site())
        commands: list[tuple[Path, tuple[str, ...]]] = []

        with patch.object(release_publish, "git", self._unsigned_signer(commands)):
            self._release(state)

        for selection in (developed, main_only):
            self.assertEqual(
                selection.commit,
                release_publish._remote_ref(selection.repo, "refs/heads/main"),
            )
            self.assertEqual(
                selection.commit,
                release_publish._remote_tag_commit(selection.repo, "v1.0.0"),
            )
        pushes = {repo: args for repo, args in commands if args[:1] == ("push",)}
        self.assertIn("refs/heads/main:refs/heads/main", pushes[developed.repo])
        self.assertNotIn("refs/heads/main:refs/heads/main", pushes[main_only.repo])

    def test_release_groups_use_optional_dependencies_and_reject_cycles(self) -> None:
        """Candidate extras order groups, while cycles stop publication planning."""

        core = self._repository("core")
        addon = self._repository("addon", ["core[docs]>=1"])
        self.assertEqual(
            [["core"], ["addon"]], release_publish.release_groups([core, addon])
        )

        left = self._repository("left", ["right>=1"])
        right = self._repository("right", ["left>=1"])
        with self.assertRaisesRegex(release_publish.PublicationError, "cycle"):
            release_publish.release_groups([left, right])

    def ci_runs(self) -> list[str]:
        """Return the modules whose PyPI-resolved ``make ci`` ran, in order."""

        return [
            cwd.name for cwd, args in self.events if args[:3] == ("run", "make", "ci")
        ]

    def test_one_group_per_invocation_after_pypi_ci(self) -> None:
        """Each run publishes the next group after its CI; then it only reports."""

        core = self._repository("core")
        addon = self._repository("addon", ["core>=1"])
        state = self._state(self._site())
        signer = self._unsigned_signer(self.events)
        output = io.StringIO()
        with (
            patch.object(release_publish, "git", signer),
            contextlib.redirect_stdout(output),
        ):
            self._release(state)
        self.assertEqual(
            core.commit, release_publish._remote_tag_commit(core.repo, "v1.0.0")
        )
        self.assertIsNone(release_publish._remote_tag_commit(addon.repo, "v1.0.0"))
        self.assertEqual(self.ci_runs(), ["core"])
        self.assertIn("Create these GitHub releases now", output.getvalue())
        self.assertIn("core: v1.0.0", output.getvalue())
        evidence = json.loads(state.read_text())
        self.assertEqual(
            evidence["publication_ci"],
            {"core": {"commit": core.commit, "legs": ["dev"]}},
        )
        self.assertEqual(list(evidence["publication"]), ["core"])
        work = self.root / "release/publish-ci"
        python = str(work / "venvs/core-1/bin/python")
        runs = [args[1:] for _cwd, args in self.events if args[0] == "run"]
        self.assertEqual(
            runs,
            [
                (
                    "uv",
                    "venv",
                    "--seed",
                    "--python",
                    "3.12",
                    str(work / "venvs/core-1"),
                ),
                (
                    "uv",
                    "pip",
                    "install",
                    "--refresh",
                    "--python",
                    python,
                    "--constraint",
                    str(work / "constraints.txt"),
                    "-e",
                    f"{work / 'core'}[dev]",
                ),
                ("uv", "pip", "freeze", "--python", python),
                ("make", "ci", f"PYTHON={python}"),
            ],
        )
        self.assertEqual(self.envs[-1]["CI"], "true")
        self.assertNotIn("CI", self.envs[1])
        self.assertEqual(
            (work / "constraints.txt").read_text(), "core==1.0.0\naddon==1.0.0\n"
        )
        self.assertFalse((work / "venvs/core-1").exists())
        self.assertTrue((work / "logs/core-1-ci.log").is_file())

        self.events.clear()
        with patch.object(release_publish, "git", signer):
            self._release(state)
        self.assertEqual(
            addon.commit, release_publish._remote_tag_commit(addon.repo, "v1.0.0")
        )
        self.assertEqual(self.ci_runs(), ["addon"])
        pushes = [repo for repo, args in self.events if args[:1] == ("push",)]
        self.assertEqual(pushes, [addon.repo])

        self.events.clear()
        output = io.StringIO()
        with (
            patch.object(release_publish, "git", signer),
            contextlib.redirect_stdout(output),
        ):
            self._release(state)
        self.assertIn(
            "Every release group is published. Next: make release-final-check",
            output.getvalue(),
        )
        self.assertFalse(any(args[0] in {"push", "run"} for _, args in self.events))

    def test_a_published_member_may_move_on_before_the_next_group(self) -> None:
        """A published member is checked at its tag; pypi-ci needs no signing keys."""

        core = self._repository("core")
        addon = self._repository("addon", ["core>=1"])
        state = self._state(self._site())
        signer = self._unsigned_signer()
        with patch.object(release_publish, "git", signer):
            self._release(state)
        (core.repo / "code.py").write_text("fixed_after_release = True\n")
        _run("git", "commit", "-am", "fix after release", cwd=core.repo)
        _run("git", "push", "origin", "develop", cwd=core.repo)

        def no_keys(repo: Path, *args: str) -> str:
            if args[:1] == ("verify-tag",):
                raise subprocess.CalledProcessError(1, ["git", *args])
            return signer(repo, *args)

        self.events.clear()
        with patch.object(release_publish, "git", no_keys):
            release_publish.pypi_ci(state)
        self.assertEqual(self.ci_runs(), ["addon"])
        with (
            patch.object(release_publish, "git", no_keys),
            self.assertRaisesRegex(
                release_publish.PublicationError, "core: local: final tag signature"
            ),
        ):
            release_publish.publish(state, "Test User", "test@example.invalid")
        with patch.object(release_publish, "git", signer):
            release_publish.publish(state, "Test User", "test@example.invalid")
        self.assertEqual(
            addon.commit, release_publish._remote_tag_commit(addon.repo, "v1.0.0")
        )
        _run(
            "git", "tag", "-f", "-a", "-m", "moved", "v1.0.0", "develop", cwd=core.repo
        )
        with self.assertRaisesRegex(ValueError, "core: code inputs changed"):
            release_batch.verify_code(json.loads(state.read_text()))

    def test_publication_record_without_remote_tag_is_unpublished(self) -> None:
        """A recorded member whose final tag is not on origin is published again."""

        core = self._repository("core")
        state = self._state(self._site())
        evidence = json.loads(state.read_text())
        evidence["publication"] = {"core": {"commit": core.commit, "tag": "v1.0.0"}}
        state.write_text(json.dumps(evidence))
        with patch.object(release_publish, "git", self._unsigned_signer(self.events)):
            self._release(state)
        self.assertEqual(self.ci_runs(), ["core"])
        self.assertEqual(
            core.commit, release_publish._remote_tag_commit(core.repo, "v1.0.0")
        )

    def test_ci_runs_before_any_push_and_a_failure_prevents_it(self) -> None:
        """Every CI leg of the group runs first; one failure leaves no published ref."""

        first = self._repository("first")
        second = self._repository("second")
        state = self._state(self._site())
        signer = self._unsigned_signer(self.events)
        with patch.object(release_publish, "git", signer):
            self._release(state)
        kinds = [args[0] for _cwd, args in self.events if args[0] in {"run", "push"}]
        self.assertEqual(self.ci_runs(), ["first", "second"])
        self.assertEqual(kinds, ["run"] * 8 + ["push", "push"])
        for selection in (first, second):
            self.assertEqual(
                selection.commit,
                release_publish._remote_tag_commit(selection.repo, "v1.0.0"),
            )

    def test_failing_ci_or_install_or_local_member_prevents_the_push(self) -> None:
        """CI failure propagates; install failure explains PyPI; file:// members fail."""

        first = self._repository("first")
        second = self._repository("second")
        state = self._state(self._site())
        signer = self._unsigned_signer(self.events)
        cases = (
            ("make ci", None, subprocess.CalledProcessError, "make"),
            (
                "uv pip install",
                None,
                release_publish.PublicationError,
                (
                    r"^first: installing from PyPI failed \(dependencies may not yet "
                    r"be on PyPI, or another resolution or network error\); see "
                    r".*/publish-ci/logs/first-1-install.log\. If the previous group "
                    "is not on PyPI yet, publish its GitHub releases, wait, then rerun "
                    "make release-pypi-ci$"
                ),
            ),
            (
                None,
                "first @ file:///elsewhere/first\nnumpy==2.0.0\n",
                release_publish.PublicationError,
                (
                    "^second leg dev: first was installed from file:///elsewhere/first, "
                    "not from PyPI$"
                ),
            ),
        )
        for fail_on, freeze, error, message in cases:
            with self.subTest(fail_on=fail_on, freeze=freeze):
                self.events.clear()
                self.fail_on = fail_on
                self.freeze = freeze or "numpy==2.0.0\n"
                with (
                    patch.object(release_publish, "git", signer),
                    self.assertRaisesRegex(error, message),
                ):
                    self._release(state)
                self.assertFalse(any(args[:1] == ("push",) for _, args in self.events))
                for selection in (first, second):
                    self.assertIsNone(
                        release_publish._remote_tag_commit(selection.repo, "v1.0.0")
                    )

    def test_publish_runs_only_git_and_needs_ci_evidence_at_the_head(self) -> None:
        """Publication runs no command but Git and refuses missing or stale CI."""

        core = self._repository("core")
        state = self._state(self._site())
        signer = self._unsigned_signer(self.events)
        with (
            patch.object(release_publish, "git", signer),
            self.assertRaisesRegex(
                release_publish.PublicationError,
                "^no PyPI-resolved CI evidence at the commit to be tagged for core; "
                "run make release-pypi-ci first$",
            ),
        ):
            release_publish.publish(state, "Test User", "test@example.invalid")
        self.assertFalse(any(args[0] in {"run", "push"} for _, args in self.events))

        with patch.object(release_publish, "git", signer):
            release_publish.pypi_ci(state)
        self.assertIsNone(release_publish._remote_tag_commit(core.repo, "v1.0.0"))
        evidence = json.loads(state.read_text())
        evidence["publication_ci"]["core"]["commit"] = "0" * 40
        state.write_text(json.dumps(evidence))
        self.events.clear()
        with (
            patch.object(release_publish, "git", signer),
            self.assertRaisesRegex(release_publish.PublicationError, "for core;"),
        ):
            release_publish.publish(state, "Test User", "test@example.invalid")
        self.assertFalse(any(args[0] in {"run", "push"} for _, args in self.events))

        with patch.object(release_publish, "git", signer):
            release_publish.pypi_ci(state)
        self.events.clear()
        with patch.object(release_publish, "git", signer):
            release_publish.publish(state, "Test User", "test@example.invalid")
        self.assertEqual(
            core.commit, release_publish._remote_tag_commit(core.repo, "v1.0.0")
        )
        self.assertFalse(any(args[0] == "run" for _, args in self.events))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
