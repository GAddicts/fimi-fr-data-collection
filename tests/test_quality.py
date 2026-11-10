import datetime as dt
from zoneinfo import ZoneInfo

from fimi.quality import fix_time, find_templates, page_kind, page_time, strip_boilerplate, text_status
from fimi.schema import make_record

UTC = dt.timezone.utc
PARIS = ZoneInfo("Europe/Paris")


def test_page_time_prefers_article_meta_and_reads_naive_times_locally():
    html = ('<meta property="article:published_time" content="2026-10-18T09:30:00">'
            '<script type="application/ld+json">{"datePublished": "2026-10-17T00:00:00Z"}</script>')
    t, has_time = page_time(html, PARIS)
    assert has_time and t == dt.datetime(2026, 10, 18, 7, 30, tzinfo=UTC)


def test_fix_time_replaces_gdelt_seen_time_with_page_time():
    seen = dt.datetime(2026, 10, 18, 12, 15, tzinfo=UTC)
    r = make_record("https://www.lemonde.fr/x/article/2026/10/18/a.html", collection_method="html",
                    published_at=seen)
    html = '<meta property="article:published_time" content="2026-10-18T08:02:11+02:00">'
    assert fix_time(r, html, PARIS, seen) == (dt.datetime(2026, 10, 18, 6, 2, 11, tzinfo=UTC), "page_meta", "datetime")
    assert fix_time(r, None, PARIS, seen) == (seen, "gdelt_seen", "datetime")


def test_fix_time_ignores_an_update_date_far_from_the_url_date():
    r = make_record("https://x.fr/2026/09/02/a.html", collection_method="sitemap",
                    published_at=dt.datetime(2026, 9, 2, tzinfo=UTC))
    html = '<meta property="article:published_time" content="2026-10-30T10:00:00+01:00">'
    assert fix_time(r, html, PARIS, None)[1:] == ("url_date", "date")


def _r(url, text, domain="europe1.fr"):
    r = make_record(url, collection_method="sitemap", text=text)
    r["source_domain"] = domain
    return r


def test_boilerplate_and_templates():
    rows = [_r(f"https://europe1.fr/a{i}", f"Article {i} " * 10 + "\nAbonnez-vous à notre newsletter quotidienne gratuite")
            for i in range(12)]
    removed = strip_boilerplate(rows)
    assert len(removed) == 12 and all("newsletter" not in r["text"] for r in rows)
    rows += [_r("https://europe1.fr/t1", "same template"), _r("https://europe1.fr/t2", "same template")]
    assert find_templates(rows) == {rows[-1]["doc_id"], rows[-2]["doc_id"]}


def test_page_kind_and_text_status():
    assert page_kind(_r("https://europe1.fr/emissions/x/123", "t")) == "show"
    assert page_kind(_r("https://lemonde.fr/les-decodeurs/article/x", "t", "lemonde.fr")) == "factcheck"
    assert page_kind(_r("https://bfmtv.com/politique/en-direct-greve_LN-1.html", "t", "bfmtv.com")) == "live"
    r = _r("https://lemonde.fr/a", "Début de l'article. Il vous reste 80 % de cet article à lire.", "lemonde.fr")
    assert text_status(r, set(), "partial") == "teaser"
    assert text_status(_r("https://x.fr/b", None), set(), "no") == "title_only"
