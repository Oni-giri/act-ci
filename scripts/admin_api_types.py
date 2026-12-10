"""Write the admin API's OpenAPI schema for the React app's generated types.

    python scripts/admin_api_types.py          # write frontend/src/api/openapi.json, then
                                               # run `npm run api-types` if frontend/ is installed
    python scripts/admin_api_types.py --check  # exit 1 if openapi.json or types.ts is stale

Run it after changing an ``/admin/api`` route or response model, and commit both files. The
``--check`` needs no Node: ``types.ts`` records the SHA-256 of the schema it was made from.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from act_ci.admin_api_schema import render_admin_openapi  # noqa: E402

FRONTEND = ROOT / "frontend"
SCHEMA_FILE = FRONTEND / "src" / "api" / "openapi.json"
TYPES_FILE = FRONTEND / "src" / "api" / "types.ts"
TYPES_HASH = re.compile(r"^// Generated .* sha256 ([0-9a-f]{64})\b")


def schema_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def problems() -> list[str]:
    """Why the committed files are stale, if they are."""
    found = []
    expected = render_admin_openapi()
    current = SCHEMA_FILE.read_text(encoding="utf-8") if SCHEMA_FILE.is_file() else None
    if current != expected:
        found.append(f"{SCHEMA_FILE.relative_to(ROOT)} doesn't match the admin API's routes")
    first_line = TYPES_FILE.read_text(encoding="utf-8").split("\n", 1)[0] if TYPES_FILE.is_file() else ""
    match = TYPES_HASH.match(first_line)
    if not match or match.group(1) != schema_sha256(expected):
        found.append(f"{TYPES_FILE.relative_to(ROOT)} wasn't generated from the current schema")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="only check, write nothing")
    args = parser.parse_args(argv)
    if args.check:
        stale = problems()
        for problem in stale:
            print(problem, file=sys.stderr)
        if stale:
            print("Run: python scripts/admin_api_types.py", file=sys.stderr)
        return 1 if stale else 0
    SCHEMA_FILE.parent.mkdir(parents=True, exist_ok=True)
    SCHEMA_FILE.write_text(render_admin_openapi(), encoding="utf-8")
    print(f"Wrote {SCHEMA_FILE.relative_to(ROOT)}")
    npm = shutil.which("npm")
    if npm and (FRONTEND / "node_modules").is_dir():
        subprocess.run([npm, "run", "--silent", "api-types"], cwd=FRONTEND, check=True)
    else:
        print("Now run `npm ci && npm run api-types` in frontend/ to update types.ts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
