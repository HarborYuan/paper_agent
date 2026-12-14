"""Subpath reverse-proxy support (X-Forwarded-Prefix) must keep standalone '/' identical."""
from datetime import datetime
from types import SimpleNamespace

from src.main import _forwarded_prefix, _rewrite_spa_index
from src.models import Paper
from src.services import reading_page


def _req(headers):
    return SimpleNamespace(headers=headers)


def test_forwarded_prefix_sanitization():
    assert _forwarded_prefix(_req({})) == ""
    assert _forwarded_prefix(_req({"x-forwarded-prefix": "/"})) == ""
    assert _forwarded_prefix(_req({"x-forwarded-prefix": "/pa"})) == "/pa"
    assert _forwarded_prefix(_req({"x-forwarded-prefix": " /pa/ "})) == "/pa"
    assert _forwarded_prefix(_req({"x-forwarded-prefix": "/apps/paper-agent, /ignored"})) == "/apps/paper-agent"
    assert _forwarded_prefix(_req({"x-forwarded-prefix": '"/evil"><script>'})) == ""


def test_rewrite_spa_index_preserves_root_and_rewrites_prefix():
    html = (
        '<!doctype html><html><head>'
        '<link rel="icon" href="/favicon.svg" />'
        '<script type="module" crossorigin src="/assets/index-abc.js"></script>'
        '<link rel="stylesheet" crossorigin href="/assets/index-xyz.css">'
        '</head><body><div id="root"></div></body></html>'
    )
    assert _rewrite_spa_index(html, "") == html
    out = _rewrite_spa_index(html, "/pa")
    assert 'href="/pa/favicon.svg"' in out
    assert 'src="/pa/assets/index-abc.js"' in out
    assert 'href="/pa/assets/index-xyz.css"' in out
    assert '<meta name="pa-base" content="/pa" />' in out


def test_reading_and_picks_pages_respect_base_prefix():
    p = Paper(
        id="2612.00001",
        title="Test Paper",
        authors='["Ada Lovelace"]',
        summary_generic="Abstract",
        published_at=datetime(2026, 12, 10),
        category_primary="cs.CV",
        all_categories='["cs.CV"]',
        pdf_url="https://arxiv.org/pdf/2612.00001",
        score=90,
        status="SUMMARIZED",
    )
    reading = {
        "status": "DONE",
        "units": [{"id": "F1", "kind": "figure", "crop": "2612.00001-F1.webp", "caption": "Fig 1"}],
        "notes": [],
        "translations": {},
    }

    root_html = reading_page.render(p, reading)
    assert 'href="/paper/2612.00001"' in root_html
    assert "href='/author/Ada%20Lovelace'" in root_html
    assert "src='/api/figures/2612.00001-F1.webp'" in root_html

    pa_html = reading_page.render(p, reading, base_prefix="/pa")
    assert 'href="/pa/paper/2612.00001"' in pa_html
    assert "href='/pa/author/Ada%20Lovelace'" in pa_html
    assert "src='/pa/api/figures/2612.00001-F1.webp'" in pa_html

    picks_html = reading_page.render_picks([("2026-12-10", [p])], {}, {}, "2026-12-09", None, "Daily Picks", base_prefix="/pa")
    assert 'href="/pa"' in picks_html
    assert 'href="/pa/projects"' in picks_html
    assert 'href="/pa/read/2612.00001"' in picks_html
    assert "href='/pa/picks?date=2026-12-09'" in picks_html
