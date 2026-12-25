"""Coordinate code checks, documentation preparation and batch publication."""

import argparse
import subprocess
import sys
from pathlib import Path

from tools import release_batch


def main() -> int:
    """Run one release phase and report a failed gate without publishing further."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".release-batch.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check", help="Check the selected batch without building docs."
    )
    check.add_argument("--modules-dir", type=Path, default=Path("modules"))
    check.add_argument("--modules", nargs="+", required=True)
    check.add_argument(
        "--pythons",
        nargs="+",
        default=list(release_batch.PYTHONS),
        metavar="VERSION",
        help="Code-matrix Python versions to check (default: all).",
    )
    docs = commands.add_parser(
        "docs", help="Prepare strict version-pinned documentation."
    )
    docs.add_argument("--base-url", default="https://docs.httk.org")
    aggregate = commands.add_parser(
        "aggregate-docs", help="Prepare aggregate docs after module commits."
    )
    aggregate.add_argument("--site", type=Path, default=Path("modules/httk.github.io"))
    aggregate.add_argument("--base-url", default="https://docs.httk.org")
    commands.add_parser(
        "pypi-ci",
        help="Run the next release group's CI legs with dependencies from PyPI.",
    )
    publish = commands.add_parser(
        "publish",
        help="Sign and push the next release group (Git only; after pypi-ci).",
    )
    publish.add_argument("--user-name", required=True)
    publish.add_argument("--user-email", required=True)
    final = commands.add_parser(
        "final-check",
        help="Test every module against the PyPI-installed metapackage.",
    )
    final.add_argument("--metapackage", type=Path, default=Path("."))
    final.add_argument("--modules-dir", type=Path, default=Path("modules"))
    final.add_argument(
        "--modules",
        nargs="*",
        metavar="NAME",
        help="Modules to check (default: every installed httk distribution).",
    )
    args = parser.parse_args()
    state_path = args.state.resolve()
    try:
        if args.command == "check":
            # A mistyped version list is refused before the earlier state is touched.
            release_batch.python_lanes(args.pythons)
            # Invalidate before selection too: a moved or malformed tag must not
            # leave the preceding successful batch available for publication.
            release_batch.save_state(state_path, {"schema": 1, "status": "checking"})
            selections = release_batch.select_modules(
                args.modules_dir.resolve(), args.modules
            )
            release_batch.check_batch(selections, state_path, args.pythons)
        elif args.command == "docs":
            from tools.release_docs import build_docs

            build_docs(state_path, args.base_url)
        elif args.command == "aggregate-docs":
            from tools.release_docs import build_aggregate_docs

            build_aggregate_docs(state_path, args.site.resolve(), args.base_url)
        elif args.command == "final-check":
            from tools.release_final import final_check

            final_check(
                args.metapackage.resolve(), args.modules_dir.resolve(), args.modules
            )
        elif args.command == "pypi-ci":
            from tools.release_publish import pypi_ci

            pypi_ci(state_path)
        else:
            from tools.release_publish import publish

            publish(state_path, args.user_name, args.user_email)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Release stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
