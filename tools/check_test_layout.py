"""Check that ``tests/`` keeps module tests and integration tests apart.

Layout::

    tests/
      conftest.py, helpers, data/, ...  shared support
      module/        tests that need only the httk-* distributions this repository declares
      integration/   tests that need further httk-* distributions

CI installs only what ``pyproject.toml`` declares and runs ``tests/module``; the full local
gate runs both. Declared distributions are this project, ``project.dependencies`` and the
``dev`` and ``ci`` extras, following requirements on this project's own extras
(``httk-store[db]``). Imported modules map to distributions as ``httk.<x>`` -> ``httk-<x>``,
``httk.codes.<c>`` and ``httk.registry.codes.<c>`` -> ``httk-workflow-<c>`` and
``httk.registry.<tier>.<x>`` -> ``httk-<x>``. The checker never imports httk code.

Rules:

- E1: no availability guard on httk (``importorskip``/``find_spec`` of an httk module, or an
  httk import inside ``try`` with an ``except`` catching ``ImportError``,
  ``ModuleNotFoundError``, ``Exception``, ``BaseException`` or everything).
- E2: module and shared files import only declared httk distributions.
- E3: every integration ``test_*.py`` imports at least one undeclared httk distribution.
- E4: no ``test_*.py`` directly in ``tests/``; ``test_*.py`` basenames are unique among
  directories without ``__init__.py``; package directory basenames are unique.
- E5: module and shared files do not import modules that live in ``tests/integration/``.
- E6: module and integration tests do not use ``__file__``; use ``TESTS_DIR``/``REPO_ROOT``
  from ``tests/conftest.py`` or the imported package.

Usage: ``python tools/check_test_layout.py [--root PATH]``.
"""

import argparse
import ast
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

SKIPPED_DIRS = {"__pycache__", ".pytest_cache", "node_modules"}
IMPORT_CALLS = {"import_module", "__import__", "importorskip"}
GUARD_CALLS = {"importorskip", "find_spec"}
GUARD_EXCEPTIONS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
_REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")

E1 = "E1 availability guard on {}: import it unconditionally (module tests may use only declared httk distributions; put tests that need others in tests/integration/)"
E2 = "E2 imports {} ({}), which is not a declared dependency of {}: move the code to tests/integration/"
E3 = "E3 integration test imports no undeclared httk distribution: move it to tests/module/"
E4_TOP = "E4 test file directly in tests/: move it to tests/module/ or tests/integration/"
E4_DUPLICATE = "E4 duplicate {} (first: {}): rename one"
E5 = "E5 imports {} from tests/integration/: only integration tests may import integration code"
E6 = "E6 uses __file__: locate repository files with TESTS_DIR/REPO_ROOT from tests/conftest.py and packaged files via the imported package"


def normalise(name: str) -> str:
    """Normalise a distribution or extra name.

    :param name: the name as written.
    :return: the lowercase name with runs of ``-_.`` replaced by ``-``.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def allowed_distributions(pyproject: Path) -> tuple[str, set[str]]:
    """Read the httk distributions a repository declares.

    :param pyproject: path to the repository's ``pyproject.toml``.
    :return: the normalised project name and the set of allowed distribution names (the
        declared ``httk-*`` requirements plus the project itself).
    """
    with pyproject.open("rb") as stream:
        project = tomllib.load(stream)["project"]
    own = normalise(project["name"])
    extras = {normalise(k): v for k, v in project.get("optional-dependencies", {}).items()}
    seen = {"dev", "ci"}
    pending = [*project.get("dependencies", []), *extras.get("dev", []), *extras.get("ci", [])]
    allowed = {own}
    while pending:
        match = _REQUIREMENT.match(pending.pop())
        if match is None:
            continue
        name = normalise(match[1])
        if name.startswith("httk-"):
            allowed.add(name)
        if name == own and match[2]:
            for extra in map(normalise, match[2].split(",")):
                if extra and extra not in seen:
                    seen.add(extra)
                    pending += extras.get(extra, [])
    return own, allowed


def distribution(module: str) -> str | None:
    """Map a dotted module name to the httk distribution that provides it.

    :param module: dotted module name.
    :return: the normalised distribution name, or None for non-httk modules and the bare
        ``httk``, ``httk.codes``, ``httk.registry`` and ``httk.registry.<tier>`` namespaces.
    """
    parts = module.split(".")
    if parts[0] != "httk" or len(parts) < 2:
        return None
    if parts[1] == "registry":
        if len(parts) < 4:
            return None
        name = f"workflow-{parts[3]}" if parts[2] == "codes" else parts[3]
    elif parts[1] == "codes":
        if len(parts) < 3:
            return None
        name = f"workflow-{parts[2]}"
    else:
        name = parts[1]
    return normalise(f"httk-{name}") if name else None


def _is_httk(module: str) -> bool:
    return module == "httk" or module.startswith("httk.")


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _first_string(node: ast.Call) -> str | None:
    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return node.args[0].value
    return None


def _imported(node: ast.AST) -> list[str]:
    """Return the module names one AST node imports (see the module docstring)."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        names = (f"{node.module}.{alias.name}" for alias in node.names if alias.name != "*")
        return [node.module, *names]
    if isinstance(node, ast.Call) and _call_name(node) in IMPORT_CALLS:
        literal = _first_string(node)
        return [] if literal is None else [literal]
    return []


def _top_level_imports(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name.split(".")[0] for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        return [node.module.split(".")[0]]
    return []


def _guards_imports(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id in GUARD_EXCEPTIONS for t in types)


def _located(tree: ast.AST) -> list[ast.stmt | ast.expr]:
    """Return the statement and expression nodes under ``tree`` in source order."""
    nodes = [n for n in ast.walk(tree) if isinstance(n, ast.stmt | ast.expr)]
    return sorted(nodes, key=lambda n: (n.lineno, n.col_offset))


def _guard_errors(tree: ast.AST) -> set[tuple[int, str]]:
    """Return the E1 findings of one file as (line, message) pairs."""
    errors: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) in GUARD_CALLS:
            literal = _first_string(node)
            if literal is not None and _is_httk(literal):
                errors.add((node.lineno, E1.format(literal)))
        if isinstance(node, ast.Try | ast.TryStar) and any(map(_guards_imports, node.handlers)):
            for inner in (n for statement in node.body for n in _located(statement)):
                httk = [name for name in _imported(inner) if _is_httk(name)]
                if httk:
                    errors.add((inner.lineno, E1.format(httk[0])))
    return errors


def _python_files(tests: Path) -> Iterator[Path]:
    for path in sorted(tests.rglob("*.py")):
        if not SKIPPED_DIRS.intersection(path.relative_to(tests).parts):
            yield path


def _group(tests: Path, path: Path) -> str:
    parts = path.relative_to(tests).parts
    if len(parts) > 1 and parts[0] in ("module", "integration"):
        return parts[0]
    return "shared"


def _is_test(path: Path) -> bool:
    return path.name.startswith("test_")


def _layout_errors(tests: Path, files: list[Path]) -> set[tuple[Path, int, str]]:
    """Return the E4 findings as (path, line, message) triples."""
    errors = {(path, 1, E4_TOP) for path in files if _is_test(path) and path.parent == tests}
    by_name: dict[str, list[Path]] = {}
    for path in files:
        if _is_test(path) and not (path.parent / "__init__.py").exists():
            by_name.setdefault(path.name, []).append(path)
    packages: dict[str, list[Path]] = {}
    for path in files:
        if path.name == "__init__.py" and path.parent != tests:
            packages.setdefault(path.parent.name, []).append(path)
    for kind, groups in (("test file name", by_name), ("package directory name", packages)):
        for first, *later in (group for group in groups.values() if len(group) > 1):
            original = first.relative_to(tests.parent).as_posix()
            for path in later:
                errors.add((path, 1, E4_DUPLICATE.format(kind, original)))
    return errors


def _file_errors(
    tree: ast.AST, group: str, is_test: bool, own: str, allowed: set[str], integration: set[str]
) -> set[tuple[int, str]]:
    """Return the E1, E2, E3, E5 and E6 findings of one file as (line, message) pairs."""
    errors = _guard_errors(tree)
    undeclared: dict[str, tuple[int, str]] = {}
    for node in _located(tree):
        for module in _imported(node):
            dist = distribution(module)
            if dist is not None and dist not in allowed and dist not in undeclared:
                undeclared[dist] = (node.lineno, module)
        if group != "shared" and isinstance(node, ast.Name) and node.id == "__file__":
            errors.add((node.lineno, E6))
        if group != "integration":
            for name in _top_level_imports(node):
                if name in integration:
                    errors.add((node.lineno, E5.format(name)))
    if group != "integration":
        for dist, (line, module) in undeclared.items():
            errors.add((line, E2.format(module, dist, own)))
    elif is_test and not undeclared:
        errors.add((1, E3))
    return errors


def check(root: Path) -> list[str]:
    """Check the test layout of one repository.

    :param root: repository root, holding ``pyproject.toml`` and ``tests/``.
    :return: error lines ``<path>:<line>: <code> <message>``, sorted by path then line.
    """
    tests = root / "tests"
    files = list(_python_files(tests)) if tests.is_dir() else []
    if not files:
        return []
    own, allowed = allowed_distributions(root / "pyproject.toml")
    integration = [path for path in files if _group(tests, path) == "integration"]
    integration_names = {path.stem for path in integration}
    integration_names |= {path.parent.name for path in integration if path.name == "__init__.py"}
    errors = _layout_errors(tests, files)
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_bytes(), filename=rel)
        except (SyntaxError, ValueError) as error:
            print(f"note: {rel}: not parsed, skipped ({error})", file=sys.stderr)
            continue
        group = _group(tests, path)
        found = _file_errors(tree, group, _is_test(path), own, allowed, integration_names)
        errors.update((path, line, message) for line, message in found)
    ordered = sorted((path.relative_to(root).as_posix(), line, msg) for path, line, msg in errors)
    return [f"{rel}:{line}: {message}" for rel, line, message in ordered]


def main(argv: list[str] | None = None) -> int:
    """Run the checker from the command line.

    :param argv: command-line arguments without the program name; ``sys.argv`` when None.
    :return: the exit status, 1 when errors were reported and 0 otherwise.
    """
    parser = argparse.ArgumentParser(description="Check the tests/ module/integration split.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    root = parser.parse_args(argv).root
    errors = check(root)
    for error in errors:
        print(error)
    if errors:
        return 1
    tests = root / "tests"
    groups = [_group(tests, path) for path in _python_files(tests) if _is_test(path)]
    module, integration = groups.count("module"), groups.count("integration")
    print(f"test layout OK: {module} module test files, {integration} integration test files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
