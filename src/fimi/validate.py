"""Validator for article files. Run it before uploading anything to the shared store."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .config import registry_domains
from .schema import ARTICLE_SCHEMA, COLLECTION_METHODS, LANGUAGES, REQUIRED, SOURCE_TYPES
from .urls import canonicalize_url, domain_of, make_doc_id

WINDOW_START = dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)
ISO_639_1 = re.compile(r"^[a-z]{2}$")
MAX_EXAMPLES = 5


@dataclass
class Report:
    path: str
    rows: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _examples(values: list) -> str:
    shown = ", ".join(repr(v) for v in values[:MAX_EXAMPLES])
    more = f" (+{len(values) - MAX_EXAMPLES} more)" if len(values) > MAX_EXAMPLES else ""
    return shown + more


def validate_table(table: pa.Table, *, registry: dict | None = None, strict: bool = False,
                   path: str = "<table>") -> Report:
    rep = Report(path=path, rows=table.num_rows)

    missing = [n for n in ARTICLE_SCHEMA.names if n not in table.column_names]
    extra = [n for n in table.column_names if n not in ARTICLE_SCHEMA.names]
    if missing:
        rep.errors.append(f"missing columns: {missing}")
    if extra:
        rep.errors.append(f"columns not in the schema: {extra} (put derived data in a separate table)")
    if missing or extra:
        return rep
    for name in ("published_at", "collected_at"):
        typ = table.schema.field(name).type
        if not pa.types.is_timestamp(typ) or typ.tz not in ("UTC", "+00:00", "Etc/UTC"):
            rep.errors.append(f"{name} must be a UTC timestamp, got {typ}")
    if rep.errors:
        return rep
    try:
        table = table.select(ARTICLE_SCHEMA.names).cast(ARTICLE_SCHEMA)
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError) as e:
        rep.errors.append(f"column types do not match the schema: {e}")
        return rep

    for name in REQUIRED:
        nulls = table.column(name).null_count
        if nulls:
            rep.errors.append(f"{name}: {nulls} null values in a required column")

    rows = table.to_pylist()

    def check(cond, msg, level="errors"):
        bad = [r for r in rows if r[cond[0]] is not None and not cond[1](r)]
        if bad:
            getattr(rep, level).append(f"{msg}: {len(bad)} rows, e.g. {_examples([r[cond[0]] for r in bad])}")

    check(("source_type", lambda r: r["source_type"] in SOURCE_TYPES), f"source_type not in {SOURCE_TYPES}")
    check(("collection_method", lambda r: r["collection_method"] in COLLECTION_METHODS),
          f"collection_method not in {COLLECTION_METHODS}")
    check(("canonical_url", lambda r: canonicalize_url(r["canonical_url"]) == r["canonical_url"]),
          "canonical_url is not in canonical form (use fimi.urls.canonicalize_url)")
    check(("doc_id", lambda r: r["canonical_url"] is None or r["doc_id"] == make_doc_id(r["canonical_url"])),
          "doc_id is not sha1(canonical_url)")
    check(("source_domain", lambda r: r["canonical_url"] is None or r["source_domain"] == domain_of(r["canonical_url"])),
          "source_domain does not match canonical_url")
    check(("language", lambda r: bool(ISO_639_1.match(r["language"]))), "language is not an ISO 639-1 code")
    check(("language", lambda r: not ISO_639_1.match(r["language"]) or r["language"] in LANGUAGES),
          f"language outside the study's {LANGUAGES}", "warnings")
    now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    check(("published_at", lambda r: WINDOW_START <= r["published_at"] <= now),
          f"published_at outside {WINDOW_START.date()} to today", "warnings")

    if table.num_rows:
        counts = pc.value_counts(table.column("doc_id"))
        dups = [c["values"] for c in counts.to_pylist() if c["counts"] > 1]
        if dups:
            rep.errors.append(f"duplicate doc_id within the file: {len(dups)}, e.g. {_examples(dups)}")

    nulls = table.column("published_at").null_count
    if nulls:
        rep.warnings.append(f"published_at: {nulls} rows without a date (timing analysis cannot use them)")

    if registry is not None:
        unknown = sorted({r["source_domain"] for r in rows} - registry_domains(registry))
        if unknown:
            msg = f"source_domain not in the source registry: {len(unknown)} domains, e.g. {_examples(unknown)}"
            (rep.errors if strict else rep.warnings).append(msg)
    return rep


def validate_path(path: str | Path, **kw) -> list[Report]:
    """Validate one Parquet file, or every ``*.parquet`` under a folder."""
    p = Path(path)
    files = sorted(p.rglob("*.parquet")) if p.is_dir() else [p]
    reports = []
    for f in files:
        try:
            # read the file alone, not as a hive dataset, so partition folders do not add columns
            table = pq.ParquetFile(f).read()
        except Exception as e:  # noqa: BLE001 - report any unreadable file
            reports.append(Report(path=str(f), errors=[f"cannot read: {e}"]))
            continue
        reports.append(validate_table(table, path=str(f), **kw))
    return reports
