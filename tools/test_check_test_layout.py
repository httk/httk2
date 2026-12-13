"""Tests for :mod:`tools.check_test_layout`, run against temporary repositories."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).with_name("check_test_layout.py")
_SPEC = importlib.util.spec_from_file_location("check_test_layout", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
layout = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(layout)

PYPROJECT = """\
[project]
name = "httk-workflow-demo"
dependencies = ["httk-core>=2.1.5,<3", "httk-workflow>=2.1.5,<3", "numpy"]

[project.optional-dependencies]
dev = ["pytest>=8"]
docs = ["httk-analyse>=2"]
"""


class CheckTestLayoutTests(unittest.TestCase):
    """Build disposable repositories and check their test layout."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.write("pyproject.toml", PYPROJECT)

    def write(self, rel: str, text: str = "") -> None:
        """Write a dedented file below the repository root."""
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))

    def codes(self) -> list[str]:
        """Return ``<path>:<line>: <code>`` of every error."""
        return [
            error.split(" ")[0] + " " + error.split(" ")[1] for error in layout.check(self.root)
        ]

    # Declared distributions

    def test_declared_follows_self_extras_and_normalises(self) -> None:
        self.write(
            "pyproject.toml",
            """\
            [project]
            name = "HTTK_Store"
            dependencies = ["HTTK.Core >=2", "numpy"]

            [project.optional-dependencies]
            dev = ["httk-atomistic[x]>=2; python_version < '4'", "httk_store[DB, mongodb]"]
            ci = ["httk-store[ci]"]
            db = ["httk-serve", "httk-store[mongodb]"]
            mongodb = ["httk-store[db]", "httk-analyse"]
            docs = ["httk-workflow"]
            """,
        )
        own, allowed = layout.allowed_distributions(self.root / "pyproject.toml")
        self.assertEqual(own, "httk-store")
        expected = {"httk-store", "httk-core", "httk-atomistic", "httk-serve", "httk-analyse"}
        self.assertEqual(allowed, expected)

    def test_declared_without_extras(self) -> None:
        self.write("pyproject.toml", '[project]\nname = "httk-core"\n')
        self.assertEqual(
            layout.allowed_distributions(self.root / "pyproject.toml"), ("httk-core", {"httk-core"})
        )

    # Module to distribution mapping

    def test_distribution_mapping(self) -> None:
        cases = {
            "httk.codes.vasp.io": "httk-workflow-vasp",
            "httk.registry.codes.qe": "httk-workflow-qe",
            "httk.registry.io.atomistic": "httk-atomistic",
            "httk.registry.cli.Workflow_X": "httk-workflow-x",
            "httk.store.backend.sql": "httk-store",
            "httk.atomistic": "httk-atomistic",
            "httk": None,
            "httk.registry": None,
            "httk.registry.io": None,
            "httk.codes": None,
            "httkx.store": None,
            "numpy": None,
        }
        for module, dist in cases.items():
            with self.subTest(module=module):
                self.assertEqual(layout.distribution(module), dist)

    # Rules

    def test_clean_layout_passes(self) -> None:
        self.write("tests/conftest.py", "import httk.core\nTESTS_DIR = __file__\n")
        self.write("tests/module/test_a.py", "from httk import workflow\nimport numpy\n")
        self.write("tests/module/sub/test_b.py", "from httk.registry.io import workflow\n")
        self.write("tests/integration/test_c.py", "import httk.atomistic\nimport httk.core\n")
        self.write("tests/integration/helpers.py", "import httk.core\n")
        self.write("tests/__pycache__/test_bad.py", "import httk.store\n")
        self.assertEqual(layout.check(self.root), [])

    def test_e1_importorskip_and_find_spec(self) -> None:
        self.write(
            "tests/module/test_a.py",
            """\
            import importlib.util
            import pytest
            pytest.importorskip("httk.workflow")
            importlib.util.find_spec("httk.core")
            pytest.importorskip("numpy")
            """,
        )
        self.assertEqual(
            self.codes(), ["tests/module/test_a.py:3: E1", "tests/module/test_a.py:4: E1"]
        )

    def test_e1_try_guards(self) -> None:
        self.write(
            "tests/module/test_a.py",
            """\
            import importlib
            try:
                import httk.core
            except ImportError:
                pass
            try:
                from httk import workflow
            except (OSError, ModuleNotFoundError):
                pass
            def f():
                try:
                    importlib.import_module("httk.workflow.codes")
                except:
                    pass
            class C:
                try:
                    __import__("httk.core")
                except Exception:
                    pass
            try:
                import httk.core
            except KeyError:
                pass
            try:
                import numpy
            except ImportError:
                pass
            """,
        )
        errors = layout.check(self.root)
        self.assertEqual([e.split(":")[1] for e in errors], ["3", "7", "12", "17"])
        self.assertIn("E1 availability guard on httk.core:", errors[0])

    def test_e2_undeclared_import_once_per_distribution(self) -> None:
        self.write(
            "tests/module/test_a.py",
            """\
            import os
            def f():
                from httk import store
                import httk.store.backend
            from httk.registry.codes import vasp
            """,
        )
        self.write("tests/helpers.py", "import httk.codes.vasp.io\n")
        errors = layout.check(self.root)
        own = "httk-workflow-demo"
        expected = [
            ("tests/helpers.py:1", "httk.codes.vasp.io", "httk-workflow-vasp"),
            ("tests/module/test_a.py:3", "httk.store", "httk-store"),
            ("tests/module/test_a.py:5", "httk.registry.codes.vasp", "httk-workflow-vasp"),
        ]
        self.assertEqual(errors, [f"{at}: {layout.E2.format(m, d, own)}" for at, m, d in expected])
        self.assertEqual(
            errors[1].split(": ", 1)[1],
            "E2 imports httk.store (httk-store), which is not a declared dependency of"
            + " httk-workflow-demo: move the code to tests/integration/",
        )

    def test_e3_integration_test_without_undeclared_import(self) -> None:
        self.write("tests/integration/test_a.py", "import httk.core\nimport numpy\n")
        self.write("tests/integration/support.py", "import httk.core\n")
        self.assertEqual(self.codes(), ["tests/integration/test_a.py:1: E3"])

    def test_e4_layout(self) -> None:
        self.write("tests/test_top.py")
        self.write("tests/module/test_same.py")
        self.write("tests/integration/x/test_same.py", "import httk.store\n")
        self.write("tests/module/pkg/__init__.py")
        self.write("tests/module/pkg/test_same.py")
        self.write("tests/integration/pkg/__init__.py")
        package = "package directory name", "tests/integration/pkg/__init__.py"
        name = "test file name", "tests/integration/x/test_same.py"
        expected = [
            f"tests/module/pkg/__init__.py:1: {layout.E4_DUPLICATE.format(*package)}",
            f"tests/module/test_same.py:1: {layout.E4_DUPLICATE.format(*name)}",
            f"tests/test_top.py:1: {layout.E4_TOP}",
        ]
        self.assertEqual(layout.check(self.root), expected)

    def test_e5_imports_integration_code(self) -> None:
        self.write("tests/integration/deep/support.py", "import httk.store\n")
        self.write("tests/integration/ipkg/__init__.py", "import httk.store\n")
        self.write("tests/module/test_a.py", "import support\nfrom ipkg.mod import x\n")
        self.write("tests/helpers.py", "import json\nfrom .support import y\n")
        self.write("tests/integration/test_b.py", "import support\nimport httk.store\n")
        self.assertEqual(
            self.codes(), ["tests/module/test_a.py:1: E5", "tests/module/test_a.py:2: E5"]
        )

    def test_e6_dunder_file(self) -> None:
        self.write("tests/conftest.py", "REPO_ROOT = __file__\n")
        self.write("tests/module/test_a.py", "x = 1\nprint(__file__)\n")
        self.write("tests/integration/test_b.py", "import httk.store\np = __file__\n")
        self.assertEqual(
            self.codes(), ["tests/integration/test_b.py:2: E6", "tests/module/test_a.py:2: E6"]
        )

    # Robustness and CLI

    def test_parse_failure_is_skipped(self) -> None:
        self.write("tests/module/test_bad.py", "def broken(:\n    import httk.store\n")
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(layout.check(self.root), [])
        self.assertIn("note: tests/module/test_bad.py: not parsed, skipped", stderr.getvalue())

    def test_root_without_tests_passes(self) -> None:
        (self.root / "pyproject.toml").unlink()
        self.assertEqual(layout.check(self.root), [])

    def run_cli(self) -> subprocess.CompletedProcess[str]:
        """Run the script on the temporary repository."""
        return subprocess.run(
            [sys.executable, str(_SCRIPT), "--root", str(self.root)],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_ok(self) -> None:
        self.write("tests/module/test_a.py", "import httk.core\n")
        self.write("tests/module/test_b.py")
        self.write("tests/integration/test_c.py", "import httk.store\n")
        self.write("tests/module/test_bad.py", "def broken(:\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            result.stdout, "test layout OK: 3 module test files, 1 integration test files\n"
        )
        self.assertIn("tests/module/test_bad.py", result.stderr)

    def test_cli_errors(self) -> None:
        self.write("tests/test_top.py", "import httk.store\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertEqual([line.split(" ")[1] for line in result.stdout.splitlines()], ["E2", "E4"])


if __name__ == "__main__":
    unittest.main()
