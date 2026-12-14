"""Tests for :mod:`tools.test_durations`, run against temporary junit XML files."""

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).with_name("test_durations.py")
_SPEC = importlib.util.spec_from_file_location("test_durations", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
durations = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(durations)


def _xml(cases: list[tuple[str, str, float]], wrap: bool = True) -> str:
    body = "".join(
        f'<testcase classname="{c}" name="{n}" time="{t}"/>' for c, n, t in cases
    )
    suite = f'<testsuite name="pytest">{body}</testsuite>'
    return f"<testsuites>{suite}</testsuites>" if wrap else suite


class DurationsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(
        self, name: str, cases: list[tuple[str, str, float]], wrap: bool = True
    ) -> Path:
        path = self.dir / name
        path.write_text(_xml(cases, wrap))
        return path

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = durations.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_total_and_estimate_dominated_by_total(self) -> None:
        rows = durations.load(
            [
                self.write(
                    "a.xml", [("tests.module.test_a", f"t{i}", 10.0) for i in range(8)]
                )
            ]
        )
        s = durations.summarise(rows, workers=4, limit=60, top=10)
        self.assertEqual((s["tests"], s["total"], s["estimate"]), (8, 80.0, 20.0))

    def test_serial_file_adds_in_full(self) -> None:
        par = self.write("p.xml", [("tests.test_a", f"t{i}", 10.0) for i in range(8)])
        ser = self.write("s.xml", [("tests.test_b", "timing", 7.0)])
        rows, serial = durations.load([par]), durations.load([ser])
        s = durations.summarise(rows, 4, 60, 10, serial)
        self.assertEqual((s["tests"], s["total"], s["serial_total"]), (9, 87.0, 7.0))
        self.assertEqual(s["estimate"], 27.0)
        code, out, _ = self.run_main(str(par), "--serial", str(ser))
        self.assertEqual(code, 0)
        self.assertIn("serial passes: 0.1 min", out)

    def test_estimate_dominated_by_longest_test(self) -> None:
        rows = durations.load(
            [
                self.write(
                    "a.xml",
                    [("tests.test_a", "slow", 50.0), ("tests.test_a", "fast", 2.0)],
                    wrap=False,
                )
            ]
        )
        s = durations.summarise(rows, workers=4, limit=60, top=10)
        self.assertEqual(s["estimate"], 50.0)

    def test_slowest_ordering_and_file_names(self) -> None:
        cases = [
            ("tests.module.test_a", "x", 1.0),
            ("tests.module.test_b.TestK", "y", 5.0),
            ("tests.module.test_a", "z", 3.0),
        ]
        s = durations.summarise(
            durations.load([self.write("a.xml", cases)]), workers=4, limit=60, top=2
        )
        self.assertEqual(
            [r[:2] for r in s["slowest"]], [("test_b", "y"), ("test_a", "z")]
        )
        self.assertEqual(s["files"], [("test_b", 5.0, 1), ("test_a", 4.0, 2)])

    def test_file_name_ignores_tests_package(self) -> None:
        self.assertEqual(durations._file_of("tests.integration.helper"), "helper")
        self.assertEqual(durations._file_of("tests.module.test_a.TestK"), "test_a")

    def test_over_limit_exits_1(self) -> None:
        path = self.write(
            "a.xml", [("tests.test_a", "big", 61.0), ("tests.test_a", "ok", 1.0)]
        )
        rows = durations.load([path])
        s = durations.summarise(rows, workers=4, limit=60, top=10)
        self.assertEqual((s["over_count"], s["over_total"]), (1, 61.0))
        code, out, err = self.run_main(str(path))
        self.assertEqual(code, 1)
        self.assertIn("test_a::big", out)
        self.assertIn("exceed", err)
        self.assertEqual(self.run_main(str(path), "--limit", "100")[0], 0)

    def test_budget_minutes(self) -> None:
        path = self.write(
            "a.xml", [("tests.test_a", f"t{i}", 30.0) for i in range(8)]
        )  # 240 s, 60 s at 4 workers
        self.assertEqual(self.run_main(str(path), "--budget-minutes", "0.5")[0], 1)
        self.assertEqual(self.run_main(str(path), "--budget-minutes", "2")[0], 0)

    def test_two_files_combined(self) -> None:
        a = self.write("a.xml", [("tests.test_a", "x", 1.0)])
        b = self.write("b.xml", [("tests.test_b", "y", 2.0)], wrap=False)
        self.assertEqual(len(durations.load([a, b])), 2)
        code, out, _ = self.run_main(str(a), str(b))
        self.assertEqual(code, 0)
        self.assertIn("tests: 2", out)

    def test_bad_input_exits_2(self) -> None:
        code, _, err = self.run_main(str(self.dir / "missing.xml"))
        self.assertEqual(code, 2)
        self.assertIn("missing.xml", err)
        (self.dir / "text.xml").write_text("not xml")
        (self.dir / "other.xml").write_text("<html/>")
        self.assertEqual(self.run_main(str(self.dir / "text.xml"))[0], 2)
        self.assertEqual(self.run_main(str(self.dir / "other.xml"))[0], 2)


if __name__ == "__main__":
    unittest.main()
