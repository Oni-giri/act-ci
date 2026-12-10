"""Act-CI's copy of Omakase (scripts/update_omakase.py): one version in both copies, fonts served
with the CSS so no page contacts a font service, and the Jinja pages using 0.3.0's select markup."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci.omakase_assets import omakase_version, versioned_css
from tests.conftest import init_local_git_fixture

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC = REPO_ROOT / "src" / "act_ci" / "static"
OMAKASE = STATIC / "omakase"
REACT = REPO_ROOT / "frontend" / "src" / "omakase"
TEMPLATES = REPO_ROOT / "src" / "act_ci" / "templates"
CSS = OMAKASE / "css" / "omakase.css"

VERSION_RE = re.compile(r"(\d+\.\d+\.\d+) \((https://\S+)@([0-9a-f]{40}), (\S+)\)\n")
FONT_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com")
# A URL that would load something from a font host: with a scheme, or protocol-relative.
FONT_HOST_URL = re.compile(r"(?:[a-z]+:)?//(?:fonts\.googleapis\.com|fonts\.gstatic\.com)", re.I)


def _load_script():
    path = REPO_ROOT / "scripts" / "update_omakase.py"
    spec = importlib.util.spec_from_file_location("update_omakase", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


update_omakase = _load_script()


def _version() -> str:
    return (OMAKASE / "VERSION").read_text(encoding="utf-8").split(" ", 1)[0]


def _css_urls(css: str) -> list[str]:
    return [m.group(2) for m in re.finditer(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", css)]


# ---- The copy ----


def test_both_version_files_exist_and_match() -> None:
    static_version = (OMAKASE / "VERSION").read_bytes()
    react_version = (REACT / "VERSION").read_bytes()
    assert static_version == react_version
    m = VERSION_RE.fullmatch(static_version.decode("utf-8"))
    assert m, static_version
    version, url, _commit, ref = m.groups()
    assert url == "https://github.com/Oni-giri/omakase-design"
    assert ref == f"v{version}", "install a release tag"


def test_react_copy_is_omakases_react_folder() -> None:
    assert (REACT / "index.ts").is_file()
    assert (REACT / "components" / "Forms.tsx").is_file()
    # Only the copy and VERSION: nothing of Act-CI's own lives in the copied folder.
    assert not list(REACT.rglob("*.css"))


def test_css_imports_nothing_remote() -> None:
    css = CSS.read_text(encoding="utf-8")
    imports = re.findall(r"@import\s+([^;]+);", css)
    for target in imports:
        assert not re.search(r"(?:[a-z]+:)?//", target, re.I), f"remote @import: {target}"
    for url in _css_urls(css):
        assert url.startswith("data:") or not re.match(r"(?:[a-z]+:)?//|[a-z]+:", url, re.I), url


def test_no_font_service_anywhere_in_the_pages_or_the_copy() -> None:
    """No file loads Google Fonts. Markdown in the copy may name the hosts (the 0.3.0 changelog
    tells apps to remove them) but never as a URL; everything else may not mention them at all."""
    checked = 0
    roots = [STATIC, TEMPLATES, REACT, REPO_ROOT / "src" / "act_ci"]
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix in {".woff2", ".png", ".pyc"}:
                continue
            text = path.read_text(encoding="utf-8")
            checked += 1
            assert not FONT_HOST_URL.search(text), f"{path} links a font service"
            if path.suffix != ".md":
                for host in FONT_HOSTS:
                    assert host not in text, f"{path} mentions {host}"
    assert checked > 50


def test_fonts_in_the_css_exist_with_their_licences_and_hashes() -> None:
    css = CSS.read_text(encoding="utf-8")
    faces = re.findall(r"@font-face\{([^}]*)\}", css)
    assert len(faces) == 4
    families = set()
    for face in faces:
        family = re.search(r'font-family:"([^"]+)"', face).group(1)
        families.add(family)
        assert "font-display:swap" in face
        for url in _css_urls(face):
            font = (CSS.parent / url).resolve()
            assert OMAKASE in font.parents, url
            assert font.is_file(), f"{url} is missing"
            assert font.read_bytes()[:4] == b"wOF2", f"{url} isn't WOFF2"
    assert families == {"Inter", "JetBrains Mono"}
    for family in families:
        licence = OMAKASE / "fonts" / f"LICENSE-{family.replace(' ', '')}.txt"
        assert "SIL Open Font License" in licence.read_text(encoding="utf-8"), licence

    # The files are the ones Omakase lists, unmodified.
    readme = (OMAKASE / "fonts" / "README.md").read_text(encoding="utf-8")
    listed = dict((name, digest) for digest, name in re.findall(r"^([0-9a-f]{64})  (\S+\.woff2)$", readme, re.M))
    shipped = sorted(p.name for p in (OMAKASE / "fonts").glob("*.woff2"))
    assert sorted(listed) == shipped and len(shipped) == 4
    for name, digest in listed.items():
        assert hashlib.sha256((OMAKASE / "fonts" / name).read_bytes()).hexdigest() == digest, name


# ---- The pages ----


def test_pages_link_the_css_with_the_copied_version() -> None:
    """One copy for every page: the Jinja pages, the login page and the React app."""
    links = []
    for page in [*TEMPLATES.glob("*.html"), REPO_ROOT / "frontend" / "index.html"]:
        links += re.findall(r'href="(/ui-assets/omakase/css/omakase\.css[^"]*)"', page.read_text(encoding="utf-8"))
    assert len(links) == 3  # base.html, login.html and the app's index.html
    assert set(links) == {f"/ui-assets/omakase/css/omakase.css?v={_version()}"}
    assert omakase_version() == _version()


def test_the_app_doesnt_bundle_its_own_copy() -> None:
    """The app bundles only its own CSS (app.css, and pages' own stylesheets in their chunks): no
    second Omakase stylesheet or fonts."""
    src = REPO_ROOT / "frontend" / "src"
    css_imports = set()
    for path in [*src.rglob("*.ts"), *src.rglob("*.tsx")]:
        for name in re.findall(r"""^\s*import\s+["']([^"']+\.css)["']""", path.read_text(encoding="utf-8"), re.M):
            css_imports.add((path.parent / name).resolve())
    # app.css for the shell, plus a page's own CSS next to it (loaded with the page's chunk).
    assert (src / "app.css").resolve() in css_imports
    for css in css_imports - {(src / "app.css").resolve()}:
        assert css.is_relative_to((src / "pages").resolve()), css
        assert "@import" not in css.read_text(encoding="utf-8") and "om-" not in css.stem, css
    for path in src.rglob("*.css"):
        text = path.read_text(encoding="utf-8")
        assert "@font-face" not in text and "@import" not in text, path
    assert "static/omakase" not in (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")


# ---- Caching (omakase_assets.py) ----


def test_every_url_in_the_css_is_a_font_that_gets_the_version() -> None:
    css = CSS.read_text(encoding="utf-8")
    urls = _css_urls(css)
    assert len(urls) == 4
    rewritten = _css_urls(versioned_css(css, "9.9.9"))
    assert rewritten == [f"{url}?v=9.9.9" for url in urls]
    for url in urls:
        assert url.startswith("../fonts/") and (OMAKASE / "fonts" / url.removeprefix("../fonts/")).is_file()


def test_the_versioned_css_is_cached_for_a_year_and_gzipped(client: TestClient) -> None:
    v = _version()
    resp = client.get(f"/ui-assets/omakase/css/omakase.css?v={v}", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.headers["content-type"].startswith("text/css")
    assert resp.headers["vary"] == "Accept-Encoding"
    assert int(resp.headers["content-length"]) < 12_000  # 38 KB uncompressed
    assert resp.text == versioned_css(CSS.read_text(encoding="utf-8"), v)
    for url in _css_urls(resp.text):
        assert url.endswith(f".woff2?v={v}")
    plain = client.get(f"/ui-assets/omakase/css/omakase.css?v={v}", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers
    assert plain.content == resp.text.encode("utf-8")
    assert plain.headers["etag"] == resp.headers["etag"]


def test_the_css_without_the_current_version_is_checked_each_time(client: TestClient) -> None:
    for url in ["/ui-assets/omakase/css/omakase.css", "/ui-assets/omakase/css/omakase.css?v=0.0.1"]:
        resp = client.get(url)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-cache"
        again = client.get(url, headers={"If-None-Match": resp.headers["etag"]})
        assert again.status_code == 304
        assert again.content == b""


def test_fonts_at_the_css_version_are_cached_for_a_year(client: TestClient) -> None:
    name = "inter-latin-wght-normal.woff2"
    font = client.get(f"/ui-assets/omakase/fonts/{name}?v={_version()}")
    assert font.status_code == 200
    assert font.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert font.content == (OMAKASE / "fonts" / name).read_bytes()
    for url in [f"/ui-assets/omakase/fonts/{name}", f"/ui-assets/omakase/fonts/{name}?v=0.0.1"]:
        assert client.get(url).headers["cache-control"] == "no-cache"
    # Other files keep their old headers.
    assert "cache-control" not in client.get("/ui-assets/omakase/icons/search.svg").headers


def test_every_select_uses_omakases_wrapper() -> None:
    """0.3.0 draws the select arrow in an om-select span; sizing goes on the span, not the select."""
    selects = 0
    for tpl in TEMPLATES.glob("*.html"):
        html = tpl.read_text(encoding="utf-8")
        assert ".om-select" not in html, f"{tpl.name}: Omakase styles .om-select now"
        for m in re.finditer(r"<select\b([^>]*)>.*?</select>", html, re.S):
            selects += 1
            attrs = m.group(1)
            if re.search(r"\bmultiple\b", attrs):
                continue
            before = html[: m.start()].rstrip()
            after = html[m.end() :].lstrip()
            assert re.search(r'<span class="om-select"(?: style="[^"]*")?>$', before), f"{tpl.name}: {attrs}"
            assert re.match(r"\{\{ icon_chevron_down\(\d+\) \}\}\s*</span>", after), f"{tpl.name}: {attrs}"
            style = re.search(r'style="([^"]*)"', attrs)
            if style:
                assert not re.search(r"(?:^|;)\s*(?:min-|max-)?width\s*:|flex\s*:|grid-column", style.group(1)), (
                    f"{tpl.name}: size the om-select wrapper, not the select: {attrs}"
                )
    assert selects >= 7


def test_status_strip_is_links_without_tab_roles(client: TestClient) -> None:
    html = client.get("/runs?status=failed").text
    strip = re.search(r'<nav class="om-tabs" aria-label="Filter runs by status">(.*?)</nav>', html, re.S)
    assert strip, "status strip missing"
    assert 'role="tab' not in html and "aria-selected" not in strip.group(1)
    current = re.findall(r'<a [^>]*aria-current="page"[^>]*>', strip.group(1))
    assert len(current) == 1 and "status=failed" in current[0] and "om-stab-on" in current[0]


def test_css_and_fonts_are_served(client: TestClient) -> None:
    css = client.get(f"/ui-assets/omakase/css/omakase.css?v={_version()}")
    assert css.status_code == 200
    assert "fonts.googleapis.com" not in css.text
    font = client.get("/ui-assets/omakase/fonts/inter-latin-wght-normal.woff2")
    assert font.status_code == 200
    assert font.headers["content-type"] == "font/woff2"
    assert font.content[:4] == b"wOF2"


# ---- The copy script ----


def _fake_omakase(path: Path, version: str = "9.8.7") -> str:
    files = {
        "package.json": f'{{"name": "omakase-design", "version": "{version}"}}\n',
        "AGENTS.md": "agents\n",
        "CHANGELOG.md": "changes\n",
        "css/omakase.css": '@font-face{src:url("../fonts/a.woff2")}\n',
        "css/components.css": "source, not copied\n",
        "fonts/a.woff2": "wOF2",
        "fonts/LICENSE-A.txt": "OFL\n",
        "icons/x.svg": "<svg/>\n",
        "tokens/tokens.json": "{}\n",
        "tokens/tokens.css": ":root{}\n",
        "tokens/tailwind.preset.cjs": "not copied\n",
        "docs/components.md": "docs\n",
        "docs/screenshots/big.png": "not copied",
        "examples/app.html": "<html></html>\n",
        "examples/brewhunt.html": "not copied\n",
        "scripts/check.mjs": "// check\n",
        "scripts/build.mjs": "not copied\n",
        "react/index.ts": "export {};\n",
        "react/components/Forms.tsx": "export {};\n",
    }
    init_local_git_fixture(path, files)
    subprocess.run(["git", "rm", "-q", "-r", "README.md", ".github"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "release"], cwd=path, check=True)
    subprocess.run(["git", "tag", f"v{version}"], cwd=path, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True,
                          text=True).stdout.strip()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_copy_script_copies_one_commit_and_removes_stale_files(tmp_path: Path) -> None:
    src = tmp_path / "omakase"
    commit = _fake_omakase(src)
    root = tmp_path / "app"
    stale = root / "src/act_ci/static/omakase/css/components.css"
    stale.parent.mkdir(parents=True)
    stale.write_text("old\n")
    (root / "frontend/src/omakase/old.tsx").parent.mkdir(parents=True)
    (root / "frontend/src/omakase/old.tsx").write_text("old\n")
    # The working tree doesn't count: only the commit.
    (src / "css" / "omakase.css").write_text("uncommitted\n")

    rc = update_omakase.main([str(src), "--ref", "v9.8.7", "--repo-url", "https://example.invalid/omakase.git",
                              "--root", str(root)])
    assert rc == 0
    static, react = root / "src/act_ci/static/omakase", root / "frontend/src/omakase"
    line = f"9.8.7 (https://example.invalid/omakase@{commit}, v9.8.7)\n"
    assert (static / "VERSION").read_text() == line == (react / "VERSION").read_text()
    assert sorted(_snapshot(static)) == [
        "AGENTS.md", "CHANGELOG.md", "VERSION", "css/omakase.css", "docs/components.md", "examples/app.html",
        "fonts/LICENSE-A.txt", "fonts/a.woff2", "icons/x.svg", "scripts/check.mjs", "tokens/tokens.css",
        "tokens/tokens.json",
    ]
    assert sorted(_snapshot(react)) == ["VERSION", "components/Forms.tsx", "index.ts"]
    assert (static / "css/omakase.css").read_text() == '@font-face{src:url("../fonts/a.woff2")}\n'
    assert not stale.exists()

    before = _snapshot(root)
    assert update_omakase.main([str(src), "--ref", "v9.8.7", "--repo-url", "https://example.invalid/omakase",
                                "--root", str(root)]) == 0
    assert _snapshot(root) == before
    assert not [p for p in (root / "src/act_ci/static").iterdir() if p.name != "omakase"]


def test_copy_script_refuses_a_tag_that_isnt_the_package_version(tmp_path: Path) -> None:
    src = tmp_path / "omakase"
    _fake_omakase(src, version="1.2.3")
    subprocess.run(["git", "tag", "v2.0.0"], cwd=src, check=True)
    root = tmp_path / "app"
    assert update_omakase.main([str(src), "--ref", "v2.0.0", "--root", str(root)]) == 1
    assert not root.exists() or not list(root.rglob("*"))


@pytest.mark.parametrize("missing", ["css/omakase.css", "react/index.ts"])
def test_copy_script_fails_when_omakase_moves_a_file(tmp_path: Path, missing: str) -> None:
    src = tmp_path / "omakase"
    _fake_omakase(src)
    subprocess.run(["git", "rm", "-q", missing], cwd=src, check=True)
    if missing == "react/index.ts":
        subprocess.run(["git", "rm", "-q", "react/components/Forms.tsx"], cwd=src, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "move"], cwd=src, check=True)
    root = tmp_path / "app"
    assert update_omakase.main([str(src), "--ref", "HEAD", "--root", str(root)]) == 1
    assert not root.exists() or not list(root.rglob("*"))


def test_each_sidebar_page_has_its_own_icon(client: TestClient) -> None:
    html = client.get("/runs").text
    icons = {}
    for m in re.finditer(r'<a class="om-nav[^"]*" href="(/[a-z]+(?:\?status=attention)?)"[^>]*>\s*(<svg.*?</svg>)', html, re.S):
        icons[m.group(1)] = m.group(2)
    assert set(icons) == {"/runs", "/runs?status=attention", "/repos", "/impact", "/tokens", "/github", "/activity", "/backup"}
    assert len(set(icons.values())) == len(icons)
    for svg in icons.values():
        assert 'stroke="currentColor"' in svg
