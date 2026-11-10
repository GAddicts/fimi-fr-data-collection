"""Merge the collectors' output into one corpus, and find wire copies.

``fimi corpus`` reads every ``articles/**/*.parquet`` under the given roots
(default ``data`` and ``data/gdelt``) and writes:

- ``<out>/articles.parquet``: one row per ``doc_id``. When several collectors
  have the same article, the row with text wins, then a direct fetch over a
  GDELT row; ``query_terms`` are merged. GDELT rows that the direct collector
  fetched and found off-topic (``direct/rejected.txt``) are dropped.
- ``<out>/doc_meta.parquet``: per-article quality flags from ``fimi.quality``
  (where the publication time comes from, text status, page kind, detected
  language). ``published_at`` and ``text`` in ``articles.parquet`` are the
  corrected values.
- ``<out>/copies.parquet``: groups of articles that carry the same story,
  one row per member: ``doc_id, group_id, group_size, group_outlets, kind,
  first_doc_id`` (the anchor, i.e. the earliest member), ``hours_after_first``
  and ``wire_credit`` (agencies the text credits).
- ``<out>/crosslang_links.parquet`` (with ``--crosslang``): title pairs in
  different languages with the same meaning. An edge list, not groups.
- ``<out>/manifest.json``: git commit, inputs hash, output hashes and stats.

Copy detection groups articles around an anchor, within 72 hours of it:

- ``text``: same language, near-identical body (MinHash on word 5-grams,
  Jaccard >= 0.5 with the anchor). Catches AFP/Reuters/dpa copy run by
  several outlets. Template pages (``extraction_failed``) are left out.
- ``title``: same language, same normalized title, another outlet (rows
  without text, mostly GDELT titles).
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
#
# Groups are built around an anchor (the earliest article of the story): a later
# article joins a group only if it is close to the group's ANCHOR and within
# ``window_h`` of it. The old union-find joined any two similar articles, so
# chains A~B~C~... grew into one group of 1,220 articles spanning the whole window.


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


def _by_time(rows: list[dict]) -> list[dict]:
    return sorted((r for r in rows if r.get("published_at")), key=lambda r: (r["published_at"], r["doc_id"]))


class _Groups:
    def __init__(self):
        self.of: dict[str, str] = {}       # doc_id -> group id (= anchor doc_id)
        self.kind: dict[str, str] = {}     # doc_id -> anchor | text | title

    def add(self, anchor: str, doc: str, kind: str) -> None:
        if anchor not in self.of:
            self.of[anchor] = anchor
            self.kind[anchor] = "anchor"
        self.of[doc] = self.of[anchor]
        self.kind[doc] = kind


def text_copies(rows: list[dict], g: _Groups, threshold: float = 0.5, window_h: float = 72,
                skip: set[str] = frozenset()) -> int:
    """Same language, near-identical body (MinHash on word 5-grams, Jaccard with the anchor)."""
    coeffs = _coeffs()
    rows_per = PERMS // BANDS
    anchors: dict[str, tuple[set, dt.datetime]] = {}
    buckets: dict[tuple, list[str]] = {}
    window = dt.timedelta(hours=window_h)
    n = 0
    for r in _by_time(rows):
        if not r.get("text") or len(r["text"]) < 300 or r["doc_id"] in skip:
            continue
        sh = _shingles(r["text"])
        sig = _minhash(sh, coeffs)
        keys = [(r.get("language"), b, sig[b * rows_per:(b + 1) * rows_per]) for b in range(BANDS)]
        best, best_j = None, threshold
        for a in {a for k in keys for a in buckets.get(k, ())}:
            ash, at = anchors[a]
            if r["published_at"] - at > window:
                continue
            j = len(sh & ash) / len(sh | ash)
            if j >= best_j:
                best, best_j = a, j
        if best:
            g.add(best, r["doc_id"], "text")
            n += 1
        else:
            anchors[r["doc_id"]] = (sh, r["published_at"])
            for k in keys:
                buckets.setdefault(k, []).append(r["doc_id"])
    return n


def _title_key(title: str | None) -> str | None:
    if not title:
        return None
    t = re.sub(r"\s+[-|–—]\s+[^-|–—]{2,40}$", "", title)  # " - Le Figaro"
    t = " ".join(re.findall(r"\w+", normalize(t)))
    return t if len(t) >= 25 else None


def title_copies(rows: list[dict], g: _Groups, window_h: float = 72) -> int:
    """Same language, same normalized title, another outlet, within ``window_h`` of the
    anchor. Mostly GDELT rows without text. Joins the anchor's text group if it has one."""
    by_key: dict[tuple, list[dict]] = {}
    for r in _by_time(rows):
        k = _title_key(r.get("title"))
        if k:
            by_key.setdefault((r.get("language"), k), []).append(r)
    window = dt.timedelta(hours=window_h)
    n = 0
    for rs in by_key.values():
        anchor = None
        for r in rs:
            if anchor is None or r["published_at"] - anchor["published_at"] > window:
                anchor = r
                continue
            if r["source_domain"] == anchor["source_domain"] or r["doc_id"] in g.of:
                continue
            g.add(g.of.get(anchor["doc_id"], anchor["doc_id"]), r["doc_id"], "title")
            n += 1
    return n


LINK_SCHEMA = pa.schema([("doc_a", pa.string()), ("doc_b", pa.string()), ("similarity", pa.float32()),
                         ("hours", pa.float32())])


def crosslang_links(rows: list[dict], threshold: float = 0.88, hours: float = 48,
                    model_name: str = "paraphrase-multilingual-MiniLM-L12-v2") -> list[dict]:
    """Pairs of titles in different languages with the same meaning within ``hours``.
    Kept as a separate edge table, never merged into copy groups: in a topic-filtered
    corpus similar titles often mean the same topic, not the same story."""
    from sentence_transformers import SentenceTransformer
    import numpy as np
    rs = [r for r in rows if r.get("title") and r["published_at"]]
    if not rs:
        return []
    model = SentenceTransformer(model_name, device="cpu")
    emb = model.encode([r["title"] for r in rs], batch_size=128, normalize_embeddings=True, show_progress_bar=False)
    t = np.array([r["published_at"].timestamp() for r in rs])
    order = np.argsort(t)
    out, j0, window = [], 0, hours * 3600
    for ii, i in enumerate(order):
        while t[order[j0]] < t[i] - window:
            j0 += 1
        cand = order[j0:ii]
        if not len(cand):
            continue
        sims = emb[cand] @ emb[i]
        for j, s in zip(cand, sims):
            if s >= threshold and rs[j]["language"] != rs[i]["language"]:
                out.append({"doc_a": rs[j]["doc_id"], "doc_b": rs[i]["doc_id"], "similarity": float(s),
                            "hours": float((t[i] - t[j]) / 3600)})
    return out


COPY_SCHEMA = pa.schema([
    ("doc_id", pa.string()), ("group_id", pa.string()), ("group_size", pa.int32()),
    ("group_outlets", pa.int32()), ("kind", pa.string()), ("first_doc_id", pa.string()),
    ("hours_after_first", pa.float32()), ("wire_credit", pa.list_(pa.string())),
])


def copies(rows: list[dict], skip: set[str] = frozenset(), window_h: float = 72) -> tuple[list[dict], dict]:
    g = _Groups()
    stats = {"text_members": text_copies(rows, g, window_h=window_h, skip=skip),
             "title_members": title_copies(rows, g, window_h=window_h)}
    by_id = {r["doc_id"]: r for r in rows}
    groups: dict[str, list[str]] = {}
    for d, gid in g.of.items():
        groups.setdefault(gid, []).append(d)
    out = []
    for gid, members in groups.items():
        t0 = by_id[gid]["published_at"]
        outlets = len({by_id[d]["source_domain"] for d in members})
        for d in members:
            t = by_id[d]["published_at"]
            out.append({"doc_id": d, "group_id": gid, "group_size": len(members), "group_outlets": outlets,
                        "kind": g.kind[d], "first_doc_id": gid,
                        "hours_after_first": (t - t0).total_seconds() / 3600 if t and t0 else None,
                        "wire_credit": wire_credit(by_id[d].get("text")) or None})
    stats["groups"] = len(groups)
    stats["largest_group"] = max((len(m) for m in groups.values()), default=0)
    stats["articles_in_groups"] = len(out)
    stats["credited"] = sum(1 for r in rows if wire_credit(r.get("text")))
    return out, stats


def _git_sha() -> str | None:
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              cwd=Path(__file__).parent, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build(roots: list[str | Path], out: str | Path, crosslang: bool = False, quality_pass: bool = True,
          base: str | Path = ".") -> dict:
    """Merge, fix times and texts (``fimi.quality``), find copies, and write
    ``articles.parquet``, ``doc_meta.parquet``, ``copies.parquet``,
    ``crosslang_links.parquet`` (with ``crosslang``) and ``manifest.json``."""
    import json
    roots = [Path(r) for r in roots if Path(r).exists()]
    out = Path(out)
    rejected: set[str] = set()
    for root in roots:
        f = root / "direct" / "rejected.txt"
        if f.exists():
            rejected |= set(f.read_text().split())
    inputs = sorted(f for root in roots for f in (root / "articles").rglob("*.parquet"))
    raw = read_rows(roots)
    gdelt_seen = {r["doc_id"]: r["published_at"] for r in raw
                  if r["collection_method"] == "gdelt" and r.get("published_at")}
    rows, stats = merge(raw, rejected)
    del raw
    out.mkdir(parents=True, exist_ok=True)
    templates: set[str] = set()
    if quality_pass:
        from . import quality
        meta, qstats = quality.run(rows, gdelt_seen, Path(base))
        stats.update({f"quality_{k}": v for k, v in qstats.items()})
        templates = {m["doc_id"] for m in meta if m["text_status"] == "extraction_failed"}
        pq.write_table(pa.Table.from_pylist(meta, schema=quality.META_SCHEMA), out / "doc_meta.parquet")
    rows.sort(key=lambda r: (r["published_at"] or dt.datetime.max.replace(tzinfo=dt.timezone.utc), r["doc_id"]))
    pq.write_table(to_table(rows), out / "articles.parquet")
    cp, cstats = copies(rows, skip=templates)
    pq.write_table(pa.Table.from_pylist(cp, schema=COPY_SCHEMA), out / "copies.parquet")
    stats.update(cstats)
    if crosslang:
        links = crosslang_links(rows)
        pq.write_table(pa.Table.from_pylist(links, schema=LINK_SCHEMA), out / "crosslang_links.parquet")
        stats["crosslang_links"] = len(links)
    manifest = {
        "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "git_sha": _git_sha(), "roots": [str(r) for r in roots], "crosslang": crosslang,
        "quality_pass": quality_pass, "inputs": len(inputs),
        "inputs_sha256": hashlib.sha256("".join(_sha256(f) for f in inputs).encode()).hexdigest(),
        "outputs": {f.name: _sha256(f) for f in sorted(out.glob("*.parquet"))},
        "stats": stats,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    return stats
