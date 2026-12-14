"""Summarise pytest junit XML against the *httk₂* test time budget.

Budget, per module repository, measured with ``-n 4``: the normal profile (``make test``) takes at
most 10 minutes, the extended profile adds at most 10 more, no single normal test runs longer than
30 s and no single extended test longer than 60 s.

Produce the input with the normal profile::

    python -m pytest tests/module -n 4 -m "not extended and not timing" --junitxml=normal.xml
    python -m pytest tests/module -n 0 -m "timing and not extended" --junitxml=normal-timing.xml

(pass the serial timing pass as ``--serial normal-timing.xml``: it counts in full; skip it if the module has no timing tests)
and, for the extended increment of a marker-based suite::

    HTTK_TEST_PROFILE=extended python -m pytest tests/module -n 4 -m "extended and not timing" --junitxml=extended.xml
    HTTK_TEST_PROFILE=extended python -m pytest tests/module -n 0 -m "extended and timing" --junitxml=extended-timing.xml

Usage::

    python tools/test_durations.py JUNIT.xml [JUNIT.xml ...] [--workers N] [--limit SECONDS]
        [--top K] [--budget-minutes M] [--serial JUNIT ...]

Exit status: 0; 1 when a test exceeds ``--limit`` or the wall-time estimate exceeds
``--budget-minutes``; 2 when a file is missing or is not junit XML.
"""

import argparse
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

type Row = tuple[str, str, float]


def _file_of(classname: str) -> str:
    """Return the test module of a junit ``classname`` (the last ``test_*`` component)."""
    parts = classname.split(".")
    return next((p for p in reversed(parts) if p.startswith("test_")), parts[-1])


def load(paths: list[Path]) -> list[Row]:
    """Read the test cases of junit XML files.

    :param paths: The junit XML files, combined in order.
    :return: One ``(file, test, seconds)`` row per test case.
    :raises OSError: If a file cannot be read.
    :raises ValueError: If a file is not junit XML.
    """
    rows: list[Row] = []
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise ValueError(f"{path}: not XML ({exc})") from exc
        if root.tag not in ("testsuites", "testsuite"):
            raise ValueError(f"{path}: not junit XML (root element <{root.tag}>)")
        for case in root.iter("testcase"):
            rows.append(
                (
                    _file_of(case.get("classname", "")),
                    case.get("name", ""),
                    float(case.get("time") or 0),
                )
            )
    return rows


def summarise(
    rows: list[Row],
    workers: int,
    limit: float,
    top: int,
    serial: list[Row] | None = None,
) -> dict:
    """Compute the totals, the wall-time estimate and the slowest files and tests.

    :param rows: ``(file, test, seconds)`` rows from :func:`load`, run in parallel.
    :param workers: Number of parallel workers assumed.
    :param limit: Single-test limit in seconds.
    :param top: Number of slowest files and tests to keep.
    :param serial: Rows of serial (``-n 0``) passes: counted everywhere, and added in full to the estimate.
    :return: A dict with ``tests``, ``total``, ``serial_total`` and ``estimate`` (seconds), ``files`` (``(file, seconds,
        count)``), ``slowest`` and ``over`` (``(file, test, seconds)``, ``over`` untruncated),
        ``over_total`` (seconds) and ``over_count``.
    """
    serial = serial or []
    parallel_total = sum(r[2] for r in rows)
    serial_total = sum(r[2] for r in serial)
    longest = max((r[2] for r in rows), default=0.0)
    rows = rows + serial
    total = parallel_total + serial_total
    per_file: dict[str, list[float]] = defaultdict(lambda: [0.0, 0])
    for file, _, seconds in rows:
        per_file[file][0] += seconds
        per_file[file][1] += 1
    by_time = sorted(rows, key=lambda r: -r[2])
    over = [r for r in by_time if r[2] > limit]
    return {
        "tests": len(rows),
        "total": total,
        "serial_total": serial_total,
        "estimate": max(parallel_total / workers, longest) + serial_total,
        "files": sorted(
            ((f, s, int(n)) for f, (s, n) in per_file.items()), key=lambda x: -x[1]
        )[:top],
        "slowest": by_time[:top],
        "over": over,
        "over_total": sum(r[2] for r in over),
        "over_count": len(over),
    }


def main(argv: list[str] | None = None) -> int:
    """Print the summary and check the limits.

    :param argv: Command-line arguments; ``sys.argv[1:]`` when omitted.
    :return: The exit status.
    """
    parser = argparse.ArgumentParser(
        description="Summarise pytest junit XML against the test time budget."
    )
    parser.add_argument("junit", nargs="+", type=Path, help="junit XML files, combined")
    parser.add_argument(
        "--serial",
        action="append",
        default=[],
        type=Path,
        help="junit XML of a serial (-n 0) pass, added in full to the estimate; repeatable",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="parallel workers for the estimate (default 4)",
    )
    parser.add_argument(
        "--limit",
        type=float,
        default=60.0,
        help="single-test limit in seconds (default 60)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="how many slowest files and tests to list (default 10)",
    )
    parser.add_argument(
        "--budget-minutes",
        type=float,
        help="fail when the wall-time estimate exceeds this",
    )
    args = parser.parse_args(argv)
    try:
        rows = load(args.junit)
        serial = load(args.serial)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    s = summarise(rows, args.workers, args.limit, args.top, serial)
    print(f"tests: {s['tests']}")
    print(f"total test time: {s['total'] / 60:.1f} min")
    print(
        f"estimated wall time at {args.workers} workers (lower bound): {s['estimate'] / 60:.1f} min"
    )
    print(f"  of which serial passes: {s['serial_total'] / 60:.1f} min")
    print(f"\nslowest files (top {args.top}):")
    for file, seconds, count in s["files"]:
        print(f"  {seconds:9.1f} s  {count:6d} tests  {file}")
    print(f"\nslowest tests (top {args.top}):")
    for file, name, seconds in s["slowest"]:
        print(f"  {seconds:9.1f} s  {file}::{name}")
    print(f"\ntests over {args.limit:g} s: {s['over_count']} ({s['over_total']:.1f} s)")
    for file, name, seconds in s["over"][: args.top]:
        print(f"  {seconds:9.1f} s  {file}::{name}")
    reasons = []
    if s["over_count"]:
        reasons.append(f"{s['over_count']} test(s) exceed {args.limit:g} s")
    if args.budget_minutes is not None and s["estimate"] / 60 > args.budget_minutes:
        reasons.append(
            f"estimated {s['estimate'] / 60:.1f} min exceeds the {args.budget_minutes:g} min budget"
        )
    if reasons:
        print("over budget: " + "; ".join(reasons), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
