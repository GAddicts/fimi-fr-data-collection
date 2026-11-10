"""Convert Veronika's Exorde exports (gzipped JSONL, 46 fields) into Parquet.

These are social media posts (X, YouTube, TikTok, Threads, Reddit, Instagram,
Bluesky, 4chan, Mastodon), not news. They are the side we match news against,
so they get their own ``POST_SCHEMA`` and folder instead of the article schema:

    <out>/social/exorde/lang=<fr|en>/date=<YYYY-MM-DD>/<source file stem>.parquet

What the conversion does:

- ``post_id = sha1(canonical url)``, same rule as ``doc_id`` for articles.
- Timestamps are read as UTC (the export's manifest states UTC).
- ``analysis_classification_label`` is lowercased (the export mixes
  ``Politics`` and ``politics``).
- ``summary`` (a JSON string with keys that vary by platform) is parsed for
  likes, comments, followers, verified and doc type; the rest is kept as is.
- **Personal data:** ``username``, ``userprofile_url`` and ``location`` are
  dropped unless ``keep_pii=True``. ``author`` is already a hash and is kept
  as ``author_hash``. Never commit these files to git.
- Duplicate URLs across files (about 1.5% of rows) are dropped at load time by
  ``load_posts(dedup=True)``, keeping the latest ``collected_at``.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import re
from pathlib import Path
from typing import Any, Iterator

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq

from ..urls import canonicalize_url, make_doc_id

UTC = dt.timezone.utc
TS = pa.timestamp("ms", tz="UTC")

EMOTIONS = (
    "admiration", "anger", "annoyance", "approval", "caring", "confusion",
    "curiosity", "desire", "disappointment", "disapproval", "disgust", "embarrassment",
    "excitement", "fear", "gratitude", "grief", "joy", "love", "nervousness", "neutral",
    "optimism", "pride", "realization", "relief", "remorse", "sadness", "surprise",
)

POST_SCHEMA = pa.schema(
    [
        pa.field("post_id", pa.string(), nullable=False),
        pa.field("url", pa.string(), nullable=False),
        pa.field("platform", pa.string(), nullable=False),
        pa.field("external_id", pa.string()),
        pa.field("external_parent_id", pa.string()),
        pa.field("doc_type", pa.string()),
        pa.field("language", pa.string()),
        pa.field("created_at", TS),
        pa.field("collected_at", TS),
        pa.field("title", pa.string()),
        pa.field("text", pa.string()),
        pa.field("author_hash", pa.string()),
        pa.field("likes", pa.int64()),
        pa.field("comment_count", pa.int64()),
        pa.field("user_followers", pa.int64()),
        pa.field("is_verified", pa.bool_()),
        pa.field("topic_label", pa.string()),
        pa.field("topic_score", pa.float32()),
        pa.field("language_score", pa.float32()),
        pa.field("sentiment", pa.float32()),
        *[pa.field(f"emotion_{e}", pa.float32()) for e in EMOTIONS],
        pa.field("top_keywords", pa.list_(pa.string())),
        pa.field("summary_json", pa.string()),
        pa.field("export_part", pa.string()),
        pa.field("source_file", pa.string()),
    ]
)
PII_FIELDS = (
    pa.field("username", pa.string()),
    pa.field("userprofile_url", pa.string()),
    pa.field("location", pa.string()),
)


def _ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    s = s.strip().replace("T", " ").rstrip("Z")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except ValueError:
            pass
    return None


def _int(v: Any) -> int | None:
    if v in (None, ""):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    return None


def _float(v: Any) -> float | None:
    return None if v in (None, "") else float(v)


def convert_row(r: dict, *, keep_pii: bool = False, part: str | None = None,
                source_file: str | None = None) -> dict[str, Any]:
    try:
        summary = json.loads(r.get("summary") or "{}")
        if not isinstance(summary, dict):
            summary = {}
    except json.JSONDecodeError:
        summary = {}
    url = r["url"]
    label = r.get("analysis_classification_label")
    out = {
        "post_id": make_doc_id(canonicalize_url(url)),
        "url": url,
        "platform": (r.get("domain") or "").lower(),
        "external_id": r.get("external_id") or None,
        "external_parent_id": r.get("external_parent_id") or None,
        "doc_type": summary.get("doc_type") or None,
        "language": r.get("language") or None,
        "created_at": _ts(r.get("created_at")),
        "collected_at": _ts(r.get("collected_at")),
        "title": r.get("title") or None,
        "text": r.get("raw_content") or None,
        "author_hash": r.get("author") or None,
        "likes": _int(summary.get("likes")),
        "comment_count": _int(summary.get("comment_count")),
        "user_followers": _int(summary.get("user_followers_count")),
        "is_verified": _bool(summary.get("is_verified")),
        "topic_label": label.strip().lower() if label else None,
        "topic_score": _float(r.get("analysis_classification_score")),
        "language_score": _float(r.get("analysis_language_score")),
        "sentiment": _float(r.get("analysis_sentiment")),
        "top_keywords": r.get("analysis_top_keywords") or None,
        "summary_json": r.get("summary") or None,
        "export_part": part,
        "source_file": source_file,
    }
    for e in EMOTIONS:
        out[f"emotion_{e}"] = _float(r.get(f"analysis_emotion_{e}"))
    if keep_pii:
        for f in PII_FIELDS:
            out[f.name] = r.get(f.name) or None
    return out


def schema(keep_pii: bool = False) -> pa.Schema:
    return pa.schema(list(POST_SCHEMA) + (list(PII_FIELDS) if keep_pii else []))


def read_manifest(path: str | Path) -> dict[str, str]:
    """Map file name -> export part (``local`` or ``en``) from MANIFEST.md."""
    parts = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        m = re.match(r"\|\s*keyword\|(\w+)\|.*?\|\s*(\S+\.jsonl\.gz)\s*\|", line)
        if m:
            parts[m.group(2)] = m.group(1)
    return parts


def iter_rows(path: str | Path) -> Iterator[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def convert_file(src: str | Path, out: str | Path, *, part: str | None = None,
                 keep_pii: bool = False, overwrite: bool = False) -> list[Path]:
    """Convert one export file. Output is split by language and UTC day of ``created_at``."""
    src = Path(src)
    stem = src.name.removesuffix(".jsonl.gz")
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in iter_rows(src):
        rec = convert_row(r, keep_pii=keep_pii, part=part, source_file=src.name)
        day = rec["created_at"].date().isoformat() if rec["created_at"] else "undated"
        groups.setdefault((rec["language"] or "und", day), []).append(rec)
    sch = schema(keep_pii)
    written = []
    for (lang, day), recs in sorted(groups.items()):
        p = Path(out) / "social" / "exorde" / f"lang={lang}" / f"date={day}" / f"{stem}.parquet"
        if p.exists() and not overwrite:
            written.append(p)
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".parquet.tmp")
        pq.write_table(pa.Table.from_pylist(recs, schema=sch), tmp, compression="zstd")
        tmp.replace(p)
        written.append(p)
    return written


def convert_dir(src_dir: str | Path, out: str | Path, **kw) -> list[Path]:
    src_dir = Path(src_dir)
    manifest = src_dir / "MANIFEST.md"
    parts = read_manifest(manifest) if manifest.exists() else {}
    files = []
    for f in sorted(src_dir.glob("*.jsonl.gz")):
        files += convert_file(f, out, part=parts.get(f.name), **kw)
    return files


def load_posts(root: str | Path, *, dedup: bool = True, columns: list[str] | None = None,
               filter=None) -> pa.Table:
    """Read converted posts as one table (hive partitions add ``lang`` and ``date``)."""
    dset = ds.dataset(Path(root) / "social" / "exorde", format="parquet", partitioning="hive")
    cols = None
    if columns is not None:
        cols = list(dict.fromkeys(columns + (["post_id", "collected_at"] if dedup else [])))
    t = dset.to_table(columns=cols, filter=filter)
    if not dedup or t.num_rows == 0:
        return t
    t = t.sort_by([("post_id", "ascending"), ("collected_at", "descending")])
    ids = t.column("post_id")
    keep = pc.not_equal(ids.slice(1), ids.slice(0, len(ids) - 1))
    mask = pa.concat_arrays([pa.array([True])] + [c for c in keep.chunks]) if len(ids) > 1 else pa.array([True])
    return t.filter(mask)
