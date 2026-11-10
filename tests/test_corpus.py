import datetime as dt
import gzip

from fimi.collectors.ccindex import parse_warc_record
from fimi.collectors.direct.match import Matcher
from fimi.config import load_keywords
from fimi.corpus import copies, merge, wire_credit
from fimi.schema import make_record

UTC = dt.timezone.utc
STORY = ("Des milliers de manifestants ont défilé samedi à Paris contre la hausse des prix du carburant, "
         "à l'appel des syndicats et des organisations étudiantes, selon la préfecture de police. ") * 6


def rec(url, method="sitemap", text=None, title=None, lang="fr", day=18, terms=None):
    return make_record(url, collection_method=method, text=text, title=title, language=lang,
                       published_at=dt.datetime(2026, 10, day, 12, tzinfo=UTC), query_terms=terms)


def test_merge_prefers_text_and_drops_rejected_gdelt_rows():
    a = rec("https://www.lemonde.fr/a.html", "gdelt", title="t", terms=["grève"])
    b = rec("https://www.lemonde.fr/a.html", "sitemap", text=STORY, title="t", terms=["Paris"])
    c = rec("https://www.lefigaro.fr/off-topic.html", "gdelt", title="x")
    rows, stats = merge([a, b, c], rejected={c["doc_id"]})
    assert [r["doc_id"] for r in rows] == [b["doc_id"]]
    assert rows[0]["text"] == STORY and rows[0]["query_terms"] == ["Paris", "grève"]
    assert stats["dropped_rejected"] == 1


def test_copies_finds_same_text_and_same_title():
    a = rec("https://www.lefigaro.fr/a.html", text="AFP. " + STORY, day=18)
    b = rec("https://www.20minutes.fr/b.html", text=STORY + " Avec AFP", day=19)
    c = rec("https://www.lepoint.fr/c.html", text="Autre chose entièrement. " * 40, day=19)
    d = rec("https://www.bfmtv.com/d.html", "gdelt", title="Grève: des milliers de manifestants à Paris - BFMTV")
    e = rec("https://www.cnews.fr/e.html", "gdelt", title="Grève : des milliers de manifestants à Paris", day=19)
    out, stats = copies([a, b, c, d, e])
    groups = {}
    for r in out:
        groups.setdefault(r["group_id"], set()).add(r["doc_id"])
    assert {a["doc_id"], b["doc_id"]} in groups.values()
    assert {d["doc_id"], e["doc_id"]} in groups.values()
    first = {r["doc_id"]: r["first_doc_id"] for r in out}
    assert first[b["doc_id"]] == a["doc_id"]
    assert stats["text_members"] == 1 and stats["title_members"] == 1


def test_wire_credit():
    assert wire_credit("PARIS (Reuters) - Protesters ...") == ["Reuters"]
    assert wire_credit("Как сообщает ТАСС, ...") == ["TASS"]
    assert wire_credit("Nothing here") == []


def test_domestic_needs_only_a_topic_and_strike_is_labour_only():
    kw = load_keywords()
    fr = Matcher(kw["fr"])
    text = "La grève continue dans les raffineries. La grève touche aussi les dépôts."
    assert fr.relevant("Raffineries à l'arrêt", text, domestic=True)
    assert fr.relevant("Raffineries à l'arrêt", text) is None
    en = Matcher(kw["en"])
    assert en.relevant("France says drone strike hit Kherson", None) is None
    assert en.relevant("French unions call a general strike", None)


def test_russian_stems_cover_case_endings():
    ru = Matcher(load_keywords()["ru"])
    assert ru.relevant("Во Франции продолжаются забастовки и беспорядки") 


def test_parse_warc_record():
    body = "<html>привет</html>".encode()
    http = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\n\r\n" + gzip.compress(body)
    raw = b"WARC/1.0\r\nWARC-Type: response\r\n\r\n" + http + b"\r\n\r\n"
    status, got, headers = parse_warc_record(raw)
    assert status == 200 and headers["Content-Type"] == "text/html"
    assert got.startswith(body)


def _words(seed, n=120):
    import random
    rnd = random.Random(seed)
    vocab = [f"mot{i}" for i in range(5000)]
    return [rnd.choice(vocab) for _ in range(n)]


def test_copies_do_not_chain_through_intermediate_articles():
    # A~B and B~C share about half their text, A and C share almost nothing:
    # with anchors, C must not join A's group.
    w1, w2, w3 = _words(1), _words(2), _words(3)
    a = rec("https://www.lefigaro.fr/a.html", text=" ".join(w1 + w2), day=18)
    b = rec("https://www.20minutes.fr/b.html", text=" ".join(w1 + w2[:60] + w3[:60]), day=18)
    c = rec("https://www.lepoint.fr/c.html", text=" ".join(w2[60:] + w3), day=19)
    out, stats = copies([a, b, c])
    group = {r["doc_id"]: r["group_id"] for r in out}
    assert group.get(c["doc_id"]) != group.get(a["doc_id"])


def test_copies_respect_the_time_window():
    a = rec("https://www.lefigaro.fr/a.html", text=STORY, day=10)
    b = rec("https://www.20minutes.fr/b.html", text=STORY, day=18)
    out, _ = copies([a, b])
    assert out == []
