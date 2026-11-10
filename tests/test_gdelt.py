import datetime as dt
import json

import pytest

from fimi.collectors.gdelt_doc import MAX_RECORDS, Collector, GdeltError, build_query
from fimi.config import Keywords, load_keywords
from fimi.validate import validate_path

KW = {"fr": Keywords(("France", "Macron"), ("grève", "pouvoir d'achat"))}


def test_build_query():
    assert build_query("fr", KW["fr"]) == '(France OR Macron) (grève OR "pouvoir d\'achat") sourcelang:french'


def test_shipped_keywords_cover_all_languages():
    from fimi.collectors.gdelt_doc import GDELT_LANG
    kws = load_keywords()
    assert set(kws) == set(GDELT_LANG)
    assert all(len(t) >= 3 for k in kws.values() for t in k.all)


def fake_api(per_hour: int):
    """Pretend GDELT has `per_hour` articles per hour; respects the 250 cap."""
    calls = []

    def fetch(params):
        calls.append(params)
        start = dt.datetime.strptime(params["startdatetime"], "%Y%m%d%H%M%S")
        end = dt.datetime.strptime(params["enddatetime"], "%Y%m%d%H%M%S")
        n = int((end - start).total_seconds() / 3600 * per_hour)
        arts = [{
            "url": f"https://www.lefigaro.fr/a/{start:%H%M}-{i}?utm_source=x",
            "title": f"t{i}", "seendate": (start + (end - start) * i / max(n, 1)).strftime("%Y%m%dT%H%M%SZ"),
            "domain": "lefigaro.fr", "language": "French",
        } for i in range(min(n, MAX_RECORDS))]
        return json.dumps({"articles": arts})

    return fetch, calls


def test_collect_day_splits_capped_windows_and_validates(tmp_path):
    fetch, calls = fake_api(per_hour=30)  # 720/day, so one day query is capped
    reg = {"lefigaro.fr": {"name": "Le Figaro", "source_type": "mainstream"}}
    col = Collector(tmp_path, fetch=fetch, keywords=KW, registry=reg)
    files = col.collect_day("fr", dt.date(2026, 10, 17))
    assert len(calls) > 1
    assert all(r.ok for r in validate_path(tmp_path / "articles", registry=reg))
    import pyarrow.parquet as pq
    t = pq.ParquetFile(files[0]).read()
    assert t.num_rows == 720
    assert set(t.column("source_type").to_pylist()) == {"mainstream"}
    assert t.column("text").null_count == t.num_rows

    # second run is served from the raw cache
    n = len(calls)
    col.collect_day("fr", dt.date(2026, 10, 17))
    assert len(calls) == n


def test_plain_text_error_is_not_cached(tmp_path):
    col = Collector(tmp_path, fetch=lambda p: "Your search contained a keyword that is too short.",
                    keywords=KW, registry={})
    with pytest.raises(GdeltError):
        col.collect_day("fr", dt.date(2026, 10, 17))
    assert not list(tmp_path.rglob("*.json"))


def test_empty_response(tmp_path):
    col = Collector(tmp_path, fetch=lambda p: "{}", keywords=KW, registry={})
    assert col.collect_day("fr", dt.date(2026, 10, 17)) == []
