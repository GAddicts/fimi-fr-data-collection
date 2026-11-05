import datetime as dt

import pyarrow as pa
import pyarrow.parquet as pq

from fimi.schema import make_record, to_table
from fimi.storage import write_articles
from fimi.validate import validate_path, validate_table

T = dt.datetime(2026, 10, 17, 9, 12, tzinfo=dt.timezone.utc)


def rec(url="https://www.lemonde.fr/a.html", **kw):
    kw.setdefault("published_at", T)
    kw.setdefault("language", "fr")
    return make_record(url, collection_method="rss", source_type="mainstream", **kw)


def test_good_rows_pass():
    rep = validate_table(to_table([rec(), rec("https://lefigaro.fr/b")]), registry={"lemonde.fr": {}, "lefigaro.fr": {}})
    assert rep.ok and not rep.warnings, rep


def test_bad_values_are_errors():
    r = rec()
    r["doc_id"] = "0" * 40
    r["source_type"] = "blog"
    r["language"] = "French"
    rep = validate_table(to_table([r, rec()]))
    joined = " ".join(rep.errors)
    for needle in ("doc_id is not sha1", "source_type", "ISO 639-1"):
        assert needle in joined


def test_duplicates_and_missing_columns():
    assert "duplicate doc_id" in " ".join(validate_table(to_table([rec(), rec()])).errors)
    t = to_table([rec()]).drop_columns(["query_terms"])
    assert "missing columns" in validate_table(t).errors[0]


def test_unregistered_domain_warns_or_fails():
    t = to_table([rec("https://unknown-site.example/x")])
    assert validate_table(t, registry={}).ok
    assert not validate_table(t, registry={}, strict=True).ok


def test_out_of_window_and_scope_warn():
    t = to_table([rec(published_at=dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc), language="nl")])
    rep = validate_table(t)
    assert rep.ok and len(rep.warnings) == 2


def test_naive_timestamps_rejected(tmp_path):
    t = to_table([rec()]).set_column(7, "published_at", pa.array([dt.datetime(2026, 10, 17)], pa.timestamp("us")))
    pq.write_table(t, tmp_path / "x.parquet")
    (r,) = validate_path(tmp_path)
    assert not r.ok


def test_storage_layout_roundtrip(tmp_path):
    files = write_articles([rec(), rec("https://x.fr/1", published_at=None)], tmp_path, "test")
    rel = sorted(str(f.relative_to(tmp_path)) for f in files)
    assert rel == ["articles/source_type=mainstream/date=2026-10-17/test.parquet",
                   "articles/source_type=mainstream/date=undated/test.parquet"]
    assert all(r.ok for r in validate_path(tmp_path))


def test_registry_lookup_by_path_prefix():
    from fimi.config import load_registry, lookup_source
    reg = load_registry()
    assert lookup_source(reg, "https://dw.com/ru/frantsiya/a-1")["name"] == "DW (RU)"
    assert lookup_source(reg, "https://dw.com/de/frankreich/a-2")["name"] == "DW (DE)"
    assert lookup_source(reg, "https://dw.com/en/x") is None
    assert lookup_source(reg, "https://lemonde.fr/politique/x.html")["name"] == "Le Monde"
    assert lookup_source(reg, "https://bbc.com/russian/articles/x")["language"] == "ru"
    assert lookup_source(reg, "https://bbc.com/news/world-europe-1")["language"] == "en"
    from fimi.schema import SOURCE_TYPES
    assert all(r["source_type"] in SOURCE_TYPES and r["source_type"] != "unknown" for r in reg.values())
    assert len({(r["domain"], r["path_prefix"]) for r in reg.values()}) == len(reg)
