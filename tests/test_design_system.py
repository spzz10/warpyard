"""Phase 1 gate for the design system (design/DESIGN-SYSTEM.md section 9, items 1 to 3).

Routes: /_design and the two mock pages 404 without DESIGN_GALLERY and 200 with it, and the
gallery shows every primitive. asset(): a cache-busting hash that is stable per process and
changes with the file. Lint: tokens.css, wy.css, wy.js, components/*.html and design/*.html
follow the contract (tokens only, no colour literals or banned features, hairline px only,
wy-scoped selectors, icons that exist in the sprite).

A lint test skips while its input is missing or is still the placeholder another build stage
replaces, so the suite stays green mid-build and fails the moment a real file breaks a rule.
"""

import hashlib
import re
from datetime import timedelta
from pathlib import Path

import pytest

from app import templating
from app.config import get_settings

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"
TEMPLATES = ROOT / "app" / "templates"
TOKENS = STATIC / "css" / "tokens.css"
WY_CSS = STATIC / "css" / "wy.css"
WY_JS = STATIC / "js" / "wy.js"
SPRITE = STATIC / "icons.svg"
DESIGN_PATHS = ("/_design", "/_design/mock/servers", "/_design/mock/server")
PLACEHOLDER = "placeholder: built in the"

# Contract section 3: the tokens that carry a light and a dark value. Scales, type, spacing,
# radius and motion tokens live on :root (the product has one theme).
SEMANTIC_TOKENS = frozenset(
    "--wy-" + name
    for name in (
        "bg",
        "surface",
        "surface-raised",
        "surface-sunken",
        "border",
        "border-strong",
        "border-control",
        "text",
        "text-muted",
        "text-disabled",
        "text-on-accent",
        "accent",
        "accent-hover",
        "accent-subtle",
        "accent-border",
        "focus",
        "success-bg",
        "success-fg",
        "success-border",
        "warning-bg",
        "warning-fg",
        "warning-border",
        "danger-bg",
        "danger-fg",
        "danger-border",
        "info-bg",
        "info-fg",
        "info-border",
        "danger",
        "danger-hover",
        "chart-1",
        "chart-2",
        "chart-grid",
        "shadow",
        "overlay",
    )
)

# Contract section 4: the outer class of every primitive (tooltips are attribute-driven).
BLOCK_CLASSES = (
    "wy-btn",
    "wy-field",
    "wy-check",
    "wy-radio",
    "wy-switch",
    "wy-option",
    "wy-menu",
    "wy-page-header",
    "wy-card",
    "wy-tabs",
    "wy-breadcrumbs",
    "wy-dialog",
    "wy-table",
    "wy-badge",
    "wy-kv",
    "wy-stat",
    "wy-quota",
    "wy-code",
    "wy-cmd",
    "wy-kbd",
    "wy-toast",
    "wy-empty",
    "wy-skeleton",
    "wy-icon",
    "wy-logo",
    "wy-shell",
)

NESTING_AT = ("@media", "@supports", "@container", "@layer")  # rules inside are still style rules
OPAQUE_AT = ("@font-face", "@keyframes", "@property", "@page", "@counter-style")  # not style rules


# ── helpers ──────────────────────────────────────────────────────────────


def _optional(path: Path) -> str | None:
    """The file's text, or None while it is missing or still a placeholder."""
    if not path.exists():
        return None
    text = path.read_text()
    return None if PLACEHOLDER in text[:200] else text


def _real(path: Path) -> str:
    text = _optional(path)
    if text is None:
        pytest.skip(f"{path.relative_to(ROOT)} is not built yet")
    return text


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _blocks(css: str) -> list[tuple[str, str]]:
    """(prelude, body) for every `prelude { body }` at one nesting level; bodyless statements
    (`@import …;`) are dropped."""
    out, depth, stmt_start, body_start, prelude = [], 0, 0, 0, ""
    for i, c in enumerate(css):
        if c == "{":
            if depth == 0:
                prelude = css[stmt_start:i].strip()
                body_start = i + 1
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                out.append((prelude, css[body_start:i]))
                stmt_start = i + 1
        elif c == ";" and depth == 0:
            stmt_start = i + 1
    return out


def _style_rules(css: str, scope: tuple[str, ...] = ()):
    """(scope, selector, body) for every style rule, descending into @media-like blocks and
    skipping @font-face-like ones. `scope` is the stack of enclosing at-rule preludes."""
    for prelude, body in _blocks(css):
        if prelude.startswith(NESTING_AT):
            yield from _style_rules(body, (*scope, prelude))
        elif prelude.startswith("@"):
            continue
        else:
            yield scope, prelude, body


def _split_top(text: str, sep: str) -> list[str]:
    """Split on `sep` outside parentheses and brackets."""
    parts, depth, start = [], 0, 0
    for i, c in enumerate(text):
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        elif c == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _compounds(selector: str) -> list[str]:
    """The compound selectors of one complex selector, split at combinators outside brackets."""
    out, depth, cur = [], 0, ""
    for c in selector:
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if depth == 0 and c in " >+~\t\n":
            if cur:
                out.append(cur)
            cur = ""
        else:
            cur += c
    if cur:
        out.append(cur)
    return out


def _defined(body: str) -> set[str]:
    return set(re.findall(r"(--wy-[a-z0-9-]+)\s*:", body))


def _root_tokens(css: str) -> set[str]:
    """Token names defined on the top-level :root block (the product has one theme)."""
    names = set()
    for scope, selector, body in _style_rules(_strip_comments(css)):
        if re.sub(r"\s+", "", selector) == ":root" and not scope:
            names |= _defined(body)
    return names


def _used(text: str) -> set[str]:
    return set(re.findall(r"var\(\s*(--wy-[a-z0-9-]+)", text))


def _page_css() -> list[Path]:
    """Page-group stylesheets (Phase 3) obey the same rules as wy.css."""
    return sorted((STATIC / "css" / "pages").glob("*.css"))


def _lint_sources() -> list[Path]:
    return [
        TOKENS,
        WY_CSS,
        *_page_css(),
        WY_JS,
        *sorted(TEMPLATES.rglob("*.html")),
    ]


def _css_ids():
    return [p.name for p in (WY_CSS, *_page_css())]


@pytest.fixture()
def gallery_on(monkeypatch):
    monkeypatch.setenv("DESIGN_GALLERY", "1")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def static_dir(tmp_path, monkeypatch):
    """asset() reads from a scratch static root; the per-process cache is cleared around it."""
    monkeypatch.setattr(templating, "STATIC_DIR", tmp_path)
    templating.asset.cache_clear()
    yield tmp_path
    templating.asset.cache_clear()


# ── 1. routes and wiring ──────────────────────────────────────────────────


@pytest.mark.parametrize("path", DESIGN_PATHS)
def test_design_routes_are_404_without_the_flag(client, path):
    assert get_settings().DESIGN_GALLERY is False
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", DESIGN_PATHS)
def test_design_routes_render_with_the_flag(client, gallery_on, path):
    r = client.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")


def test_gallery_shows_every_primitive(client, gallery_on):
    _real(TEMPLATES / "design" / "gallery.html")
    html = client.get("/_design").text
    classes = {c for attr in re.findall(r'class="([^"]*)"', html) for c in attr.split()}
    missing = [block for block in BLOCK_CLASSES if block not in classes]
    assert not missing, f"gallery is missing primitives: {missing}"


def test_make_templates_registers_the_shared_globals():
    t = templating.make_templates()
    for name in ("settings", "contact_email", "csrf_token", "platform_setting", "asset", "design_gallery", "now"):
        assert name in t.env.globals, name
    assert t.env.globals["design_gallery"] is False
    assert t.env.globals["now"]().utcoffset() == timedelta(0)
    assert t.env.globals["contact_email"] == get_settings().CONTACT_EMAIL


def test_base_html_loads_the_design_system(client):
    html = client.get("/login").text
    assert html.startswith('<!doctype html>\n<html lang="en" data-wy-sprite="/static/icons.svg?v=')
    assert '<meta name="color-scheme" content="dark">' in html
    assert "wy-theme" not in html and "data-theme" not in html  # dark only: no stored theme, no switch
    for tag in (
        r'<link rel="stylesheet" href="/static/css/tokens\.css\?v=[0-9a-f]{10}">',
        r'<link rel="stylesheet" href="/static/css/wy\.css\?v=[0-9a-f]{10}">',
        r'<script defer src="/static/js/wy\.js\?v=[0-9a-f]{10}"></script>',
    ):
        assert re.search(tag, html), tag
    assert html.index("tokens.css") < html.index("wy.css?v=") < html.index("htmx.min.js") < html.index("wy.js?v=")


# ── 2. asset() ────────────────────────────────────────────────────────────


def test_asset_hash_is_stable_and_tracks_the_file(static_dir):
    (static_dir / "css").mkdir()
    f = static_dir / "css" / "x.css"
    f.write_text("a{}")
    url = templating.asset("css/x.css")
    assert url == "/static/css/x.css?v=" + hashlib.sha256(b"a{}").hexdigest()[:10]
    assert templating.asset("css/x.css") == url  # stable across calls
    f.write_text("b{}")
    assert templating.asset("css/x.css") == url  # cached for the life of the process
    templating.asset.cache_clear()
    assert templating.asset("css/x.css") == "/static/css/x.css?v=" + hashlib.sha256(b"b{}").hexdigest()[:10]


def test_asset_typo_fails_loudly(static_dir):
    with pytest.raises(FileNotFoundError):
        templating.asset("css/does-not-exist.css")


# ── 3. design lint ────────────────────────────────────────────────────────


def test_every_token_used_is_defined_in_tokens_css():
    root = _root_tokens(_real(TOKENS))
    assert root, "tokens.css has no :root block"
    undefined = {}
    for path in _lint_sources():
        text = _optional(path)
        if text is None:
            continue
        for name in sorted(_used(text) - root):
            undefined.setdefault(name, path.name)
    assert not undefined, f"var() of tokens not defined on :root: {undefined}"


def test_tokens_are_a_single_dark_theme():
    css = _strip_comments(_real(TOKENS))
    assert "data-theme" not in css and "prefers-color-scheme" not in css, "the product is dark only: no theme switch"
    assert re.search(r"--wy-color-scheme:\s*dark\s*;", css), "tokens.css must declare --wy-color-scheme: dark"
    missing = SEMANTIC_TOKENS - _root_tokens(css)
    assert not missing, f"semantic tokens missing from :root: {sorted(missing)}"


@pytest.mark.parametrize("css_file", [WY_CSS, *_page_css()], ids=_css_ids())
def test_wy_css_has_no_colour_literals_or_banned_features(css_file):
    css = _strip_comments(_real(css_file))
    hexes = re.findall(r"(?<![\w-])#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})(?![\w-])", css)
    assert not hexes, f"hex colours in {css_file.name}: {hexes}"
    funcs = re.findall(r"\b(?:rgba?|hsla?)\(", css)
    assert not funcs, f"colour functions in {css_file.name}: {funcs}"
    for banned in ("!important", "gradient(", "backdrop-filter", "scale(", "blur("):
        assert banned not in css, f"{banned!r} in {css_file.name}"
    assert not re.search(r"(?<![\w-])scale\s*:", css), f"scale property in {css_file.name}"


def _px_scan_text(css: str) -> str:
    """wy.css minus @font-face/@keyframes-like blocks and minus @media-like preludes (a
    breakpoint is a px value by nature); the rules inside a @media block stay in."""
    parts = []
    for prelude, body in _blocks(css):
        if prelude.startswith(OPAQUE_AT):
            continue
        parts.append(_px_scan_text(body) if prelude.startswith("@") else body)
    return "\n".join(parts)


@pytest.mark.parametrize("css_file", [WY_CSS, *_page_css()], ids=_css_ids())
def test_wy_css_px_values_are_hairlines_only(css_file):
    css = _px_scan_text(_strip_comments(_real(css_file)))
    css = re.sub(r"max\(\s*16px", "max(", css)  # contract: inputs are 16 px on touch widths (iOS zoom)
    bad = sorted({m for m in re.findall(r"(?<![\w.-])-?\d*\.?\d+px\b", css) if abs(float(m[:-2])) not in (0, 1, 2)})
    assert not bad, f"px values other than 0, 1 and 2 px in {css_file.name} (use tokens): {bad}"


@pytest.mark.parametrize("css_file", [WY_CSS, *_page_css()], ids=_css_ids())
def test_wy_css_styles_only_wy_scoped_selectors(css_file):
    bad = []
    for _scope, selector, _body in _style_rules(_strip_comments(_real(css_file))):
        for sel in (s.strip() for s in _split_top(selector, ",")):
            if not sel or sel.startswith("&"):
                continue
            first = _compounds(re.sub(r":not\([^()]*\)", "", sel))[0]
            if ".wy-" not in first and "[data-wy-" not in first:
                bad.append(sel)
    assert not bad, f"selectors not scoped under .wy-* / [data-wy-*] / body.wy-root: {bad}"


ICON_REF = re.compile(r"icons\.svg[^#\n]{0,80}#([A-Za-z0-9_-]+)")
ICON_CALL = re.compile(r"""\bicon(?:_button)?\(\s*["']([A-Za-z0-9_-]+)["']""")
ICON_KW = re.compile(r"""\bicon(?:_right)?\s*=\s*["']([A-Za-z0-9_-]+)["']""")
JS_ICON = re.compile(r"""[Ss]prite[^;\n]{0,60}["']#([A-Za-z0-9_-]+)["']""")


def test_every_icon_referenced_exists_in_the_sprite():
    ids = set(re.findall(r'<symbol\b[^>]*\bid="([^"]+)"', _real(SPRITE)))
    assert ids, "sprite has no <symbol id>"
    refs = {}
    for path in _lint_sources():
        text = _optional(path)
        if text is None or path.suffix == ".css":
            continue
        patterns = (ICON_REF, JS_ICON) if path.suffix == ".js" else (ICON_REF, ICON_CALL, ICON_KW)
        for pattern in patterns:
            for name in pattern.findall(text):
                refs.setdefault(name, path.name)
    missing = {name: where for name, where in refs.items() if name not in ids}
    assert not missing, f"icons referenced but not in icons.svg: {missing}"
