import gzip
import json

from fimi.social.exorde import EMOTIONS, POST_SCHEMA, convert_dir, convert_row, load_posts, read_manifest
from fimi.urls import canonicalize_url, make_doc_id


def raw(url="https://www.instagram.com/p/X/c/1/", created="2026-10-18 00:02:31.000",
        collected="2026-10-18 15:36:48.466", lang="en", **kw):
    r = {
        "created_at": created, "title": None,
        "summary": '{"likes":"3","comment_count":"","is_verified":"False","doc_type":"comment"}',
        "raw_content": "Les casseurs.", "author": "aaf1b980", "username": "someone",
        "userprofile_url": None, "location": "Paris", "external_id": "1", "external_parent_id": None,
        "domain": "instagram.com", "url": url, "language": lang,
        "analysis_classification_label": "Politics", "analysis_classification_score": 0.75,
        "analysis_language_score": 1, "analysis_sentiment": -0.67,
        "analysis_top_keywords": ["les casseurs"], "collected_at": collected,
    }
    r.update({f"analysis_emotion_{e}": 0.01 for e in EMOTIONS})
    r.update(kw)
    return r


def test_row_mapping_drops_pii_and_normalises():
    rec = convert_row(raw())
    assert rec["post_id"] == make_doc_id(canonicalize_url(rec["url"]))
    assert rec["topic_label"] == "politics"
    assert rec["likes"] == 3 and rec["comment_count"] is None and rec["is_verified"] is False
    assert rec["doc_type"] == "comment"
    assert rec["created_at"].isoformat() == "2026-10-18T00:02:31+00:00"
    assert "username" not in rec and "location" not in rec
    assert set(rec) == set(POST_SCHEMA.names)
    assert convert_row(raw(), keep_pii=True)["username"] == "someone"


def test_bad_summary_is_tolerated():
    assert convert_row(raw(summary="not json"))["likes"] is None
    assert convert_row(raw(summary=None))["doc_type"] is None


def test_convert_dir_partitions_and_dedups(tmp_path):
    src = tmp_path / "fr"
    src.mkdir()
    rows = [raw(), raw(url="https://x.com/a/status/2", domain="x.com", created="2026-10-19 10:00:00.000", lang="fr"),
            raw(collected="2026-10-19 00:00:00.000")]  # same URL as row 1, collected later
    with gzip.open(src / "20261103T1_abc.jsonl.gz", "wt") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)
    (src / "MANIFEST.md").write_text(
        "| keyword|en|2026-10-18 00:00:00|2026-10-19 00:00:00|rt=none | en | 3 | abc | 20261103T1_abc.jsonl.gz | x |\n")
    assert read_manifest(src / "MANIFEST.md") == {"20261103T1_abc.jsonl.gz": "en"}

    files = convert_dir(src, tmp_path / "out")
    rel = sorted(str(f.relative_to(tmp_path / "out")) for f in files)
    assert rel == ["social/exorde/lang=en/date=2026-10-18/20261103T1_abc.parquet",
                   "social/exorde/lang=fr/date=2026-10-19/20261103T1_abc.parquet"]

    t = load_posts(tmp_path / "out")
    assert t.num_rows == 2
    kept = [r for r in t.to_pylist() if "instagram" in r["url"]][0]
    assert kept["collected_at"].day == 19 and kept["export_part"] == "en"
    assert load_posts(tmp_path / "out", dedup=False).num_rows == 3
