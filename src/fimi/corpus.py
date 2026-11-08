"""Merge the collectors' output into one corpus, and find wire copies.

``fimi corpus`` reads every ``articles/**/*.parquet`` under the given roots
(default ``data`` and ``data/gdelt``) and writes:

- ``<out>/articles.parquet``: one row per ``doc_id``. When several collectors
  have the same article, the row with text wins, then a direct fetch over a
  GDELT row; ``query_terms`` are merged. GDELT rows that the direct collector
  fetched and found off-topic (``direct/rejected.txt``) are dropped.
- ``<out>/copies.parquet``: groups of articles that carry the same story,
  one row per member: ``doc_id, group_id, group_size, kind, first_doc_id``
  (the earliest member), plus ``wire_credit`` (agencies the text credits).

Copy detection, from strict to loose:

- ``text``: same language, near-identical body (MinHash on word 5-grams,
  Jaccard >= 0.5). Catches AFP/Reuters/dpa copy run by several outlets.
- ``title``: same language, same normalized title within 3 days (rows
  without text, mostly GDELT titles).
- ``crosslang``: different languages, titles with the same meaning within
  2 days, from a multilingual sentence-embedding model (optional; needs
  ``pip install sentence-transformers``, run with ``--crosslang``).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .collectors.direct.match import normalize
from .schema import to_table

log = logging.getLogger(__name__)

WIRES = {
    "AFP": r"\bAFP\b|Agence France[- ]Presse",
    "Reuters": r"\bReuters\b|Рейтер",
    "AP": r"\bAssociated Press\b|\(AP\)",
    "dpa": r"\bdpa\b",
    "EFE": r"\bEFE\b",
    "ANSA": r"\bANSA\b",
    "Europa Press": r"Europa Press",
    "PAP": r"\bPAP\b",
    "TASS": r"\bTASS\b|ТАСС",
    "RIA Novosti": r"РИА Новости|RIA Novosti",
    "Interfax": r"Interfax|Интерфакс|Інтерфакс",
    "Ukrinform": r"Ukrinform|Укрінформ",
    "UNIAN": r"\bUNIAN\b|УНІАН",
    "Xinhua": r"Xinhua|Синьхуа",
    "Anadolu": r"Anadolu",
}
_WIRE_RX = {k: re.compile(v) for k, v in WIRES.items()}


def wire_credit(text: str | None) -> list[str]:
    """Agencies credited in the first and last 600 characters (bylines and footers)."""
    if not text:
        return []
    probe = text[:600] + " " + text[-600:]
    return [k for k, rx in _WIRE_RX.items() if rx.search(probe)]


# ---- merge ------------------------------------------------------------------

def read_rows(roots: list[Path]) -> list[dict]:
    rows = []
    for root in roots:
        for f in sorted((root / "articles").rglob("*.parquet")):
            rows += pq.ParquetFile(f).read().to_pylist()  # one file at a time: partitions differ
    return rows


def _rank(r: dict) -> tuple:
    return (bool(r.get("text")), r["collection_method"] != "gdelt", len(r.get("text") or ""))


def merge(rows: list[dict], rejected: set[str]) -> tuple[list[dict], dict]:
    by_id: dict[str, dict] = {}
    terms: dict[str, set] = {}
    stats = {"rows_in": len(rows), "dropped_rejected": 0}
    for r in rows:
        terms.setdefault(r["doc_id"], set()).update(r.get("query_terms") or [])
        cur = by_id.get(r["doc_id"])
        if cur is None or _rank(r) > _rank(cur):
            by_id[r["doc_id"]] = r
    out = []
    for doc_id, r in by_id.items():
        if doc_id in rejected and not r.get("text"):
            stats["dropped_rejected"] += 1
            continue
        out.append(dict(r, query_terms=sorted(terms[doc_id]) or None))
    out.sort(key=lambda r: (r["published_at"] or dt.datetime.max.replace(tzinfo=dt.timezone.utc), r["doc_id"]))
    stats["rows_out"] = len(out)
    return out, stats


# ---- copies -----------------------------------------------------------------

class _UF:
    def __init__(self):
        self.p: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def _shingles(text: str, n: int = 5, limit: int = 1500) -> set[int]:
    words = re.findall(r"\w+", normalize(text))[:limit]
    return {int.from_bytes(hashlib.blake2b(" ".join(words[i:i + n]).encode(), digest_size=4).digest(), "big") >> 1
            for i in range(max(1, len(words) - n + 1))}


PERMS, BANDS = 64, 16
_P = (1 << 31) - 1  # 31-bit values keep a*h+b inside int64


def _coeffs():
    import numpy as np
    a = [int.from_bytes(hashlib.blake2b(f"a{i}".encode(), digest_size=4).digest(), "big") % _P | 1 for i in range(PERMS)]
    b = [int.from_bytes(hashlib.blake2b(f"b{i}".encode(), digest_size=4).digest(), "big") % _P for i in range(PERMS)]
    return np.array(a, dtype=np.int64)[:, None], np.array(b, dtype=np.int64)[:, None]


def _minhash(sh: set[int], coeffs) -> tuple[int, ...]:
    import numpy as np
    a, b = coeffs
    h = np.fromiter(sh, dtype=np.int64, count=len(sh))[None, :]
    return tuple(((a * h + b) % _P).min(axis=1).tolist())


def text_copies(rows: list[dict], uf: _UF, kinds: dict, threshold: float = 0.5) -> int:
    sets, buckets = {}, {}
    coeffs = _coeffs()
    for r in rows:
        if not r.get("text") or len(r["text"]) < 300:
            continue
        sh = _shingles(r["text"])
        sets[r["doc_id"]] = sh
        sig = _minhash(sh, coeffs)
        rows_per = PERMS // BANDS
        for b in range(BANDS):
            key = (r.get("language"), b, tuple(sig[b * rows_per:(b + 1) * rows_per]))
            buckets.setdefault(key, []).append(r["doc_id"])
    pairs = 0
    seen = set()
    for ids in buckets.values():
        for i in range(1, len(ids)):
            a, b = ids[0], ids[i]
            if (a, b) in seen or uf.find(a) == uf.find(b):
                continue
            seen.add((a, b))
            sa, sb = sets[a], sets[b]
            if len(sa & sb) / len(sa | sb) >= threshold:
                uf.union(a, b)
                kinds.setdefault(a, "text"); kinds.setdefault(b, "text")
                pairs += 1
    return pairs


def _title_key(title: str | None) -> str | None:
    if not title:
        return None
    t = re.sub(r"\s+[-|–—]\s+[^-|–—]{2,40}$", "", title)  # " - Le Figaro"
    t = " ".join(re.findall(r"\w+", normalize(t)))
    return t if len(t) >= 25 else None


def title_copies(rows: list[dict], uf: _UF, kinds: dict, days: int = 3) -> int:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        k = _title_key(r.get("title"))
        if k:
            groups.setdefault((r.get("language"), k), []).append(r)
    n = 0
    for g in groups.values():
        g = [r for r in g if r["published_at"]]
        g.sort(key=lambda r: r["published_at"])
        for a, b in zip(g, g[1:]):
            if (b["published_at"] - a["published_at"]).days <= days and a["source_domain"] != b["source_domain"]:
                uf.union(a["doc_id"], b["doc_id"])
                kinds.setdefault(a["doc_id"], "title"); kinds.setdefault(b["doc_id"], "title")
                n += 1
    return n


def crosslang_copies(rows: list[dict], uf: _UF, kinds: dict, threshold: float = 0.88, days: int = 2,
                     model_name: str = "paraphrase-multilingual-MiniLM-L12-v2") -> int:
    from sentence_transformers import SentenceTransformer
    import numpy as np
    rs = [r for r in rows if r.get("title") and r["published_at"]]
    if not rs:
        return 0
    model = SentenceTransformer(model_name)
    emb = model.encode([r["title"] for r in rs], batch_size=128, normalize_embeddings=True, show_progress_bar=False)
    t = np.array([r["published_at"].timestamp() for r in rs])
    order = np.argsort(t)
    n = 0
    window = days * 86400
    j0 = 0
    for ii, i in enumerate(order):
        while t[order[j0]] < t[i] - window:
            j0 += 1
        cand = order[j0:ii]
        if not len(cand):
            continue
        sims = emb[cand] @ emb[i]
        for j, s in zip(cand, sims):
            if s >= threshold and rs[j]["language"] != rs[i]["language"]:
                uf.union(rs[i]["doc_id"], rs[j]["doc_id"])
                kinds.setdefault(rs[i]["doc_id"], "crosslang"); kinds.setdefault(rs[j]["doc_id"], "crosslang")
                n += 1
    return n


COPY_SCHEMA = pa.schema([
    ("doc_id", pa.string()), ("group_id", pa.string()), ("group_size", pa.int32()),
    ("kind", pa.string()), ("first_doc_id", pa.string()), ("wire_credit", pa.list_(pa.string())),
])


def copies(rows: list[dict], crosslang: bool = False) -> tuple[list[dict], dict]:
    uf, kinds = _UF(), {}
    stats = {"text_pairs": text_copies(rows, uf, kinds), "title_pairs": title_copies(rows, uf, kinds)}
    if crosslang:
        stats["crosslang_pairs"] = crosslang_copies(rows, uf, kinds)
    by_id = {r["doc_id"]: r for r in rows}
    groups: dict[str, list[str]] = {}
    for d in kinds:
        groups.setdefault(uf.find(d), []).append(d)
    out = []
    far = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    for gid, members in groups.items():
        first = min(members, key=lambda d: (by_id[d]["published_at"] or far, d))
        for d in members:
            out.append({"doc_id": d, "group_id": gid, "group_size": len(members), "kind": kinds[d],
                        "first_doc_id": first, "wire_credit": wire_credit(by_id[d].get("text")) or None})
    stats["groups"] = len(groups)
    stats["articles_in_groups"] = len(out)
    stats["credited"] = sum(1 for r in rows if wire_credit(r.get("text")))
    return out, stats


def build(roots: list[str | Path], out: str | Path, crosslang: bool = False) -> dict:
    roots = [Path(r) for r in roots]
    out = Path(out)
    rejected: set[str] = set()
    for root in roots:
        f = root / "direct" / "rejected.txt"
        if f.exists():
            rejected |= set(f.read_text().split())
    rows, stats = merge(read_rows(roots), rejected)
    out.mkdir(parents=True, exist_ok=True)
    pq.write_table(to_table(rows), out / "articles.parquet")
    cp, cstats = copies(rows, crosslang)
    pq.write_table(pa.Table.from_pylist(cp, schema=COPY_SCHEMA), out / "copies.parquet")
    stats.update(cstats)
    return stats
