"""Writing article files in the agreed layout.

Layout: ``<root>/articles/source_type=<type>/date=<YYYY-MM-DD>/<name>.parquet``
where ``date`` is the UTC publication date (``undated`` if unknown). The root
is a local folder for now; it becomes the shared bucket once one is agreed.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

import pyarrow.parquet as pq

from .schema import to_table


def partition_of(rec: dict[str, Any]) -> tuple[str, str]:
    ts = rec.get("published_at")
    return rec["source_type"], ts.date().isoformat() if ts else "undated"


def write_articles(records: Iterable[dict[str, Any]], root: str | Path, name: str) -> list[Path]:
    """Write records into partition folders. ``name`` must be unique per run
    (e.g. ``gdelt-fr-20261017``) so reruns overwrite instead of duplicating."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        groups[partition_of(rec)].append(rec)
    written = []
    for (stype, day), recs in sorted(groups.items()):
        out = Path(root) / "articles" / f"source_type={stype}" / f"date={day}" / f"{name}.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(to_table(recs), out)
        written.append(out)
    return written
