"""The shared article record (contract 1 of 3 from the work-split doc).

Collectors write Parquet files with exactly these columns. Derived data
(relevance, embeddings, translations, frame matches) goes in separate tables
keyed on ``doc_id`` so collectors never rewrite their files.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Iterable

import pyarrow as pa

from .urls import canonicalize_url, domain_of, make_doc_id

LANGUAGES = ("fr", "en", "de", "es", "it", "pl", "uk", "ru")

SOURCE_TYPES = (
    "wire", "mainstream", "regional", "tabloid", "partisan", "fringe",
    "intl_broadcaster",  # state-funded broadcasters aimed abroad: France 24, DW, BBC Russian, RFE/RL
    "state_foreign",  # non-EU state media in our languages: Al Jazeera, TRT, CGTN, HispanTV, APS
    "exile",  # independent Russian-language outlets based abroad
    "factcheck",  # fact-checkers and trackers: a validation set, not news coverage
    "fimi_known",  # sites attributed to a foreign information operation (Pravda / Portal Kombat network)
    "amplifier",  # foreign partisan outlets that amplified the protests (Breitbart, GB News): not FIMI
    "official",  # government statements: foreign ministries and embassies
    "unknown",
)
"""``unknown`` is for domains an aggregator found that the registry does not
classify yet. Everything else comes from the source registry."""

COLLECTION_METHODS = ("gdelt", "mediacloud", "ccnews", "rss", "sitemap", "html", "api", "telegram")

TS = pa.timestamp("us", tz="UTC")

ARTICLE_SCHEMA = pa.schema([
    pa.field("doc_id", pa.string(), nullable=False),
    pa.field("url", pa.string(), nullable=False),
    pa.field("canonical_url", pa.string(), nullable=False),
    pa.field("source_domain", pa.string(), nullable=False),
    pa.field("source_name", pa.string()),
    pa.field("source_type", pa.string(), nullable=False),
    pa.field("language", pa.string()),
    pa.field("published_at", TS),
    pa.field("collected_at", TS, nullable=False),
    pa.field("title", pa.string()),
    pa.field("text", pa.string()),
    pa.field("author", pa.string()),
    pa.field("collection_method", pa.string(), nullable=False),
    pa.field("raw_path", pa.string()),
    pa.field("query_terms", pa.list_(pa.string())),
])

REQUIRED = [f.name for f in ARTICLE_SCHEMA if not f.nullable]


def make_record(url: str, *, collection_method: str, collected_at: dt.datetime | None = None,
                source_type: str = "unknown", **fields: Any) -> dict[str, Any]:
    """Build one article dict with ``doc_id``, ``canonical_url`` and ``source_domain`` filled in."""
    canonical = canonicalize_url(url)
    rec: dict[str, Any] = {name: None for name in ARTICLE_SCHEMA.names}
    rec.update(
        doc_id=make_doc_id(canonical),
        url=url,
        canonical_url=canonical,
        source_domain=domain_of(canonical),
        source_type=source_type,
        collected_at=collected_at or dt.datetime.now(dt.timezone.utc),
        collection_method=collection_method,
    )
    unknown = set(fields) - set(ARTICLE_SCHEMA.names)
    if unknown:
        raise KeyError(f"not in the article schema: {sorted(unknown)}")
    rec.update(fields)
    return rec


def to_table(records: Iterable[dict[str, Any]]) -> pa.Table:
    return pa.Table.from_pylist(list(records), schema=ARTICLE_SCHEMA)
