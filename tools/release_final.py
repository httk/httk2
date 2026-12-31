"""Check the published httk distributions as the httk2 metapackage installs them."""

import os
import shutil
import subprocess
from pathlib import Path

from tools.release_batch import (
    Selection,
    _has_target,
    _normalised,
    _purelib,
    _test_all_installed,
    environment,
    git,
    release_root,
    run,
    snapshot,
)


def final_check(metapackage: Path, modules_dir: Path, names: list[str] | None) -> None:
    """Run every module's ``make test-all`` against the PyPI-installed metapackage.

    Installs ``<metapackage>[codes]`` and every installed module's ``dev``/``ci``
    extras from PyPI into one Python 3.12 environment, whichever modules are
    checked, so one module's check sees the same environment alone as in a full
    run. Then runs ``make test-all`` from a snapshot of each checked module's
    ``v<installed version>`` tag (after ``npm ci`` where it has a
    ``package-lock.json``). Stops at the first failure.

    :param metapackage: The httk2 metapackage checkout.
    :param modules_dir: Directory holding the module repositories.
    :param names: Modules to check; every installed ``httk-*`` distribution if
        ``None`` or empty.
    :raises ValueError: If an httk distribution did not come from PyPI, a named
        module is not installed, a release tag is missing locally, or a module
        imports from outside the environment.
    :raises subprocess.CalledProcessError: If a command fails.
    """
    work = release_root() / "final-check"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    logs = work / "logs"
    venv = work / "venv"
    python = str(venv / "bin/python")
    env = environment(venv)
    run(
        ["uv", "venv", "--seed", "--python", "3.12", str(venv)],
        work,
        env,
        logs / "venv.log",
    )
    run(
        ["uv", "pip", "install", "--python", python, f"{metapackage}[codes]"],
        work,
        env,
        logs / "install.log",
    )
    freeze = logs / "freeze.log"
    run(["uv", "pip", "freeze", "--python", python], work, env, freeze)
    installed: dict[str, str] = {}
    for line in freeze.read_text().splitlines():
        requirement, at, url = line.strip().partition(" @ ")
        distribution, _, version = requirement.partition("==")
        name = _normalised(distribution.strip())
        if not name.startswith("httk-"):
            continue
        if at:
            raise ValueError(f"{name}: installed from {url.strip()}, not from PyPI")
        installed[name] = version.strip()
    selected = sorted({_normalised(name) for name in names} if names else installed)
    unknown = [name for name in selected if name not in installed]
    if unknown:
        raise ValueError(f"not installed by {metapackage}[codes]: {', '.join(unknown)}")
    run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            python,
            *(
                f"{name}[dev,ci]=={version}"
                for name, version in sorted(installed.items())
            ),
        ],
        work,
        env,
        logs / "extras.log",
    )
    purelib = _purelib(python, work, env, logs / "purelib.log")
    test_env = env | {
        key: value
        for key, value in os.environ.items()
        if key == "CI" or key.startswith("HTTK_TEST_")
    }
    checked, skipped = [], []
    for name in selected:
        version = installed[name]
        tag = f"v{version}"
        repo = modules_dir / name
        try:
            commit = git(
                repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"
            )
        except (subprocess.CalledProcessError, OSError) as error:
            raise ValueError(
                f"{name}: tag {tag} is not in {repo}; fetch tags (make fetch) or clone it"
            ) from error
        source = snapshot(
            Selection(name, repo, commit, version, False, tag), work / "sources" / name
        )
        if not _has_target(source, "test-all"):
            print(f"{name} {tag}: no test-all target; skipped", flush=True)
            skipped.append(name)
            continue
        if (source / "package-lock.json").is_file():
            run(["npm", "ci"], source, test_env, logs / f"{name}-npm.log")
        _test_all_installed(name, source, python, test_env, purelib, logs / name)
        checked.append(name)
    print(
        "Installed: "
        + ", ".join(
            f"{name}=={version}" for name, version in sorted(installed.items())
        ),
        flush=True,
    )
    print(
        f"Final check passed for {len(checked)} module(s): {', '.join(checked) or '-'}; "
        f"skipped without test-all: {', '.join(skipped) or '-'}",
        flush=True,
    )
