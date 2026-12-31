"""Select and verify an isolated, commit-pinned runtime release batch."""

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import unquote, urlparse

PYTHONS = ("3.12", "3.13", "3.14", "3.15")
#: Fixed directory for all release-stage work: snapshots, environments, wheels, logs,
#: docs builds and, as ``tmp``, the ``TMPDIR`` of every command run. Each code check
#: removes it whole (see :func:`release_root`); nothing else is ever removed.
RELEASE_ROOT = Path("/tmp/httk-release-tests")
_RC = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-rc0$")
_STABLE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
# The master test-layout checker every candidate must carry byte-identically.
_CHECKER = Path(__file__).resolve().parent / "check_test_layout.py"
# A project-local extras spec such as ``.[dev,ci]``, quoted or not.
_LOCAL_EXTRAS = re.compile(r"""(?<![^\s'"=])\.\[([^\]]*)\]""")
_MATRIX_EXTRAS = re.compile(r"^\s*extras:\s*\[(.*)\]\s*$", re.MULTILINE)
#: Caller overrides that reach ``make ci``/``make test-all``, which
#: :func:`environment` otherwise strips.
_TEST_LIMITS = (
    "TEST_TIMEOUT_SECONDS",
    "EXTENDED_TEST_TIMEOUT_SECONDS",
    "HTTK_TEST_MAX_RSS_GB",
    "HTTK_TEST_MAX_PSS_GB",
)
#: Prefix of the line a probe command prints its result on.
_PROBE = "HTTK-PROBE-PATH:"


@dataclass(frozen=True)
class Selection:
    """One exact module revision selected for a release batch."""

    name: str
    repo: Path
    commit: str
    version: str
    candidate: bool
    tag: str


def git(repo: Path, *args: str) -> str:
    """Run a checked Git command in *repo* and return its standard output.

    :raises subprocess.CalledProcessError: If Git rejects the command.
    """
    result = subprocess.run(
        ["git", "-C", str(repo), *args], text=True, capture_output=True, check=False
    )
    if result.returncode:
        raise subprocess.CalledProcessError(
            result.returncode, result.args, result.stdout, result.stderr
        )
    return result.stdout.strip()


def _has_ref(repo: Path, ref: str) -> bool:
    """Return whether *ref* resolves in *repo*."""
    return (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _tags(repo: Path) -> dict[str, str]:
    """Map local tag names to their peeled commit IDs."""
    result = {}
    for tag in git(
        repo, "for-each-ref", "--format=%(refname:short)", "refs/tags"
    ).splitlines():
        if tag:
            result[tag] = git(repo, "rev-parse", f"{tag}^{{}}")
    return result


def _project_version(repo: Path, commit: str) -> str:
    """Read the project version from *commit*."""
    try:
        project = tomllib.loads(git(repo, "show", f"{commit}:pyproject.toml"))[
            "project"
        ]
        return str(project["version"])
    except (KeyError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{repo}: {commit} has no usable project.version") from exc


def development_branch(repo: Path) -> str:
    """Return the branch where *repo* receives development commits.

    :param repo: Module repository.
    :return: ``develop`` when a local or ``origin`` ``develop`` branch exists,
        else ``main``.
    """
    if _has_ref(repo, "refs/heads/develop") or _has_ref(
        repo, "refs/remotes/origin/develop"
    ):
        return "develop"
    return "main"


def _candidate(name: str, repo: Path) -> Selection | None:
    """Return the active rc0 selection for *repo*, if there is one."""
    branch = development_branch(repo)
    head = git(repo, "rev-parse", branch) if _has_ref(repo, branch) else None
    tags = _tags(repo)
    candidates = sorted(
        tag for tag, commit in tags.items() if commit == head and _RC.fullmatch(tag)
    )
    if not candidates:
        # An active rc0 elsewhere must not silently fall back to a stable release.
        checked_out = git(repo, "rev-parse", "HEAD")
        stray = sorted(
            tag
            for tag, commit in tags.items()
            if commit == checked_out
            and checked_out != head
            and _RC.fullmatch(tag)
            and tags.get(tag.removesuffix("-rc0")) != checked_out
        )
        if stray:
            raise ValueError(
                f"{name}: {stray[0]} is at the checked-out HEAD but the "
                f"development branch is {branch}"
            )
        # An unfinalised rc0 for the branch's own version means that version is
        # being released. Commits after it that change only documentation (such
        # as the docs stage's own) keep it the candidate, checked at the rc0
        # commit; a code change must not silently fall back to a stable release.
        unfinalised = {
            tag
            for tag in tags
            if _RC.fullmatch(tag) and tag.removesuffix("-rc0") not in tags
        }
        if head is None or not unfinalised:
            return None
        tag = f"v{_project_version(repo, head)}-rc0"
        if tag not in unfinalised:
            return None
        changes = _code_changes(repo, tags[tag], head)
        if changes:
            raise ValueError(
                f"{name}: {tag} is at {tags[tag][:12]}, but {branch} HEAD "
                f"{head[:12]} changes code since then ({', '.join(changes[:3])}"
                f"{', ...' if len(changes) > 3 else ''}); move it there "
                f"(git tag -f {tag} {branch}) to release this version, or delete "
                "it to use the last stable release"
            )
        candidates = [tag]
    if len(candidates) != 1:
        raise ValueError(
            f"{name}: {branch} has multiple rc0 tags: {', '.join(candidates)}"
        )
    tag = candidates[0]
    commit = tags[tag]
    version = _project_version(repo, commit)
    if tag != f"v{version}-rc0":
        raise ValueError(
            f"{name}: {tag} does not match {branch} pyproject.toml version {version}"
        )
    final = f"v{version}"
    if final in tags:
        if tags[final] == head:
            return None  # A finalised rc0 is history, not a new candidate.
        raise ValueError(
            f"{name}: final tag {final} already exists at {tags[final]}, not {branch}"
        )
    if git(repo, "branch", "--show-current") != branch:
        raise ValueError(f"{name}: active {tag} requires {branch} to be checked out")
    dirty = git(
        repo,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignore-submodules=none",
    )
    if dirty:
        raise ValueError(f"{name}: active {tag} requires a clean checkout:\n{dirty}")
    return Selection(name, repo, commit, version, True, tag)


def _stable(name: str, repo: Path) -> Selection:
    """Return the newest first-parent stable release reachable from main."""
    main = "origin/main" if _has_ref(repo, "origin/main") else "main"
    if not _has_ref(repo, main):
        raise ValueError(
            f"{name}: neither origin/main nor main is available for stable fallback"
        )
    tags = _tags(repo)
    by_commit: dict[str, list[str]] = {}
    for tag, commit in tags.items():
        if _STABLE.fullmatch(tag):
            by_commit.setdefault(commit, []).append(tag)
    for commit in git(repo, "rev-list", "--first-parent", main).splitlines():
        choices = by_commit.get(commit, [])
        if not choices:
            continue
        tag = max(
            choices, key=lambda item: tuple(map(int, _STABLE.fullmatch(item).groups()))
        )
        version = _project_version(repo, commit)
        if tag != f"v{version}":
            raise ValueError(
                f"{name}: stable tag {tag} does not match {commit} pyproject.toml version {version}"
            )
        return Selection(name, repo, commit, version, False, tag)
    raise ValueError(
        f"{name}: no stable release (no exact vX.Y.Z tag on first-parent {main}); "
        f"to release it tag vX.Y.Z-rc0 at {development_branch(repo)} HEAD, "
        "or exclude it with HTTK_MODULES=..."
    )


def select_modules(modules_dir: Path, names: list[str]) -> list[Selection]:
    """Select active rc0 candidates or first-parent stable fallbacks.

    :param modules_dir: Directory containing the module repositories.
    :param names: Ordered module directory names.
    :return: Immutable selected module revisions.
    :raises ValueError: If a repository, tag, branch, or version is unsuitable;
        every unselectable repository is listed in one error.
    """
    selections = []
    errors = []
    for name in names:
        repo = (modules_dir / name).resolve()
        if not repo.is_dir() or not (repo / ".git").exists():
            errors.append(f"{name}: repository is missing at {repo}")
            continue
        try:
            selections.append(_candidate(name, repo) or _stable(name, repo))
        except ValueError as error:
            errors.append(str(error))
    if errors:
        raise ValueError("\n".join(errors))
    if not selections:
        raise ValueError("no release modules were requested")
    if not any(selection.candidate for selection in selections):
        raise ValueError(
            "no active rc0 candidates were selected; a release batch has nothing to check"
        )
    return selections


def _git_entries(repo: Path) -> tuple[list[str], dict[str, str]] | None:
    """Return ordinary paths and gitlink commits, or ``None`` outside Git."""
    staged = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--stage", "-z"],
        capture_output=True,
        check=False,
    )
    if staged.returncode:
        return None
    gitlinks: dict[str, str] = {}
    for entry in staged.stdout.decode().split("\0"):
        if entry and entry.startswith("160000 "):
            _, path = entry.split("\t", 1)
            child = repo / path
            if not child.exists() or not (child / ".git").exists():
                raise ValueError(f"{repo}: tracked gitlink {path} is not checked out")
            gitlinks[path] = git(child, "rev-parse", "HEAD")
    listed = (
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .split("\0")
    )
    return sorted({path for path in listed if path and path not in gitlinks}), gitlinks


def _include(path: str, code_only: bool) -> bool:
    """Return whether a relative path belongs in this fingerprint scope."""
    if not code_only:
        return True
    parts = Path(path).parts
    return not (
        parts[0] == "docs" or len(parts) == 1 and Path(path).suffix in {".md", ".rst"}
    )


def fingerprint(repo: Path, code_only: bool = False) -> str:
    """Hash tracked/nonignored files, modes, symlinks, and checked-out gitlinks.

    :param repo: Working tree or exported source directory.
    :param code_only: Exclude ``docs/**`` and root Markdown/reStructuredText prose.
    :return: A stable SHA-256 manifest digest.
    """
    entries = _git_entries(repo)
    if entries is None:
        paths = sorted(
            str(path.relative_to(repo))
            for path in repo.rglob("*")
            if (path.is_file() or path.is_symlink())
            and ".git" not in path.relative_to(repo).parts
        )
        gitlinks: dict[str, str] = {}
    else:
        paths, gitlinks = entries
    manifest: dict[str, object] = {}
    for name, commit in gitlinks.items():
        if _include(name, code_only):
            manifest[name] = {"gitlink": commit}
    for name in paths:
        if not _include(name, code_only):
            continue
        path = repo / name
        if not (path.is_file() or path.is_symlink()):
            continue
        if path.is_symlink():
            manifest[name] = {"symlink": os.readlink(path)}
        else:
            manifest[name] = {
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "executable": bool(path.stat().st_mode & 0o111),
            }
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _source_paths(source: Path) -> list[str]:
    """List regular files and symlinks in an exported source snapshot."""
    return sorted(
        str(path.relative_to(source))
        for path in source.rglob("*")
        if path.is_file() or path.is_symlink()
    )


def _manifest(source: Path, paths: list[str]) -> dict[str, object]:
    """Describe snapshot files precisely enough to detect gate mutations."""
    manifest: dict[str, object] = {}
    for name in paths:
        path = source / name
        if path.is_symlink():
            manifest[name] = {"symlink": os.readlink(path)}
        elif path.is_file():
            manifest[name] = {
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "executable": bool(path.stat().st_mode & 0o111),
            }
    return manifest


def _assert_source_unchanged(
    repo: Path, source: Path, original: dict[str, object]
) -> None:
    """Reject gate changes except source additions ignored by the original repository."""
    if _manifest(source, list(original)) != original:
        raise ValueError(f"{repo}: a gate changed exported source files")
    added = sorted(set(_source_paths(source)).difference(original))
    if not added:
        return
    ignored = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "--no-index", "-z", "--stdin"],
        input="\0".join(added) + "\0",
        text=True,
        capture_output=True,
        check=False,
    )
    if ignored.returncode not in (0, 1):
        raise ValueError(
            f"{repo}: could not classify generated source files: {ignored.stderr}"
        )
    unexpected = sorted(set(added).difference(ignored.stdout.split("\0")))
    if unexpected:
        raise ValueError(f"{repo}: a gate added source files: {', '.join(unexpected)}")


def release_root(*, fresh: bool = False) -> Path:
    """Return :data:`RELEASE_ROOT`, created if missing with its ``tmp`` directory.

    With *fresh*, an existing :data:`RELEASE_ROOT` is first removed whole, but only
    when it is a real directory (not a symlink) that this user owns; anything else
    is refused and left alone. Only this fixed path is ever removed.

    :param fresh: Remove the previous run's directory first.
    :return: :data:`RELEASE_ROOT`.
    :raises ValueError: If :data:`RELEASE_ROOT` is not this user's own directory.
    """
    try:
        info = RELEASE_ROOT.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (
        not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
    ):
        raise ValueError(
            f"{RELEASE_ROOT} is not a directory owned by this user; remove it by hand"
        )
    if info is not None and fresh:
        shutil.rmtree(RELEASE_ROOT)  # refuses a symlink; never follows one inside
        info = None
    if info is None:
        RELEASE_ROOT.mkdir(mode=0o700)
    (RELEASE_ROOT / "tmp").mkdir(exist_ok=True)
    return RELEASE_ROOT


def environment(venv: Path) -> dict[str, str]:
    """Return a scrubbed command environment rooted at *venv*.

    Its ``TMPDIR`` is :data:`RELEASE_ROOT`'s ``tmp``, so the temporary files of the
    commands (pytest's among them) are removed with it.
    """
    excluded = {
        "VIRTUAL_ENV",
        "MAKEFLAGS",
        "MFLAGS",
        "MAKELEVEL",
        "MAKEFILES",
        "GNUMAKEFLAGS",
        "MYPYPATH",
        "NODE_OPTIONS",
        "PYTHON",
        "NODE",
        "NPM",
        "DIST_DIR",
        "DOCS_BASE_URL",
        "MEMGUARD",
        "TEST_TIMEOUT_SECONDS",
        "EXTENDED_TEST_TIMEOUT_SECONDS",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in excluded
        and not key.startswith(("PYTHON", "PYTEST", "PIP_", "UV_", "HTTK_", "CONDA_"))
    }
    paths = []
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        path = Path(entry)
        if path.is_absolute() and not (path.resolve().parent / "pyvenv.cfg").is_file():
            paths.append(entry)
    env.update(
        PATH=os.pathsep.join([str(venv / "bin"), *paths]),
        PYTHONNOUSERSITE="1",
        PIP_CONFIG_FILE=os.devnull,
        UV_CONFIG_FILE=os.devnull,
        VIRTUAL_ENV=str(venv),
        TMPDIR=str(RELEASE_ROOT / "tmp"),
    )
    return env


def _refresh(selections: list[Selection]) -> list[str]:
    """Return ``uv`` flags that revalidate each batch distribution in its cache.

    uv's shared cache keys a wheel by name, version and file name, so a wheel
    rebuilt at the same path after a code change otherwise installs as the
    earlier batch's build.
    """
    return [flag for item in selections for flag in ("--refresh-package", item.name)]


def run(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> None:
    """Run *command*, retaining output in *log* and raising on failure.

    :raises subprocess.CalledProcessError: If the command fails.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    print(f"Running {shlex.join(command)}\n  log: {log}", flush=True)
    with log.open("w") as output:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if result.returncode:
        print(
            "\n".join(log.read_text(errors="replace").splitlines()[-30:]),
            file=sys.stderr,
        )
        raise subprocess.CalledProcessError(result.returncode, command)


def snapshot(selection: Selection, destination: Path) -> Path:
    """Export *selection*'s exact commit into a new *destination* directory."""
    if git(selection.repo, "rev-parse", selection.commit) != selection.commit:
        raise ValueError(
            f"{selection.name}: selected commit {selection.commit} no longer resolves"
        )
    tree = git(selection.repo, "ls-tree", "-rz", selection.commit).split("\0")
    if any(entry.startswith("160000 ") for entry in tree):
        raise ValueError(f"{selection.name}: snapshots with gitlinks are unsupported")
    destination.mkdir(parents=True, exist_ok=False)
    archive = destination.with_suffix(".tar")
    try:
        with archive.open("wb") as output:
            subprocess.run(
                ["git", "-C", str(selection.repo), "archive", selection.commit],
                stdout=output,
                check=True,
            )
        with tarfile.open(archive) as exported:
            exported.extractall(destination, filter="data")
    finally:
        archive.unlink(missing_ok=True)
    # Git archive honours export-ignore/export-subst. Neither may silently
    # alter the exact source revision that the batch report claims to test.
    algorithm = git(selection.repo, "rev-parse", "--show-object-format")
    for entry in filter(None, tree):
        metadata, name = entry.split("\t", 1)
        mode, _kind, expected = metadata.split()
        path = destination / name
        if not path.is_file() and not path.is_symlink():
            raise ValueError(f"{selection.name}: archive omitted tracked file {name}")
        data = (
            os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        )
        digest = hashlib.new(
            algorithm, f"blob {len(data)}\0".encode() + data
        ).hexdigest()
        actual_mode = (
            "120000"
            if path.is_symlink()
            else "100755"
            if path.stat().st_mode & 0o111
            else "100644"
        )
        if digest != expected or actual_mode != mode:
            raise ValueError(f"{selection.name}: archive changed tracked file {name}")
    return destination


def save_state(path: Path, state: dict[str, object]) -> None:
    """Atomically write JSON release state to *path*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def load_state(path: Path) -> dict[str, object]:
    """Load and minimally validate JSON release state from *path*."""
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not load batch state {path}: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema") != 1:
        raise ValueError(f"{path}: expected batch state schema 1")
    return state


def _record(selection: Selection, code_fingerprint: str) -> dict[str, object]:
    """Serialize a selection in the state schema."""
    result = asdict(selection)
    result["repo"] = str(selection.repo)
    result["code_fingerprint"] = code_fingerprint
    return result


def _extras(source: Path, wanted: tuple[str, ...] = ("dev", "ci", "default")) -> str:
    """Return those of the *wanted* extras that a source declares, comma-joined."""
    extras = tomllib.loads((source / "pyproject.toml").read_text())["project"].get(
        "optional-dependencies", {}
    )
    return ",".join(item for item in wanted if item in extras)


def _has_target(source: Path, target: str) -> bool:
    """Return whether the source's ``Makefile`` defines *target*."""
    makefile = source / "Makefile"
    return makefile.is_file() and bool(
        re.search(rf"^{re.escape(target)}\s*:(?!=)", makefile.read_text(), re.MULTILINE)
    )


def limit_overrides() -> dict[str, str]:
    """Return the caller's timeout and memory-guard overrides that are set."""
    return {key: os.environ[key] for key in _TEST_LIMITS if key in os.environ}


def _check_checker(selections: list[Selection], sources: dict[str, Path]) -> None:
    """Require every candidate snapshot to carry this repository's test-layout checker.

    :raises ValueError: If a candidate's copy is missing or differs.
    """
    master = _CHECKER.read_bytes()
    for selection in selections:
        copy = sources[selection.name] / "tools/check_test_layout.py"
        if selection.candidate and (not copy.is_file() or copy.read_bytes() != master):
            raise ValueError(
                f"{selection.name}: tools/check_test_layout.py is missing or differs "
                "from httk2's copy; copy httk2/tools/check_test_layout.py into the repository"
            )


def _check_targets(selections: list[Selection], sources: dict[str, Path]) -> None:
    """Require every candidate snapshot's ``Makefile`` to define ``ci-all`` and ``test-all``.

    :raises ValueError: If a candidate lacks either target.
    """
    for selection in selections:
        missing = [
            target
            for target in ("ci-all", "test-all")
            if selection.candidate and not _has_target(sources[selection.name], target)
        ]
        if missing:
            raise ValueError(
                f"{selection.name}: candidate Makefile has no {' or '.join(missing)} "
                "target; split its tests into tests/module and tests/integration and "
                "add the uniform targets (see httk2/RELEASING.md)"
            )


def ci_legs(source: Path) -> list[str]:
    """Return the distinct extras sets the repository's GitHub CI installs.

    Install lines (``pip install`` with a project-local ``.[...]`` spec) are read
    from ``.github/workflows/ci.yaml``, else ``ci.yml``, else ``release.yml``; a
    ``${{ matrix.extras }}`` spec expands to the file's ``extras: [...]`` matrix.

    :param source: Repository or snapshot root.
    :return: Each extras set once, comma-joined in written order, in first-seen order.
    :raises ValueError: If no install line is found, or a matrix spec has no matrix.
    """
    workflows = source / ".github/workflows"
    path = next(
        (
            workflows / name
            for name in ("ci.yaml", "ci.yml")
            if (workflows / name).is_file()
        ),
        workflows / "release.yml",
    )
    text = path.read_text() if path.is_file() else ""
    specs = [
        match.group(1)
        for line in text.splitlines()
        if "pip install" in line
        for match in _LOCAL_EXTRAS.finditer(line)
    ]
    if not specs:
        raise ValueError(f"{source.name}: no CI install line found in {path}")
    legs: dict[frozenset[str], str] = {}
    for spec in specs:
        if re.fullmatch(r"\$\{\{\s*matrix\.extras\s*\}\}", spec.strip()):
            matrix = _MATRIX_EXTRAS.search(text)
            if matrix is None:
                raise ValueError(
                    f"{source.name}: {path} uses matrix.extras without an extras matrix"
                )
            values = [
                "".join(groups)
                for groups in re.findall(
                    r"""'([^']*)'|"([^"]*)"|([^,'"\s][^,]*)""", matrix.group(1)
                )
            ]
        else:
            values = [spec]
        for value in values:
            names = [name.strip() for name in value.split(",") if name.strip()]
            legs.setdefault(frozenset(names), ",".join(dict.fromkeys(names)))
    return list(legs.values())


def _normalised(name: str) -> str:
    """Return a distribution name in PEP 503 normal form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _assert_from_wheels(
    selections: list[Selection],
    freeze: Path,
    wheels: Path,
    label: str,
    skip: str = "",
    required: bool = False,
) -> None:
    """Require every batch candidate in a ``uv pip freeze`` log to be a batch wheel.

    ``uv pip freeze`` names a wheel resolved through ``--find-links`` as plain
    ``name==version``, and only a wheel installed by path as ``name @ file://...``.
    Both are accepted when the batch wheel directory holds that exact wheel.

    :param selections: The whole batch; stable members may resolve either way.
    :param freeze: Log holding the freeze output.
    :param wheels: The batch wheel directory.
    :param label: Error-message prefix.
    :param skip: Distribution under test, installed from its source.
    :param required: Also require every candidate (other than *skip*) to be present.
    :raises ValueError: If a candidate resolved elsewhere or is missing when required.
    """
    candidates = {
        _normalised(selection.name): selection
        for selection in selections
        if selection.candidate and _normalised(selection.name) != _normalised(skip)
    }
    seen = set()
    for line in freeze.read_text().splitlines():
        name, at, url = line.strip().partition(" @ ")
        distribution, pinned, version = name.partition("==")
        member = _normalised(distribution.strip())
        selection = candidates.get(member)
        if selection is None:
            continue
        location = Path(unquote(urlparse(url.strip()).path))
        prefix = f"{selection.name.replace('-', '_')}-{selection.version}-"
        # ponytail: an rc candidate's version is unpublished (its final tag would
        # deselect it), so name==version can only be the batch wheel; compare
        # installed RECORD hashes if that assumption ever stops holding.
        if not (
            at
            and url.strip().startswith("file://")
            and location.suffix == ".whl"
            and location.parent.resolve() == wheels.resolve()
            or pinned
            and version.strip() == selection.version
            and any(wheels.glob(f"{prefix}*.whl"))
        ):
            raise ValueError(
                f"{label}: {selection.name} did not resolve from the batch wheels"
            )
        seen.add(member)
    missing = sorted(set(candidates) - seen) if required else []
    if missing:
        raise ValueError(
            f"{label}: {candidates[missing[0]].name} did not resolve from the batch wheels"
        )


def _rehearse_ci(
    selections: list[Selection],
    work: Path,
    sources: dict[str, Path],
    constraints: Path,
    wheels: Path,
) -> None:
    """Reproduce each candidate's own GitHub CI legs against the batch wheels.

    Each leg gets a Python 3.12 environment from the candidate's source alone, its
    httk siblings resolved from *wheels* as if published, and runs ``make ci``.

    :raises ValueError: If a candidate sibling did not resolve from the wheels.
    :raises subprocess.CalledProcessError: If a command fails.
    """
    logs = work / "logs/rehearsal"
    for selection in selections:
        if not selection.candidate:
            continue  # this release does not re-run a stable module's own CI
        source = sources[selection.name]
        for number, leg in enumerate(ci_legs(source), 1):
            stem = f"{selection.name}-{number}"
            venv = work / f"venvs/rehearsal-{stem}"
            python = str(venv / "bin/python")
            env = environment(venv)
            run(
                ["uv", "venv", "--seed", "--python", "3.12", str(venv)],
                work,
                env,
                logs / f"{stem}-venv.log",
            )
            run(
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
                    *_refresh(selections),
                    "-e",
                    f"{source}[{leg}]",
                ],
                work,
                env,
                logs / f"{stem}-install.log",
            )
            freeze = logs / f"{stem}-freeze.log"
            run(["uv", "pip", "freeze", "--python", python], work, env, freeze)
            _assert_from_wheels(
                selections,
                freeze,
                wheels,
                f"{selection.name} leg {leg}",
                selection.name,
            )
            run(
                ["make", "ci", f"PYTHON={python}"],
                source,
                {**env, "CI": "true", **limit_overrides()},
                logs / f"{stem}-ci.log",
            )
            shutil.rmtree(venv)


def _import_root(source: Path) -> str:
    """Return the first documented regular-package import root, else one by name.

    A PEP 420 namespace root such as ``httk.codes`` has no ``__file__`` to locate.
    """
    for root in _imports(source):
        if (source / "src" / root.replace(".", "/") / "__init__.py").is_file():
            return root
    name = tomllib.loads((source / "pyproject.toml").read_text())["project"]["name"]
    if name.startswith("httk-workflow-"):
        return "httk.codes." + name.removeprefix("httk-workflow-").replace("-", "_")
    return "httk." + name.removeprefix("httk-").replace("-", "_")


def _probed(log: Path) -> str:
    """Return the value a probe printed after :data:`_PROBE` in a command log.

    :raises ValueError: If the log holds no probe line.
    """
    for line in reversed(log.read_text().splitlines()):
        if line.startswith(_PROBE):
            return line.removeprefix(_PROBE).strip()
    raise ValueError(f"no {_PROBE} line in {log}")


def _purelib(python: str, cwd: Path, env: dict[str, str], log: Path) -> Path:
    """Return the ``purelib`` (site-packages) directory of *python*."""
    run(
        [
            python,
            "-c",
            f"import sysconfig; print('{_PROBE}' + sysconfig.get_paths()['purelib'])",
        ],
        cwd,
        env,
        log,
    )
    return Path(_probed(log))


def _test_all_installed(
    name: str, source: Path, python: str, env: dict[str, str], purelib: Path, stem: Path
) -> None:
    """Run *source*'s ``make test-all`` against its installed, non-editable package.

    :param name: Module name for messages.
    :param source: Snapshot whose tests run.
    :param python: Interpreter of the environment holding the installed module.
    :param env: Command environment; :func:`limit_overrides` are added for ``make``.
    :param purelib: The environment's site-packages directory.
    :param stem: Log path prefix; ``-import.log`` and ``-test-all.log`` are appended.
    :raises ValueError: If the module imports from outside *purelib*.
    :raises subprocess.CalledProcessError: If a command fails.
    """
    root = _import_root(source)
    imported_log = Path(f"{stem}-import.log")
    run(
        [python, "-c", f"import {root}; print('{_PROBE}' + {root}.__file__)"],
        source,
        env,
        imported_log,
    )
    imported = _probed(imported_log)
    if not Path(imported).is_relative_to(purelib):
        raise ValueError(
            f"{name}: {root} imports from {imported}, not from the environment's "
            f"{purelib}"
        )
    run(
        ["make", "test-all", "TEST_PYTHONPATH=", f"PYTHON={python}"],
        source,
        env | limit_overrides(),
        Path(f"{stem}-test-all.log"),
    )


def _rehearse_final(
    selections: list[Selection],
    work: Path,
    sources: dict[str, Path],
    constraints: Path,
    wheels: Path,
) -> None:
    """Run every module's ``make test-all`` against non-editable batch wheel installs.

    Selections without ``test-all`` (stable releases only: :func:`_check_targets`
    refuses such candidates) are skipped with a note.

    :raises ValueError: If a candidate did not resolve from the wheels, or a module
        imports from outside the rehearsal environment.
    :raises subprocess.CalledProcessError: If a command fails.
    """
    logs = work / "logs/rehearsal"
    venv = work / "venvs/rehearsal-final"
    python = str(venv / "bin/python")
    env = environment(venv)
    run(
        ["uv", "venv", "--seed", "--python", "3.12", str(venv)],
        work,
        env,
        logs / "final-venv.log",
    )
    requirements = []
    for selection in selections:
        source = sources[selection.name]
        name = tomllib.loads((source / "pyproject.toml").read_text())["project"]["name"]
        extra = _extras(source, ("dev", "ci"))
        requirements.append(f"{name}[{extra}]" if extra else name)
    run(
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
            *_refresh(selections),
            *requirements,
        ],
        work,
        env,
        logs / "final-install.log",
    )
    freeze = logs / "final-freeze.log"
    run(["uv", "pip", "freeze", "--python", python], work, env, freeze)
    _assert_from_wheels(selections, freeze, wheels, "final rehearsal", required=True)
    purelib = _purelib(python, work, env, logs / "final-purelib.log")
    for selection in selections:
        source = sources[selection.name]
        if not _has_target(source, "test-all"):
            print(
                f"{selection.name}: no test-all target at {selection.tag}; "
                "not part of the final rehearsal",
                flush=True,
            )
            continue
        _test_all_installed(
            selection.name,
            source,
            python,
            env,
            purelib,
            logs / f"final-{selection.name}",
        )
    shutil.rmtree(venv)


def _constraint_lines(selections: list[Selection]) -> str:
    """Build exact candidate constraints for one complete resolver invocation."""
    return "".join(
        f"{selection.name.replace('_', '-')}=={selection.version}\n"
        for selection in selections
    )


def _imports(source: Path) -> list[str]:
    """Read the public import roots declared for versioned documentation."""
    config_path = source / "docs/versioning.toml"
    if not config_path.is_file():
        return []
    try:
        roots = tomllib.loads(config_path.read_text())["site"]["import-roots"]
    except (KeyError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(
            f"{source}: invalid docs/versioning.toml import-roots"
        ) from exc
    if not isinstance(roots, list) or not all(
        isinstance(root, str) and root for root in roots
    ):
        raise ValueError(f"{source}: docs/versioning.toml has invalid import-roots")
    return [root.replace("/", ".") for root in roots]


def _wheel_gate(
    selections: list[Selection], work: Path, sources: dict[str, Path], constraints: Path
) -> Path:
    """Build and check distributions once on Python 3.12, then smoke-import wheels."""
    wheels = work / "wheels"
    wheels.mkdir()
    batch_wheels = []
    venv = work / "venvs/3.12"  # the lane's own was removed once it passed
    env = environment(venv)
    run(
        ["uv", "venv", "--seed", "--python", "3.12", str(venv)],
        work,
        env,
        work / "logs/3.12/build-venv.log",
    )
    run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(venv / "bin/python"),
            "--constraint",
            str(constraints),
            "build",
            "twine",
        ],
        work,
        env,
        work / "logs/3.12/build-tools.log",
    )
    for selection in selections:
        source = sources[selection.name]
        run(
            [str(venv / "bin/python"), "-m", "build", "--outdir", str(wheels)],
            source,
            env,
            work / f"logs/3.12/{selection.name}-build.log",
        )
        artifacts = sorted(
            str(path)
            for path in wheels.glob(
                f"{selection.name.replace('-', '_')}-{selection.version}*"
            )
        )
        run(
            [str(venv / "bin/python"), "-m", "twine", "check", "--strict", *artifacts],
            work,
            env,
            work / f"logs/3.12/{selection.name}-twine.log",
        )
        batch_wheels.extend(
            sorted(
                wheels.glob(
                    f"{selection.name.replace('-', '_')}-{selection.version}*.whl"
                )
            )
        )
    if len(batch_wheels) != len(selections):
        raise ValueError(
            "wheel build did not produce exactly one wheel per selected module"
        )
    smoke = work / "venvs/wheels"
    run(
        ["uv", "venv", "--seed", "--python", "3.12", str(smoke)],
        work,
        environment(smoke),
        work / "logs/wheels-venv.log",
    )
    smoke_env = environment(smoke)
    run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(smoke / "bin/python"),
            "--constraint",
            str(constraints),
            *_refresh(selections),
            *map(str, batch_wheels),
        ],
        work,
        smoke_env,
        work / "logs/wheels-install.log",
    )
    run(
        ["uv", "pip", "check", "--python", str(smoke / "bin/python")],
        work,
        smoke_env,
        work / "logs/wheels-check.log",
    )
    imports = sorted({root for source in sources.values() for root in _imports(source)})
    if imports:
        run(
            [
                str(smoke / "bin/python"),
                "-c",
                "; ".join(f"import {root}" for root in imports),
            ],
            work,
            smoke_env,
            work / "logs/wheels-imports.log",
        )
    return wheels


def python_lanes(requested: Iterable[str] = PYTHONS) -> tuple[str, ...]:
    """Return the code-matrix Python versions to check, in matrix order.

    A non-empty subset of :data:`PYTHONS` narrows a rerun. The wheel gate builds on
    Python 3.12 whether or not its lane runs.

    :param requested: The versions to check; all of :data:`PYTHONS` by default.
    :return: The requested versions, each once, in :data:`PYTHONS` order.
    :raises ValueError: If a version is outside the matrix or none is named.
    """
    chosen = set(requested)
    unknown = sorted(chosen - set(PYTHONS))
    if unknown:
        raise ValueError(
            f"Python {', '.join(unknown)} is not in the code matrix ({', '.join(PYTHONS)})"
        )
    if not chosen:
        raise ValueError("name at least one code-matrix Python version")
    return tuple(version for version in PYTHONS if version in chosen)


def check_batch(
    selections: list[Selection], state_path: Path, pythons: Iterable[str] = PYTHONS
) -> dict[str, object]:
    """Snapshot and run all code gates for an exact batch, retaining evidence.

    :param selections: Selected, immutable revisions.
    :param state_path: Ignored local JSON state to create or replace.
    :param pythons: The code-matrix Python versions to run (see :func:`python_lanes`);
        the state records them.
    :return: The successful state dictionary.
    """
    lanes = python_lanes(pythons)
    if lanes != PYTHONS:
        print(
            f"Checking Python {', '.join(lanes)} only, of the full matrix {', '.join(PYTHONS)}",
            flush=True,
        )
    old: dict[str, object] = {}
    if state_path.exists():
        old = load_state(state_path)
        if old.get("status") == "code-passed":
            old["status"] = "invalidated"
            old.pop("docs", None)
            save_state(state_path, old)
    work = release_root(fresh=True) / "check"
    work.mkdir()
    state: dict[str, object] = {
        "schema": 1,
        "status": "failed",
        "work": str(work),
        "selections": [],
        "pythons": list(lanes),
    }
    save_state(state_path, state)
    try:
        sources = {
            selection.name: snapshot(selection, work / "sources" / selection.name)
            for selection in selections
        }
        originals = {
            name: _manifest(source, _source_paths(source))
            for name, source in sources.items()
        }
        _check_checker(selections, sources)
        _check_targets(selections, sources)
        records = [
            _record(selection, fingerprint(sources[selection.name], code_only=True))
            for selection in selections
        ]
        state["selections"] = records
        constraints = work / "constraints.txt"
        constraints.write_text(_constraint_lines(selections))
        for selection in selections:
            source = sources[selection.name]
            if (source / "package-lock.json").is_file():
                run(
                    ["npm", "ci"],
                    source,
                    environment(work / "venvs/3.12"),
                    work / f"logs/npm-{selection.name}.log",
                )
        for version in lanes:
            venv = work / "venvs" / version
            env = environment(venv)
            run(
                ["uv", "venv", "--seed", "--python", version, str(venv)],
                work,
                env,
                work / f"logs/{version}-venv.log",
            )
            requirements = []
            for selection in selections:
                extra = _extras(sources[selection.name])
                requirement = str(sources[selection.name]) + (
                    f"[{extra}]" if extra else ""
                )
                requirements.extend(["-e", requirement])
            run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(venv / "bin/python"),
                    "--constraint",
                    str(constraints),
                    *requirements,
                ],
                work,
                env,
                work / f"logs/{version}-install.log",
            )
            run(
                ["uv", "pip", "check", "--python", str(venv / "bin/python")],
                work,
                env,
                work / f"logs/{version}-check.log",
            )
            run(
                ["uv", "pip", "freeze", "--python", str(venv / "bin/python")],
                work,
                env,
                work / f"logs/{version}-freeze.log",
            )
            for selection in selections:
                # Candidates run their whole gate (ci-all, see _check_targets). A
                # stable release's code is published and cannot change, so only
                # its tests can tell anything about this batch: its lint and
                # type checks would fail on new third-party stubs it cannot adopt.
                if selection.candidate:
                    target = "ci-all"
                elif _has_target(sources[selection.name], "test-all"):
                    target = "test-all"
                else:
                    target = "test"
                run(
                    ["make", target, f"PYTHON={venv / 'bin/python'}"],
                    sources[selection.name],
                    env,
                    work / f"logs/{version}-{selection.name}-ci.log",
                )
            shutil.rmtree(venv)  # passed: only its logs are evidence
        wheels = _wheel_gate(selections, work, sources, constraints)
        state["wheels"] = str(wheels)
        _rehearse_ci(selections, work, sources, constraints, wheels)
        _rehearse_final(selections, work, sources, constraints, wheels)
        shutil.rmtree(work / "venvs")  # the docs stages need only the wheels
        for selection in selections:
            _assert_source_unchanged(
                selection.repo, sources[selection.name], originals[selection.name]
            )
        state["status"] = "code-passed"
        state["rehearsal"] = "passed"
        save_state(state_path, state)
        return state
    except BaseException:
        save_state(state_path, state)
        raise


def _selection(record: object) -> tuple[Selection, str]:
    """Parse one persisted state selection and fingerprint."""
    if not isinstance(record, dict):
        raise TypeError("batch state has an invalid selection")
    needed = {
        "name",
        "repo",
        "commit",
        "version",
        "candidate",
        "tag",
        "code_fingerprint",
    }
    strings = {"name", "repo", "commit", "version", "tag", "code_fingerprint"}
    if (
        set(record) != needed
        or not all(isinstance(record[key], str) for key in strings)
        or not isinstance(record["candidate"], bool)
    ):
        raise ValueError("batch state selection schema is invalid")
    return Selection(
        record["name"],
        Path(record["repo"]),
        record["commit"],
        record["version"],
        record["candidate"],
        record["tag"],
    ), record["code_fingerprint"]


def _code_changes(repo: Path, older: str, newer: str) -> list[str]:
    """Return the paths outside documentation and prose that *newer* changes since *older*.

    :param repo: Repository holding both commits.
    :param older: Commit expected to be an ancestor of *newer*.
    :param newer: Later commit.
    :return: Changed code paths, or ``["(not a descendant)"]`` when *older* is not an ancestor.
    """
    if not _is_ancestor(repo, older, newer):
        return ["(not a descendant)"]
    changed = git(repo, "diff", "--name-only", "-z", "--no-renames", older, newer)
    return [
        path for path in changed.split("\0") if path and _include(path, code_only=True)
    ]


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    """Return whether *older* is an ancestor of *newer*."""
    return (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer],
            check=False,
        ).returncode
        == 0
    )


def published_commit(state: dict[str, object], selection: Selection) -> str | None:
    """Return the commit a candidate was published at, once this batch tagged it.

    A published candidate's evidence is its final tag, so its branch may move on.

    :param state: Batch state, with the publish stage's ``publication`` records.
    :param selection: A selected module.
    :return: The recorded commit, if the batch published *selection* and its local
        final tag still denotes that commit; otherwise ``None``.
    """
    records = state.get("publication")
    record = records.get(selection.name) if isinstance(records, dict) else None
    if not selection.candidate or not isinstance(record, dict):
        return None
    tag, commit = f"v{selection.version}", record.get("commit")
    if record.get("tag") != tag or not isinstance(commit, str):
        return None
    return commit if _tags(selection.repo).get(tag) == commit else None


def verify_code(state: dict[str, object]) -> list[Selection]:
    """Revalidate code evidence, allowing only documentation/prose candidate changes.

    A candidate this batch already published is checked at its published commit.

    :param state: Previously loaded schema-1 batch state.
    :return: The revalidated selected revisions.
    :raises ValueError: If tags, ancestry, or code inputs drifted.
    """
    if state.get("schema") != 1 or state.get("status") != "code-passed":
        raise ValueError("batch code evidence is not successful schema-1 state")
    if state.get("rehearsal") != "passed":
        raise ValueError(
            "batch code evidence has no passed rehearsal; rerun make release-check-all"
        )
    records = state.get("selections")
    if not isinstance(records, list) or not records:
        raise ValueError("batch code evidence has no selections")
    selections = []
    for record in records:
        selection, expected = _selection(record)
        if not selection.repo.is_dir():
            raise ValueError(
                f"{selection.name}: repository disappeared: {selection.repo}"
            )
        if _tags(selection.repo).get(selection.tag) != selection.commit:
            raise ValueError(
                f"{selection.name}: tag {selection.tag} moved or disappeared"
            )
        expected_tag = (
            f"v{selection.version}-rc0"
            if selection.candidate
            else f"v{selection.version}"
        )
        if selection.tag != expected_tag:
            raise ValueError(f"{selection.name}: persisted tag/version mismatch")
        published = published_commit(state, selection)
        if published is not None and not _is_ancestor(
            selection.repo, selection.commit, published
        ):
            raise ValueError(
                f"{selection.name}: published v{selection.version} does not descend "
                f"from {selection.tag}"
            )
        if selection.candidate and published is None:
            branch = development_branch(selection.repo)
            if not _has_ref(selection.repo, branch) or not _is_ancestor(
                selection.repo, selection.commit, branch
            ):
                raise ValueError(
                    f"{selection.name}: {branch} no longer descends from {selection.tag}"
                )
            actual = fingerprint(selection.repo, code_only=True)
        else:
            at = replace(selection, commit=published or selection.commit)
            temporary = Path(tempfile.mkdtemp(prefix="verify-", dir=release_root()))
            try:
                actual = fingerprint(snapshot(at, temporary / "source"), code_only=True)
            finally:
                shutil.rmtree(temporary)
        if actual != expected:
            raise ValueError(
                f"{selection.name}: code inputs changed since the batch check"
            )
        selections.append(selection)
    return selections
