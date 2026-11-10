import datetime as dt
import io
import zipfile

import pyarrow.parquet as pq
import pytest

pytest.importorskip("lxml")

from fimi.collectors.gdelt_gkg import GkgCollector, parse_gkg, slots
from fimi.validate import validate_path


def gkg_line(url, domain, title, ts="20261018093000"):
    cols = [""] * 27
    cols[0], cols[1], cols[2], cols[3], cols[4] = f"{ts}-1", ts, "1", domain, url
    cols[26] = f"<PAGE_LINKS></PAGE_LINKS><PAGE_TITLE>{title}</PAGE_TITLE>"
    return "\t".join(cols)


def zipped(lines):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.gkg.csv", "\n".join(lines))
    return buf.getvalue()


class FakeHttp:
    def __init__(self, files):
        self.files, self.headers, self.calls = files, {}, []

    def get(self, url, timeout):
        self.calls.append(url)
        name = url.rsplit("/", 1)[-1]

        class R:
            pass
        r = R()
        r.status_code = 200 if name in self.files else 404
        r.ok = r.status_code == 200
        r.content = self.files.get(name, b"")
        return r


def test_parse_and_collect(tmp_path):
    lines = [
        gkg_line("https://www.lemonde.fr/politique/article/2026/10/18/greve-generale_1.html", "lemonde.fr",
                 "Grève générale : la France à l'arrêt"),
        gkg_line("https://www.lemonde.fr/culture/article/2026/10/18/expo_2.html", "lemonde.fr", "Une exposition à Paris"),
        gkg_line("https://www.dw.com/ru/frantsiia-protesty/a-1", "dw.com", "Франция: протесты против Макрона"),
        gkg_line("https://unknown.example/x", "unknown.example", "France protest"),
    ]
    assert parse_gkg("\n".join(lines).encode())[0]["title"].startswith("Grève")
    files = {"20261018093000.gkg.csv.zip": zipped(lines)}
    col = GkgCollector(tmp_path, session=FakeHttp(files), pause=0)
    col.collect(dt.date(2026, 10, 18), dt.date(2026, 10, 18))
    rows = [r for f in (tmp_path / "articles").rglob("*.parquet") for r in pq.ParquetFile(f).read().to_pylist()]
    urls = {r["canonical_url"]: r for r in rows}
    assert "https://lemonde.fr/politique/article/2026/10/18/greve-generale_1.html" in urls
    assert not any("expo" in u or "unknown" in u for u in urls)
    dw = urls["https://dw.com/ru/frantsiia-protesty/a-1"]
    assert dw["language"] == "ru" and dw["collection_method"] == "gdelt"
    assert all(r.ok for r in validate_path(tmp_path / "articles"))
    # a finished day is not fetched again
    http2 = FakeHttp(files)
    GkgCollector(tmp_path, session=http2, pause=0).collect(dt.date(2026, 10, 18), dt.date(2026, 10, 18))
    assert http2.calls == []


def test_slots():
    s = slots(dt.date(2026, 9, 1))
    assert len(s) == 96 and s[0] == "20260901000000" and s[-1] == "20260901234500"


def test_titles_unescaped_and_podcasts_dropped(tmp_path):
    from fimi.collectors.gdelt_gkg import clean
    assert clean("Francia, &amp;#xBF;un Estado fallido?") == "Francia, ¿un Estado fallido?"
    lines = [gkg_line("https://www.radiofrance.fr/franceinter/podcasts/x/greve-en-france-1", "radiofrance.fr",
                      "Grève en France")]
    col = GkgCollector(tmp_path, session=FakeHttp({"20261018093000.gkg.csv.zip": zipped(lines)}), pause=0)
    col.collect(dt.date(2026, 10, 18), dt.date(2026, 10, 18))
    rows = [r for f in (tmp_path / "articles").rglob("*.parquet") for r in pq.ParquetFile(f).read().to_pylist()]
    assert rows == []


def test_keep_matches_registered_subdomain_when_gkg_reports_parent(tmp_path):
    registry = {"french.news.cn": {"domain": "french.news.cn", "path_prefix": "", "language": "fr",
                                   "country": "CN", "source_type": "state_foreign", "name": "Xinhua"}}
    from fimi.config import Keywords
    kw = {"fr": Keywords(("France",), ("grève",))}
    col = GkgCollector(tmp_path, registry=registry, keywords=kw, session=FakeHttp({}))
    row = {"url": "https://french.news.cn/20261019/abc/c.htm", "domain": "news.cn",
           "seen": dt.datetime(2026, 10, 19, tzinfo=dt.timezone.utc), "title": "Grève en France"}
    assert col.keep(row)["source_type"] == "state_foreign"
    assert col.keep({**row, "url": "https://other.news.cn/20261019/abc/c.htm"}) is None
