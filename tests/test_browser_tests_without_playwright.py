"""Level 1 collects tests/browser in CI without Playwright installed: every browser test module,
and everything it imports, must import without Playwright (import it inside the test or helper
that needs it)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Blocks every `playwright` import, as on a machine without it, then imports each module.
CHECK = """
import importlib, sys
from importlib.abc import MetaPathFinder

class NoPlaywright(MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "playwright" or name.startswith("playwright."):
            raise ImportError(f"No module named {name!r} (blocked: Level 1 has no Playwright)")
        return None

for name in [n for n in sys.modules if n == "playwright" or n.startswith("playwright.")]:
    del sys.modules[name]
sys.meta_path.insert(0, NoPlaywright())
for module in sys.argv[1:]:
    importlib.import_module(module)
"""


def test_every_browser_test_module_imports_without_playwright() -> None:
    modules = [f"tests.browser.{path.stem}" for path in sorted((REPO_ROOT / "tests" / "browser").glob("*.py"))
               if path.stem != "__init__"]
    assert "tests.browser.test_runs" in modules
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "src"), str(REPO_ROOT)])}
    result = subprocess.run([sys.executable, "-c", CHECK, *modules], cwd=REPO_ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
