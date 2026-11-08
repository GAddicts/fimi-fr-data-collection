"""B: article URLs from GDELT's bulk GKG files, for when the DOC API rate-limits us.

GDELT publishes a Global Knowledge Graph file every 15 minutes, as static zip files
meant for bulk download (no API rate limit):

- ``http://data.gdeltproject.org/gdeltv2/YYYYMMDDHHMMSS.gkg.csv.zip`` (English sources)
- ``http://data.gdeltproject.org/gdeltv2/YYYYMMDDHHMMSS.translation.gkg.csv.zip`` (the
  other 65 languages, machine-translated by GDELT)

Each row is one article: its URL, source domain, the time GDELT saw it, themes,
locations, and in the last column ``<PAGE_TITLE>``. We keep rows whose source is in
the registry and whose title or URL slug matches the keyword lists (same rule as the
direct collector: French outlets need a topic term, foreign ones a place or topic term).

Rows are URL + title only (``text`` empty). Feed them to ``fimi direct --seed`` to
fetch the text where the outlet allows it.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ..config import load_keywords, load_registry, lookup_source
from ..schema import make_record
from ..storage import write_articles
from .direct.collector import is_article_url
from .direct.match import Matcher


def clean(title: str | None) -> str | None:
    """GDELT titles are HTML-escaped, sometimes twice: "&amp;#xBF;" -> "¿"."""
    import html
    if not title:
        return title
    for _ in range(3):
        new = html.unescape(title)
        if new == title:
            break
        title = new
    return title.strip() or None

log = logging.getLogger(__name__)
UTC = dt.timezone.utc
BASE = "http://data.gdeltproject.org/gdeltv2/"
KINDS = ("gkg", "translation.gkg")
TITLE = re.compile(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", re.S)

csv.field_size_limit(sys.maxsize)


def slots(day: dt.date) -> list[str]:
    start = dt.datetime.combine(day, dt.time(), UTC)
    return [(start + dt.timedelta(minutes=15 * i)).strftime("%Y%m%d%H%M%S") for i in range(96)]


def parse_gkg(raw: bytes) -> list[dict]:
    """Rows of one unzipped GKG file as dicts with the fields we use."""
    out = []
    text = raw.decode("utf-8", errors="replace")
    for cols in csv.reader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE):
        if len(cols) < 5 or not cols[4].startswith("http"):
            continue
        m = TITLE.search(cols[26]) if len(cols) > 26 else None
        title = clean(m.group(1)) if m else None
        try:
            seen = dt.datetime.strptime(cols[1], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            seen = None
        out.append({"url": cols[4], "domain": cols[3].lower(), "seen": seen, "title": title or None})
    return out


class GkgCollector:
    def __init__(self, out: str | Path, registry: dict | None = None, keywords: dict | None = None,
                 session: requests.Session | None = None, pause: float = 0.2, workers: int = 4):
        self.out = Path(out)
        self.registry = registry if registry is not None else load_registry()
        self.keywords = keywords or load_keywords()
        self.http = session or requests.Session()
        self.http.headers["User-Agent"] = "iasa-bd-france-fimi research collector"
        self.pause = pause
        self.workers = workers
        self.domains = {row["domain"].lower() for row in self.registry.values()}

    def _fetch(self, name: str) -> bytes | None:
        if True:  # whole GKG files are not cached (~100 MB/day); finished days are marked instead
            for attempt in range(4):
                try:
                    r = self.http.get(BASE + name, timeout=120)
                except requests.RequestException as e:
                    log.warning("%s: %s", name, e)
                    time.sleep(5 * (attempt + 1))
                    continue
                if r.status_code == 404:
                    return None  # GDELT skips a slot now and then
                if r.ok:
                    data = r.content
                    break
                log.warning("%s: HTTP %s", name, r.status_code)
                time.sleep(10 * (attempt + 1))
            else:
                return None
            time.sleep(self.pause)
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return z.read(z.namelist()[0])
        except zipfile.BadZipFile:
            return None

    def keep(self, row: dict) -> dict | None:
        if not is_article_url(row["url"]):
            return None
        # GKG's source name can be the parent of a registered host (news.cn for
        # french.news.cn), so the URL's own host has to be tried as well.
        host = (urlsplit(row["url"]).hostname or "").lower().removeprefix("www.")
        names = {n for d in (row["domain"], host) for n in (d, ".".join(d.split(".")[-2:]))}
        if not names & self.domains:
            return None
        rec = make_record(row["url"], collection_method="gdelt", title=row["title"], published_at=row["seen"])
        src = lookup_source(self.registry, rec["canonical_url"])
        if not src:
            return None
        lang = src.get("language") or ""
        kw = self.keywords.get(lang)
        if kw is None:
            return None
        m = Matcher(kw)
        domestic = src.get("country") == "FR" and lang == "fr"
        if not m.candidate(row["title"], row["url"], domestic=domestic):
            return None
        place, topic = m.terms(f"{row['title'] or ''}")
        rec.update(language=lang, source_type=src.get("source_type") or "unknown",
                   source_name=src.get("name") or None, query_terms=place + topic or None)
        return rec

    def collect_day(self, day: dt.date) -> list[Path]:
        from concurrent.futures import ThreadPoolExecutor
        seen: dict[str, dict] = {}
        files_read = 0

        def one(name: str) -> list[dict] | None:
            raw = self._fetch(name)
            return None if raw is None else [r for r in map(self.keep, parse_gkg(raw)) if r]

        names = [f"{ts}.{kind}.csv.zip" for ts in slots(day) for kind in KINDS]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for recs in pool.map(one, names):
                if recs is None:
                    continue
                files_read += 1
                for rec in recs:
                    seen.setdefault(rec["doc_id"], rec)
        log.info("%s: %d GKG files, %d matching articles", day, files_read, len(seen))
        return write_articles(seen.values(), self.out, name=f"gdeltgkg-{day:%Y%m%d}")

    def repair(self) -> int:
        """Fix files written before titles were unescaped and podcast URLs dropped."""
        import pyarrow.parquet as pq
        from ..schema import to_table
        fixed = 0
        for f in sorted((self.out / "articles").rglob("gdeltgkg-*.parquet")):
            rows = pq.ParquetFile(f).read().to_pylist()
            new = [dict(r, title=clean(r["title"])) for r in rows if is_article_url(r["url"])]
            if new != rows:
                pq.write_table(to_table(new), f)
                fixed += 1
        return fixed

    def collect(self, start: dt.date, end: dt.date) -> list[Path]:
        if (self.out / "articles").exists():
            log.info("repaired %d existing files", self.repair())
        files = []
        day = start
        while day <= end:
            done = self.out / "raw" / "gdelt_gkg" / f"done-{day:%Y%m%d}"
            if not done.exists():
                files += self.collect_day(day)
                done.parent.mkdir(parents=True, exist_ok=True)
                done.touch()
            day += dt.timedelta(days=1)
        return files
