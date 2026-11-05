from fimi.urls import canonicalize_url, domain_of, make_doc_id


def test_canonical_strips_tracking_and_normalises():
    a = canonicalize_url("http://WWW.LeMonde.fr/politique/article/2026/10/17/x.html/?utm_source=tw&b=2&a=1#top")
    assert a == "https://lemonde.fr/politique/article/2026/10/17/x.html?a=1&b=2"


def test_canonical_is_idempotent():
    u = "https://www.spiegel.de/politik/ausland/frankreich-a-123.html?xtor=RSS&page=2"
    assert canonicalize_url(canonicalize_url(u)) == canonicalize_url(u)


def test_same_article_same_doc_id_across_collectors():
    gdelt = "https://www.dw.com/fr/manifestation/a-1?utm_medium=rss"
    rss = "http://dw.com/fr/manifestation/a-1/"
    assert make_doc_id(canonicalize_url(gdelt)) == make_doc_id(canonicalize_url(rss))


def test_domain_of():
    assert domain_of("https://www.bbc.com/russian/articles/x") == "bbc.com"
    assert domain_of("https://fr.euronews.com/x") == "fr.euronews.com"
