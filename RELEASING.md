# Releasing *httk₂*

## tl;dr making a synchronized *httk₂* release

Run steps 3–6 in the same development shell (they share
`/tmp/httk-release-tests`), and step 6b wherever your signing key is.

1. In every module to release, commit the final `project.version` on `develop`
   (`main` in `httk-workflow-<code>` repositories) and push; then `make pull`.
2. Mark each at its HEAD with a local tag, never pushed:
   `git -C modules/<module> tag vX.Y.Z-rc0`.
3. `make release-check-all`.
4. `make release-docs-build`, then commit and push the module docs it changed.
5. `make release-aggregate-docs-build`, then commit and push
   `modules/httk.github.io` on `main`.
6. For each release group, in the order the commands print:
   1. `make release-pypi-ci`.
   2. `make release-merge-tag-and-push-main` (Git only; signs and pushes the
      final `vX.Y.Z` tags and `main`).
   3. Publish the group's GitHub releases and wait until the packages are on
      PyPI and the versioned docs have deployed.

   Stop when `make release-merge-tag-and-push-main` says every group is
   published.
7. In this repository, set the metapackage's `project.version` and dependency
   floors to the batch's versions, commit on `main`, and run
   `make release-prepare VERSION=vX.Y.Z` and then `make release-final-check`.
8. Create the signed tag `vX.Y.Z` at `main`'s HEAD, push `main` and the tag, and
   publish the GitHub release. Its full test suite must pass before the upload
   to PyPI.

The coordinated workflow checks a whole release batch before any member needs
to be published. Code validation and documentation preparation are separate:
fixing a cross-reference or regenerating an inventory does not repeat the
Python matrix. GitHub still builds and validates each published distribution.

## Select and check a batch

Requirements: Python 3.12+, Git, make, uv, Node/npm for modules with JavaScript,
network access for Python tools/packages and published inventories, and a Git
signing key for the final publication command. The code matrix uses Python
3.12, 3.13, 3.14 and 3.15; uv obtains missing interpreters.

1. Commit the intended module changes on `develop` (or `main` in main-only
   repositories), including the chosen final `project.version`. Run
   `make checkout-develop` if needed to explicitly select development
   branches, then `make pull` in this repository. Pull preserves
   current branches and uses their configured upstreams.
2. Tag each module to release at its current `develop` HEAD:

   ```console
   git -C modules/httk-core tag v2.3.4-rc0
   ```

   A repository's development branch is `develop` when a local or
   `origin/develop` branch exists, otherwise `main`. Main-only repositories
   (the `httk-workflow-<code>` repositories) are developed directly on `main`;
   tag them at their checked-out, clean `main` HEAD instead. Every checked-out
   `httk-workflow-<code>` repository is in the default `HTTK_MODULES`. One
   that has neither such an rc0 nor a stable release fails selection (all
   such repositories are listed together); tag it or exclude it, for example:

   ```console
   make release-check-all HTTK_MODULES="httk-core httk-store httk-atomistic httk-analyse httk-serve httk-workflow"
   ```

   Later stages use the batch recorded by this check.

   The tag is a local selection marker. The corresponding `pyproject.toml`
   must declare `version = "2.3.4"`, **not** a prerelease version.
   Unselected modules use the latest stable-tagged commit on `origin/main`
   (or local `main` when no remote-tracking branch exists). Selection follows
   main-branch commit history, not tag dates. An old rc0 away from HEAD does
   not select a module, but an unfinalised rc0 at a checked-out HEAD other
   than the development-branch HEAD is an error. An unfinalised rc0 for the
   development branch's own version that is behind its HEAD stays the
   candidate when every later commit changes only `docs/` or root
   Markdown/reStructuredText prose (such as the documentation commits of an
   earlier attempt): the code is checked at the rc0 commit. A later code
   change, or an rc0 off the branch's history, is an error: move the rc0 to
   HEAD to release that version, or delete it to use the stable release. No
   versions or dependency floors are changed for you.
   `make pull` fetches tags and the configured remote-tracking refs (normally
   including `origin/main`) before selection. With a restricted fetch refspec,
   fetch `origin/main` explicitly if needed. Stable final tags are
   treated as your release records, without querying PyPI publication status.

3. Run:

   ```console
   make release-check-all
   ```

   The helper snapshots the chosen commits and installs the complete batch
   together in a fresh environment for each Python version. It runs every
   candidate's `make ci-all` (static checks, module and integration tests)
   and every module reused from a stable release's `make test-all`, or
   `make test` where the Makefile has no `test-all` target (older releases),
   and stops at the first failure. A stable release's code is published and
   cannot change, so its lint and type checks are not rerun: a new
   third-party release (for example new type stubs) must not block a batch
   that cannot fix them. Distribution and isolated wheel checks
   retain packaging coverage. **This phase does not build or refresh docs.**
   Incompatible dependency requirements fail resolution; unpublished members
   of this batch are supplied locally rather than deferred to another cycle.
   Every rc0 candidate must carry a byte-identical copy of this repository's
   `tools/check_test_layout.py`, and its Makefile must define `ci-all` and
   `test-all`; the check refuses a missing or stale copy, or a missing target,
   before running any gate.

   After the wheel checks, a Python 3.12 rehearsal reproduces what happens
   after publication, with the batch wheels standing in for PyPI. First, for
   each candidate and each distinct extras set in the `pip install` lines of
   its GitHub CI (`.github/workflows/ci.yaml`, `ci.yml` or else
   `release.yml`), it installs the candidate alone, editable with those
   extras, requires its candidate siblings to resolve from the batch wheels,
   and runs `CI=true make ci`. Constraint files, extra positional
   requirements, `if:` conditions and job-specific commands (such as database
   jobs running pytest directly) are not reproduced. Then it installs every
   module's wheel non-editable with its `dev` and `ci` extras in one
   environment and runs each module's `make test-all` against it from its
   snapshot; a stable release without `test-all` is skipped with a note. The
   snapshot keeps `src/` for tests that check repository sources (such as
   generated-code currency and vendored definitions); an import probe first
   proves the package itself resolves to site-packages. The batch state
   records `rehearsal: passed`, which the later stages require.
   `TEST_TIMEOUT_SECONDS`, `EXTENDED_TEST_TIMEOUT_SECONDS`,
   `HTTK_TEST_MAX_RSS_GB` and `HTTK_TEST_MAX_PSS_GB`, when set, are passed
   through to the rehearsal's `make ci` and `make test-all`.

   To rerun only some Python versions, for example after a fix that cannot
   affect the others, name them:

   ```console
   make release-check-all PYTHONS="3.15"
   ```

   The distribution and wheel checks run on Python 3.12 either way. The batch
   state records the versions checked (`pythons`). The omitted
   versions then rest on the earlier run, so do this only when the changes
   since that run cannot affect them.

4. For code failures, fix and commit the affected module, move its rc0 marker
   to the new HEAD, and repeat the code check:

   ```console
   git -C modules/httk-core tag -f v2.3.4-rc0
   make release-check-all
   ```

   Keep these markers local; do not use `git push --tags`. A final `vX.Y.Z`
   release tag is never moved by this workflow.

The batch and gate evidence are recorded in ignored `.release-batch.json`;
complete logs, isolated sources and wheels remain in `/tmp/httk-release-tests/check`.
Each Python version's environment is deleted once its gates pass; a failed one
stays for inspection. Everything the stages write, including the temporary files
of the tests they run (`TMPDIR` is `/tmp/httk-release-tests/tmp`), stays below
`/tmp/httk-release-tests`. Each `make release-check-all` deletes that whole
directory first, but only if it is a real directory you own; anything else there
stops the check. Keep the directory and the report until publication completes,
and run only one release check at a time. The later commands use this same
checkout and evidence. `RELEASE_STATE=/path/to/state.json` selects another local
report. Starting another code check invalidates the prior success, even if the
new selection or an early gate fails.

## Test time budget

Every module repository has three test profiles. The *normal* profile
(`make test`) is what `make ci` runs, hence every push and every matrix lane.
The *extended* profile (`make test-extended`) adds the tests marked `extended`
and runs profile-scaled tests at extended depth. The *full* profile
(`make test-full`) holds slow exhaustive checks and is never automated.

| Stage | Runs |
|---|---|
| `make ci`, every matrix lane of `make release-check-all` | normal profile (lanes run candidates' `make ci-all`: normal profile, then `test-integration`, the integration tests at extended depth; stable releases' `make test-all`) |
| wheel-installed final rehearsal, `make release-final-check` (the PyPI full suite) | `make test-all`: extended plus integration (*httk-store*: normal plus integration; its extended tests run in its database CI lanes on every push) |
| `make test-full` | on explicit request only |

Budget, measured with `-n 4` on the development workstation: the normal profile
takes at most 10 minutes, the extended profile adds at most 10 more, and no
single normal test runs longer than 30 s or extended test longer than 60 s.
The serial timing-test pass (`--serial`) counts toward the budget in full, not divided by the workers (modules without timing tests skip it). The budget is a convention, not a timeout. Check it from junit XML:

```console
python -m pytest tests/module -n 4 -m "not extended and not timing" --junitxml=normal.xml
python -m pytest tests/module -n 0 -m "timing and not extended" --junitxml=normal-timing.xml
python tools/test_durations.py normal.xml --serial normal-timing.xml --limit 30 --budget-minutes 10
HTTK_TEST_PROFILE=extended python -m pytest tests/module -n 4 -m "extended and not timing" --junitxml=extended.xml
HTTK_TEST_PROFILE=extended python -m pytest tests/module -n 0 -m "extended and timing" --junitxml=extended-timing.xml
python tools/test_durations.py extended.xml --serial extended-timing.xml --limit 60 --budget-minutes 10
```

## Prepare documentation

Run:

```console
make release-docs-build
```

The helper checks the recorded batch, generates portable documentation locks
constrained to its exact module versions, and strictly builds candidate docs
in documentation-dependency order. Candidate inventories come from these
local builds; inventories for unchanged modules come from their exact published
version. Committed external inventories remain in use. Cross-links point to
the final public URLs, for example
`https://docs.httk.org/httk-core/v2.3.4/`, and inventories retain the final
release's project/version headers. No warning suppressions are added.

Successful generated module locks and inventories are copied back without
staging or committing. Fix documentation errors and rerun this command.
Documentation edits under `docs/` and root Markdown/reStructuredText prose
reuse the code result; changes to source, tests, examples, build tools,
workflows, or dependency metadata require a fresh rc0 and code check.

The aggregate site needs the final module commit hashes. Therefore finish in
this order:

1. Review, commit and push the generated module documentation on `develop`
   (on `main` for main-only repositories).
   Leave the rc0 markers at the original code-tested commits. If code must
   change after this, move only the changed modules' rc0 markers to their new
   HEADs and rerun `release-check-all`; the other candidates keep theirs.
2. Run `make release-aggregate-docs-build`. This separate stage prepares and
   strictly checks the aggregate site against the final module commits, then
   updates its lock, ecosystem manifest and
   submodule checkouts without staging or committing them. Its environment
   also installs the batch wheels of candidates the site has no submodule for
   (simulation-code support), which its executable examples run.
3. Review, commit and push the aggregate site's changes on `main`, including
   its gitlinks.

A successful `release-docs-build` reports `modules-ready`; module documentation
is complete. `release-aggregate-docs-build` uses that evidence without rerunning
the module builds or code matrix. Publication requires both stages to pass.
Committing identical verified files does not invalidate the evidence. Changing
module documentation requires `release-docs-build` again; changing only the
aggregate site requires only `release-aggregate-docs-build` again. Changing code
requires another code check. Aggregate retries preserve successful module docs.

This replaces `release-prepare-all`. The existing single-module
`make release-prepare VERSION=vX.Y.Z` remains available for independent
releases but is not part of this batch workflow.

## Tag and publish

After committing and pushing the verified module and aggregate changes, run
two commands per release group:

```console
make release-pypi-ci
make release-merge-tag-and-push-main
```

The first runs in the development environment (it needs `uv`, `make` and
network access) and changes no refs. The second runs only Git from a
standard-library `python3` script; it needs no virtual environment or `uv`,
so it can run outside any sandbox with your signing key and push credentials.

Each `release-merge-tag-and-push-main` invocation publishes one release group: the first group with a member
not yet recorded as published with its final tag on `origin`. The helper
preflights the complete batch before publishing any member. It
requires unchanged code and docs, clean working trees, pushed candidate
branches, consistent aggregate gitlinks, and a fast-forward from each
module's `main` to its verified `develop` commit (or, in main-only
repositories, `main` already at the verified commit). Divergent branches stop
the command; resolve them manually and revalidate if their content changes.
A member this batch already published is checked at its published commit
instead: its signed final tag, locally and on `origin`, must still denote that
commit, while its branches are free to move on, so a fix committed to a released
module does not block the remaining groups. `make release-pypi-ci` checks only
that those tags denote the published commits; the publish stage also verifies
their signatures, so it needs your signing keys.

For candidate modules only, it advances local `main` without switching the
working branch, creates the signed final `vX.Y.Z` tag, and atomically pushes
`main` plus the tag to `origin`. A main-only candidate must have `main`
checked out and equal to `origin/main`; its `main` is neither moved nor
pushed, and only the signed tag at HEAD is pushed. The helper does not
publish GitHub releases or upload packages. Unselected modules, the
metapackage and the aggregate site's release tags are left alone. Those
repositories can be released separately when desired; aggregate preparation
does not choose a new site version.

`make release-pypi-ci` runs the same preflight, finds the same group, and runs
each of its unpublished candidates' GitHub CI legs (as in the rehearsal) once
more on Python 3.12 from a snapshot of the commit to be tagged, now with every
dependency installed from PyPI under the batch's exact version constraints and
no local wheels (`uv pip install --refresh`, so no stale index cache). It
records the result per candidate and commit. If that install fails, usually
the previous group is not on PyPI yet: publish its GitHub releases, wait, and
rerun it; the message names the install log under
`/tmp/httk-release-tests/publish-ci/logs/`. `make release-merge-tag-and-push-main`
refuses a group whose unpublished members lack that evidence at the exact
commit it would tag (for example after a later docs commit): rerun
`make release-pypi-ci` first.

The documentation and publication commands print release groups, for example:

```text
== Group 1
httk-core v2.3.4
== Group 2
httk-atomistic v2.3.4
httk-store v2.3.4
httk-workflow v2.3.4
== Group 3
httk-analyse v2.3.4
httk-serve v2.3.4
```

Create the GitHub releases for the group just published together. Wait until
its packages are available on PyPI and its versioned documentation has deployed,
then run `make release-pypi-ci` and `make release-merge-tag-and-push-main` for
the next group. Once every
group is published the command says so and changes nothing. Runtime docs deployment starts on **published GitHub releases**,
so pushing the batch's final tags does not try to install unpublished siblings.
GitHub's package release gates and strict docs builds remain in place.

Git pushes are atomic per repository, not across repositories. A later failure
can leave earlier members published. The report retains progress; fix the
transport or signing problem and retry the same command. Matching final tags
are reused on retries; conflicting tags are errors. Do not move rc0 markers,
edit verified files, or delete the evidence to work around a publication error.

Browser and live database acceptance remain separate where required. Optional
skips in a module's CI are visible in the logs; a successful batch is not a
claim that unconfigured external services were tested.

## Final check

Before releasing the metapackage, run:

```console
make release-final-check
```

It installs the metapackage from this release checkout with its `codes`
extra, the modules it requires from PyPI, and every one of those modules' `dev`
and `ci` extras from PyPI, into one fresh Python 3.12 environment (no local wheels
or editable module installs). It then runs every module's `make test-all`
from a snapshot of its local `vX.Y.Z` tag for the installed version against
that environment, and prints each installed module as `name==version`.
Modules whose tag has no `test-all` target are skipped with a note. `CI` and
`HTTK_TEST_*` variables are passed through, as are `TEST_TIMEOUT_SECONDS` and
`EXTENDED_TEST_TIMEOUT_SECONDS` to `make test-all`.
`FINAL_CHECK_MODULES="httk-core httk-store"` limits the tests run to those
modules; the extras installed stay the same, so a module's integration tests
see the same siblings' optional dependencies as in a full run. It does not use or change the batch state.

The metapackage's dependency floors should name this batch's versions before
the metapackage is tagged; otherwise the check (and `full-suite.yml`) tests
whatever is newest on PyPI, which the printed versions show.

## Release the metapackage separately

Once its dependencies are published, install the release tools and check the
metapackage:

```console
python -m pip install -e ".[release]"
make release-prepare VERSION=v2.1.3
```

Use its actual `project.version`. This builds an sdist and wheel and runs
strict package-metadata checks. Run `make release-final-check` locally first
(see [Final check](#final-check)). Commit and tag the intended version, push it,
and publish its matching GitHub release. The existing release workflow verifies
the tag/version match and uploads through PyPI Trusted Publishing.

The GitHub release also runs `full-suite.yml`: one job per published module,
each installing the metapackage from the release checkout with its `codes`
extra, the modules from PyPI, and every module's `dev` and `ci` extras, then
running that module's `test-all` (the final check with `FINAL_CHECK_MODULES` set
to that module). Each job first removes world write from the runner's
interpreter, whose tool cache is mode 777, as *httk-workflow*'s daemon refuses
a world-writable trusted command. The metapackage is uploaded to PyPI only when
every job passes. To retry after a flaky or since-fixed failure, open the run
under Actions and choose "Re-run failed jobs"; the upload follows once all jobs
pass. Modules already on PyPI stay published whatever happens to this run.

## One-time setup

1. Create accounts on [PyPI](https://pypi.org) and
   [TestPyPI](https://test.pypi.org), and enable two-factor authentication.
2. In the GitHub repository settings, create environments named `pypi` and
   `testpypi`. Configure a required reviewer for `pypi` (and optionally for
   `testpypi`); restricting the `pypi` environment to tags matching `v*` is
   also recommended.
3. On PyPI, add a pending GitHub Trusted Publisher with these values:

   - PyPI project name: `httk2`
   - Owner: `httk`
   - Repository: `httk2`
   - Workflow: `release.yml`
   - Environment: `pypi`

4. Add the corresponding pending publisher on TestPyPI, using the environment
   `testpypi` instead.

A pending publisher creates the project during its first upload. It does not
reserve the project name before then.

## TestPyPI

Run the **Publish package** workflow manually in GitHub Actions. A manual run
publishes to TestPyPI only. To retry a TestPyPI upload without committing a version bump, pass the
optional `version_suffix` workflow input (e.g. `.post1` or `rc2`); it is
appended to `project.version` for that build only.
When the workflow run has completed (approving the
`testpypi` environment first, if it has a required reviewer), test the artifact
in a fresh environment. Because the metapackage's dependencies live on PyPI,
allow pip to fall back to it for them:

```console
python -m venv /tmp/httk2-test
/tmp/httk2-test/bin/python -m pip install \
  --index-url https://test.pypi.org/simple/ \
  --extra-index-url https://pypi.org/simple/ httk2==2.0.0
/tmp/httk2-test/bin/python -c "import httk.core, httk.atomistic, httk.atomistic.io, httk.analyse.generic, httk.analyse.matsci"
```

Replace `2.0.0` with the version being tested.
