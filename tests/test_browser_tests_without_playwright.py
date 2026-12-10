"""Level 1 collects tests/browser in CI without Playwright installed: no browser test module may
import Playwright at its top level (import it inside the test or helper that needs it)."""

from __future__ import annotations

import ast
from pathlib import Path

BROWSER_TESTS = Path(__file__).parent / "browser"


def _top_level_imports(tree: ast.Module) -> list[str]:
    names: list[str] = []
    # Module-level statements, including those nested in if/try blocks, but not in functions or classes.
    stack: list[ast.stmt] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            for field in ("body", "orelse", "finalbody", "handlers"):
                for child in getattr(node, field, []):
                    stack.extend(child.body if isinstance(child, ast.ExceptHandler) else [child])
    return names


def test_no_browser_test_imports_playwright_at_module_level() -> None:
    files = sorted(BROWSER_TESTS.glob("*.py"))
    assert files
    for path in files:
        imports = _top_level_imports(ast.parse(path.read_text(encoding="utf-8")))
        assert not [name for name in imports if name.split(".")[0] == "playwright"], path.name
