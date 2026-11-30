"""Sitemap writers must emit the brand host, whatever CTA_URL is set to."""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
PREVIEW = "https://wheellsverse-bots.pages.dev/blueprint.pdf"


def test_blog_index_sitemap_ignores_cta_url(monkeypatch):
    monkeypatch.setenv("CTA_URL", PREVIEW)
    spec = importlib.util.spec_from_file_location("gbi", ROOT / "scripts/generate_blog_index.py")
    gbi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gbi)
    xml = gbi.build_sitemap([{"url": "/blog/x.html", "date": "2026-11-30"}])
    assert "<loc>https://wheellsverse.com/blog/x</loc>" in xml
    assert "pages.dev" not in xml


def test_sitemap_writers_do_not_read_env_for_host():
    for name in ("daily_publish.py", "generate_blog_index.py", "migrate_blog_slugs.py"):
        src = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "pages.dev" not in src, name
        assert not re.search(r'getenv\("CTA_URL"', src), name


def test_committed_sitemap_uses_brand_host():
    locs = re.findall(r"<loc>([^<]+)</loc>", (ROOT / "frontend/sitemap.xml").read_text())
    assert locs and all(u.startswith("https://wheellsverse.com/") for u in locs)
    assert not any(u.endswith(".html") for u in locs)
