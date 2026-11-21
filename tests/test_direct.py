import datetime as dt

import pyarrow.parquet as pq
import pytest

pytest.importorskip("trafilatura")
pytest.importorskip("protego")

from fimi.collectors.direct import feeds as F
from fimi.collectors.direct.collector import DirectCollector, Outlet, select_outlets
from fimi.collectors.direct.http import OutletClient
from fimi.collectors.direct.match import Matcher
from fimi.config import Keywords
from fimi.validate import validate_path

KW = {
    "en": Keywords(("France", "French", "Macron", "Paris"), ("protest", "strike", "riots")),
    "fr": Keywords(("France", "Macron", "Paris"), ("grève", "manifestation", "émeutes")),
}

BODY = " ".join(["Lorem ipsum dolor sit amet, consectetur adipiscing elit."] * 30)


def article(title, extra=""):
    return f"""<html><head><title>{title}</title></head><body><article><h1>{title}</h1>
    <p>{extra}</p><p>{BODY}</p><p>{BODY}</p></article></body></html>"""


SITE = {
    "https://news.example/robots.txt": (200, "User-agent: *\nDisallow: /private/\n"
                                       "Sitemap: https://news.example/sitemap-index.xml\n"),
    "https://news.example/sitemap-index.xml": (200, """<?xml version="1.0"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://news.example/sitemap-2026-10.xml</loc><lastmod>2026-10-31T00:00:00Z</lastmod></sitemap>
  <sitemap><loc>https://news.example/sitemap-2025-01.xml</loc><lastmod>2025-02-01T00:00:00Z</lastmod></sitemap>
</sitemapindex>"""),
    "https://news.example/sitemap-2026-10.xml": (200, """<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
  <url><loc>https://news.example/world/macron-faces-protests?utm_source=x</loc>
    <news:news><news:publication_date>2026-10-18T09:00:00+02:00</news:publication_date>
    <news:title>Macron faces protests across France</news:title></news:news></url>
  <url><loc>https://news.example/world/paris-fashion-week</loc><lastmod>2026-10-02</lastmod></url>
  <url><loc>https://news.example/world/strike-paris-metro</loc><lastmod>2026-10-03</lastmod></url>
  <url><loc>https://news.example/private/french-riots-memo</loc><lastmod>2026-10-04</lastmod></url>
  <url><loc>https://news.example/world/french-strike-blocked</loc><lastmod>2026-10-05</lastmod></url>
  <url><loc>https://news.example/world/old-french-protest</loc><lastmod>2026-08-05</lastmod></url>
  <url><loc>https://elsewhere.example/french-protest</loc><lastmod>2026-10-05</lastmod></url>
</urlset>"""),
    "https://news.example/": (200, '<html><head><link rel="alternate" type="application/rss+xml" '
                                   'href="/rss.xml"></head><body>home</body></html>'),
    "https://news.example/rss.xml": (200, """<rss version="2.0"><channel>
  <item><title>French riots spread</title><link>https://news.example/world/french-riots-spread</link>
  <pubDate>Mon, 19 Oct 2026 10:00:00 GMT</pubDate></item></channel></rss>"""),
    "https://news.example/world/macron-faces-protests?utm_source=x": (200, article(
        "Macron faces protests across France", "Thousands joined the protest in Paris.")),
    "https://news.example/world/strike-paris-metro": (200, article(
        "Metro strike", "The strike stopped the metro, but this text never names the country.")),
    "https://news.example/world/french-strike-blocked": (403, "Forbidden"),
    "https://news.example/world/french-riots-spread": (200, article(
        "French riots spread", "Riots spread from Paris to Lyon.")),
}


class FakeWeb:
    def __init__(self, site):
        self.site, self.calls = site, []

    def __call__(self, url, timeout):
        self.calls.append(url)
        status, body = self.site.get(url, (404, "not found"))
        return status, body.encode(), {"Content-Type": "text/html"}


REGISTRY_ROW = {"domain": "news.example", "path_prefix": "", "name": "Example News", "country": "GB",
                "language": "en", "source_type": "mainstream", "section_url": "", "planned_method": "sitemap",
                "status": "candidate", "is_validation_set": "no"}


@pytest.fixture
def run(tmp_path):
    web = FakeWeb(SITE)
    reg = {"news.example": REGISTRY_ROW}
    col = DirectCollector(tmp_path, raw_get=web, keywords=KW, registry=reg, interval=0)
    reports = col.collect([Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)
    return tmp_path, web, reports[0]


def test_collects_relevant_articles_and_validates(run):
    out, web, rep = run
    table = [r for f in sorted((out / "articles").rglob("*.parquet")) for r in pq.ParquetFile(f).read().to_pylist()]
    by_url = {r["canonical_url"]: r for r in table}
    full = by_url["https://news.example/world/macron-faces-protests"]
    assert "Thousands joined the protest" in full["text"]
    assert full["collection_method"] == "sitemap"
    assert full["published_at"] == dt.datetime(2026, 10, 18, 7, tzinfo=dt.timezone.utc)
    assert set(full["query_terms"]) >= {"Macron", "protest"}
    rss = by_url["https://news.example/world/french-riots-spread"]
    assert rss["collection_method"] == "rss" and rss["text"]
    # refused page with a matching slug but no title stays out; nothing from other hosts or old dates
    assert "https://news.example/world/french-strike-blocked" not in by_url
    assert not any("elsewhere" in u or "old-french" in u for u in by_url)
    # a place term only in the slug is not enough: the title or text has to name it
    assert "https://news.example/world/strike-paris-metro" not in by_url
    assert rep.not_relevant >= 1
    assert all(r.ok for r in validate_path(out / "articles"))
    assert rep.refused == 1 and rep.suggested_method == "sitemap"


def test_obeys_robots_and_skips_old_sitemaps(run):
    out, web, rep = run
    assert not any("/private/" in c for c in web.calls)
    assert "https://news.example/sitemap-2025-01.xml" not in web.calls
    assert rep.robots == "HTTP 200"


def test_rerun_uses_cache(tmp_path):
    reg = {"news.example": REGISTRY_ROW}
    first = FakeWeb(SITE)
    DirectCollector(tmp_path, raw_get=first, keywords=KW, registry=reg, interval=0).collect(
        [Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)
    second = FakeWeb(SITE)
    DirectCollector(tmp_path, raw_get=second, keywords=KW, registry=reg, interval=0).collect(
        [Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)
    # only pages that failed the first time (403, 404) are asked again
    article_calls = [c for c in second.calls if "/world/" in c and not c.endswith(("blocked", "fashion-week"))]
    assert article_calls == []


def test_probe_fetches_no_articles(tmp_path):
    web = FakeWeb(SITE)
    col = DirectCollector(tmp_path, raw_get=web, keywords=KW, registry={"news.example": REGISTRY_ROW}, interval=0)
    rep = col.collect([Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), probe=True)[0]
    assert not any("/world/" in c for c in web.calls)
    # foreign outlet: a place or topic term in the title/slug is enough to be a candidate
    assert rep.candidates == 6 and (tmp_path / "direct" / "probe.csv").exists()


def test_robots_unreachable_means_no_crawl():
    web = FakeWeb({"https://x.example/robots.txt": (503, "down")})
    c = OutletClient("x.example", web, interval=0)
    assert c.get("https://x.example/a").skipped == "robots.txt"


def test_stops_after_repeated_refusals():
    site = {"https://x.example/robots.txt": (404, "")} | {f"https://x.example/{i}": (403, "no") for i in range(5)}
    web = FakeWeb(site)
    c = OutletClient("x.example", web, interval=0)
    for i in range(5):
        c.get(f"https://x.example/{i}")
    assert c.stopped and len([u for u in web.calls if "robots" not in u]) == 3


def test_matcher_accents_prefixes_and_domestic_rule():
    m = Matcher(KW["fr"])
    assert m.terms("Les GREVES à Paris") == (["Paris"], ["grève"])
    assert m.candidate(None, "https://lemonde.fr/2026/10/18/greve-generale_1.html", domestic=True)
    assert not m.candidate("Macron à Paris", "https://lemonde.fr/x", domestic=True)
    assert m.candidate("Macron à Paris", "https://lesoir.be/x", domestic=False)
    assert m.relevant("Émeutes", "à Paris hier") == ["Paris", "émeutes"]


def test_sitemap_child_window():
    s, e = dt.date(2026, 9, 1), dt.date(2026, 11, 5)
    assert F.child_in_window("https://a/sitemap-2026-09.xml", None, s, e)
    assert not F.child_in_window("https://a/sitemap-2026-08.xml", None, s, e)
    assert not F.child_in_window("https://a/2026/08/31.xml", None, s, e)
    assert not F.child_in_window("https://a/s.xml", dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc), s, e)
    assert F.child_in_window("https://a/sitemap-articles-3.xml", None, s, e)


def test_path_prefix_outlets_only_take_their_edition():
    o = Outlet({**REGISTRY_ROW, "domain": "dw.com", "path_prefix": "/ru"})
    assert o.owns("https://www.dw.com/ru/frantsiia/a-1") and not o.owns("https://www.dw.com/de/x/a-1")


def test_select_outlets_from_registry():
    from fimi.config import load_registry
    reg = load_registry()
    picked = select_outlets(reg, keys=["lemonde.fr", "dw.com/ru"])
    assert {o.key for o in picked} == {"lemonde.fr", "dw.com/ru"}


def test_relevance_needs_more_than_a_passing_topic_mention():
    m = Matcher(KW["en"])
    assert m.relevant("Berrettini advances in Paris", "He won in Paris. A strike delayed fans.") is None
    assert m.relevant("Berrettini advances", "Paris: a strike, then another strike.")
    assert m.relevant("Strike in Paris", "Long text.")


def test_clean_title_drops_outlet_suffix():
    from fimi.collectors.direct.collector import clean_title
    ansa = Outlet({**REGISTRY_ROW, "domain": "ansa.it", "name": "ANSA"})
    assert clean_title("Francia, sciopero in 260 città - Notizie - Ansa.it", ansa) == "Francia, sciopero in 260 città"
    efe = Outlet({**REGISTRY_ROW, "domain": "efe.com", "name": "EFE"})
    assert clean_title("Las protestas en Francia - EFE", efe) == "Las protestas en Francia"
    nz = Outlet({**REGISTRY_ROW, "domain": "niezalezna.pl", "name": "niezalezna.pl"})
    assert clean_title("Zamieszki we Francji | Niezalezna.pl", nz) == "Zamieszki we Francji"
    assert clean_title("Paris - Lyon: strike", efe) == "Paris - Lyon: strike"


def test_feed_links_survives_control_characters():
    page = '<html><head>\x01<link rel="alternate" type="application/rss+xml" href="/rss"></head></html>'
    assert F.feed_links(page, "https://rp.example/") == ["https://rp.example/rss"]


def test_short_pages_become_title_only(tmp_path):
    site = dict(SITE)
    site["https://news.example/world/macron-faces-protests?utm_source=x"] = (
        200, "<html><head><title>Macron faces protests</title></head><body><p>Watch the video.</p></body></html>")
    col = DirectCollector(tmp_path, raw_get=FakeWeb(site), keywords=KW,
                          registry={"news.example": REGISTRY_ROW}, interval=0)
    col.collect([Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)
    rows = [r for f in (tmp_path / "articles").rglob("*.parquet") for r in pq.ParquetFile(f).read().to_pylist()]
    row = next(r for r in rows if "macron" in r["url"])
    assert row["text"] is None and row["title"].startswith("Macron faces protests")


def test_unreachable_robots_is_reported_as_such(tmp_path):
    web = FakeWeb({"https://down.example/robots.txt": (502, "bad gateway"),
                   "https://www.down.example/robots.txt": (502, "bad gateway")})
    row = {**REGISTRY_ROW, "domain": "down.example"}
    rep = DirectCollector(tmp_path, raw_get=web, keywords=KW, registry={"down.example": row},
                          interval=0).collect([Outlet(row)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), probe=True)[0]
    assert "HTTP 502" in rep.note and "disallows" not in rep.note


def test_non_article_urls_and_url_dates():
    from fimi.collectors.direct.collector import is_article_url
    assert not is_article_url("https://www.france24.com/fr/tag/mobilisation/")
    assert not is_article_url("https://video.lefigaro.fr/figaro/video/greve/")
    assert not is_article_url("https://www.bfmtv.com/politique/greve-generale_VN202611050123.html")
    assert is_article_url("https://www.bfmtv.com/politique/greve-generale_AV-202611050123.html")
    assert F.url_date("https://www.thelocal.fr/20230125/x").date() == dt.date(2023, 1, 25)
    assert F.url_date("https://x.example/a/123456789/") is None
    assert F.url_date("https://www.lemonde.fr/international/article/2026/10/07/x_1.html").date() == dt.date(2026, 10, 7)


def test_url_date_beats_sitemap_lastmod(tmp_path):
    site = dict(SITE)
    old = "https://news.example/2023/01/25/why-french-strikes-are-on-tuesdays"
    site["https://news.example/sitemap-2026-10.xml"] = (200, f"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{old}</loc><lastmod>2026-10-26</lastmod></url></urlset>""")
    site[old] = (200, article("Why French strikes are on Tuesdays", "Strike after strike in Paris."))
    col = DirectCollector(tmp_path, raw_get=FakeWeb(site), keywords=KW,
                          registry={"news.example": REGISTRY_ROW}, interval=0)
    col.collect([Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)
    rows = [r for f in (tmp_path / "articles").rglob("*.parquet") for r in pq.ParquetFile(f).read().to_pylist()]
    assert not any("2023" in r["url"] for r in rows)


def test_402_counts_as_refusal_and_empty_bodies_are_not_cached(tmp_path):
    site = {"https://x.example/robots.txt": (404, ""), "https://x.example/a": (402, "pay"),
            "https://x.example/b": (200, "(null)")}
    c = OutletClient("x.example", FakeWeb(site), cache_dir=tmp_path, interval=0)
    assert c.get("https://x.example/a").skipped == "refused (HTTP 402)"
    b = c.get("https://x.example/b")
    assert not b.ok and not c.cache_path("https://x.example/b").exists()


def test_sibling_editions_share_a_throttle():
    from fimi.collectors.direct.collector import site_of
    assert site_of("es.euronews.com") == site_of("euronews.com") == "euronews.com"
    assert site_of("telegraph.co.uk") == "telegraph.co.uk" != site_of("dailymail.co.uk")


def test_more_non_article_urls_and_language_editions():
    from fimi.collectors.direct.collector import is_article_url, other_language_edition
    assert not is_article_url("https://www.bfmtv.com/police/greve_VN-202610050086.html")
    assert not is_article_url("https://www.france24.com/fr/vid%C3%A9o/20261018-greve")
    assert not is_article_url("https://www.rfi.fr/ru/%D0%B2%D0%B8%D0%B4%D0%B5%D0%BE/x")
    assert not is_article_url("https://www.zdfheute.de/thema/frankreich-100.html")
    aa = Outlet({**REGISTRY_ROW, "domain": "aa.com.tr", "language": "en"})
    assert other_language_edition("https://www.aa.com.tr/sq/bota/x/1", aa)
    assert not other_language_edition("https://www.aa.com.tr/en/europe/x/1", aa)
    assert not other_language_edition("https://www.aa.com.tr/world/x", aa)


def test_keeps_time_of_day_from_sitemap(tmp_path):
    site = dict(SITE)
    url = "https://news.example/2026/10/18/macron-faces-protests"
    site["https://news.example/sitemap-2026-10.xml"] = (200, f"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{url}</loc><lastmod>2026-10-18T09:30:00Z</lastmod></url></urlset>""")
    site[url] = (200, article("Macron faces protests", "Protest after protest in Paris."))
    col = DirectCollector(tmp_path, raw_get=FakeWeb(site), keywords=KW,
                          registry={"news.example": REGISTRY_ROW}, interval=0)
    col.collect([Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)
    rows = [r for f in (tmp_path / "articles").rglob("*.parquet") for r in pq.ParquetFile(f).read().to_pylist()]
    row = next(r for r in rows if r["url"] == url)
    assert row["published_at"] == dt.datetime(2026, 10, 18, 9, 30, tzinfo=dt.timezone.utc)


def test_video_slug_prefix():
    from fimi.collectors.direct.collector import is_article_url
    assert not is_article_url("https://www.tf1info.fr/justice-faits-divers/video-reportage-greve-2401234.html")
    # fact-checks of videos keep a trailing slash on Maldita and are articles
    assert is_article_url("https://maldita.es/malditobulo/20261018/video-manifestacion-paris/")


def test_fallback_on_errors_not_refusals_and_seeds(tmp_path):
    site = dict(SITE)
    blocked = "https://news.example/world/french-strike-blocked"
    browser = FakeWeb({blocked: (200, article("French strike blocked", "Strike in Paris, strike in Lyon."))})
    seed_url = "https://news.example/world/gdelt-only-story"
    site[seed_url] = (200, article("A story only GDELT saw", "Macron and the strike, again a strike."))
    from fimi.collectors.direct import feeds as FF
    seeds = {"news.example": [FF.Entry(seed_url, dt.datetime(2026, 10, 20, tzinfo=dt.timezone.utc), None, None, "html")]}
    col = DirectCollector(tmp_path, raw_get=FakeWeb(site), fallback_get=browser, seeds=seeds, keywords=KW,
                          registry={"news.example": REGISTRY_ROW}, interval=0)
    rep = col.collect([Outlet(REGISTRY_ROW)], dt.date(2026, 9, 1), dt.date(2026, 10, 31), workers=1)[0]
    rows = {r["url"]: r for f in (tmp_path / "articles").rglob("*.parquet") for r in pq.ParquetFile(f).read().to_pylist()}
    assert blocked not in rows and rows[seed_url]["collection_method"] == "html"
    assert rep.seeded == 1 and rep.refused == 1


def test_german_topic_terms_match_inside_compounds():
    from fimi.config import Keywords
    from fimi.collectors.direct.match import Matcher
    kw = Keywords(("Frankreich",), ("Proteste",), topic_infix=True)
    assert Matcher(kw).terms("Schülerproteste in Frankreich") == (["Frankreich"], ["Proteste"])
    plain = Keywords(("Frankreich",), ("Proteste",))
    assert Matcher(plain).terms("Schülerproteste in Frankreich") == (["Frankreich"], [])


def test_telegram_preview_parsing():
    from fimi.collectors.telegram import first_line, parse_page
    page = """<html><body>
    <div class="tgme_widget_message_wrap"><div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="rybar/101">
      <div class="tgme_widget_message_forwarded_from">Forwarded from <a class="tgme_widget_message_forwarded_from_name">Other</a></div>
      <div class="tgme_widget_message_text js-message_text" dir="auto">Франция: протесты в Париже<br/>Вторая строка</div>
      <a class="tgme_widget_message_date" href="https://t.me/rybar/101"><time datetime="2026-10-18T10:15:00+00:00" class="time">10:15</time></a>
    </div></div>
    <div class="tgme_widget_message_wrap"><div class="tgme_widget_message js-widget_message" data-post="rybar/100">
      <a class="tgme_widget_message_date" href="https://t.me/rybar/100"><time datetime="2026-10-17T09:00:00+00:00" class="time">09:00</time></a>
    </div></div></body></html>"""
    posts = parse_page(page)
    assert [p["id"] for p in posts] == [100, 101]
    p = posts[1]
    assert p["url"] == "https://t.me/rybar/101" and p["forwarded_from"] == "Other"
    assert p["text"] == "Франция: протесты в Париже\nВторая строка"
    assert p["published_at"].isoformat() == "2026-10-18T10:15:00+00:00"
    assert posts[0]["text"] is None
    assert first_line(p["text"]) == "Франция: протесты в Париже"


def test_telegram_channel_is_a_registry_source():
    from fimi.config import load_registry, lookup_source
    reg = load_registry()
    assert lookup_source(reg, "https://t.me/rybar/101")["planned_method"] == "telegram"
