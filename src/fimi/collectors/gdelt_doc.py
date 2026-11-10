"""B: article URLs from the GDELT DOC 2.0 API.

One query per language per day: (any place term) AND (any topic term),
restricted with ``sourcelang:``. The API returns at most 250 articles per
query, so a window that hits the cap is split in half until it fits or is
down to GDELT's 15-minute resolution.

The DOC API only searches the last ~3 months. Pull September before it
drops out of range (early December); after that, use GKG on BigQuery.

Rows are URL-only: ``text`` stays empty for C's fetch service to fill.
``published_at`` is GDELT's ``seendate`` (when GDELT first saw the URL),
usually within minutes of publication.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import requests

from ..config import Keywords, load_keywords, load_registry, lookup_source
from ..schema import make_record
from ..storage import write_articles

log = logging.getLogger(__name__)

API = "https://api.gdeltproject.org/api/v2/doc/doc"
MAX_RECORDS = 250
MIN_WINDOW = dt.timedelta(minutes=15)
UTC = dt.timezone.utc

# ISO 639-1 -> GDELT sourcelang name
GDELT_LANG = {
    "fr": "french", "en": "english", "de": "german", "es": "spanish",
    "it": "italian", "pl": "polish", "uk": "ukrainian", "ru": "russian",
}

Fetch = Callable[[dict], str]


class GdeltError(RuntimeError):
    pass


def _term(t: str) -> str:
    return f'"{t}"' if any(c in t for c in " '-") else t


def _group(terms: tuple[str, ...]) -> str:
    return terms[0] if len(terms) == 1 else "(" + " OR ".join(_term(t) for t in terms) + ")"


def build_query(lang: str, kw: Keywords) -> str:
    return f"{_group(kw.place)} {_group(kw.topic)} sourcelang:{GDELT_LANG[lang]}"


DOMAIN_CHUNK = 6  # topic terms per domain query; longer OR lists get "query too long"


def build_domain_queries(kw: Keywords, domain: str, *, domestic: bool = False) -> list[str]:
    """Keyword queries restricted to one outlet (``domainis:`` is exact; ``domain:``
    is a substring match, so ``domain:rt.com`` also returns breitbart.com).
    The topic list is split into chunks to stay under GDELT's query length limit.
    French outlets rarely name France, so for them a topic term is enough."""
    out = []
    for i in range(0, len(kw.topic), DOMAIN_CHUNK):
        topic = _group(kw.topic[i:i + DOMAIN_CHUNK])
        q = topic if domestic else f"{_group(kw.place)} {topic}"
        out.append(f"{q} domainis:{domain}")
    return out


def _fmt(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y%m%d%H%M%S")


def parse_seendate(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


@dataclass
class HttpFetcher:
    """Calls the API politely: GDELT asks for at most one request every 5 seconds."""
    min_interval: float = 5.5
    retries: int = 4
    timeout: float = 60
    user_agent: str = "iasa-bd-france-fimi research collector"
    _last: float = 0.0

    def __call__(self, params: dict) -> str:
        delay = self.min_interval
        for attempt in range(self.retries + 1):
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = requests.get(API, params=params, timeout=self.timeout,
                                 headers={"User-Agent": self.user_agent})
                body = r.text
                if r.status_code == 200 and not body.lstrip().startswith(("Please limit", "<")):
                    return body
                err = f"HTTP {r.status_code}: {body[:200]!r}"
            except requests.RequestException as e:
                err = str(e)
            if attempt == self.retries:
                raise GdeltError(err)
            log.warning("GDELT request failed (%s), retrying in %.0fs", err, delay)
            time.sleep(delay)
            delay *= 2
        raise AssertionError("unreachable")


def _decode(body: str) -> list[dict]:
    body = body.strip()
    if not body:
        return []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        # GDELT reports query problems as plain text with HTTP 200
        raise GdeltError(f"GDELT did not return JSON: {body[:300]!r}") from None
    return data.get("articles", [])


class Collector:
    def __init__(self, out: str | Path, fetch: Fetch | None = None, keywords=None, registry=None):
        self.out = Path(out)
        self.fetch = fetch or HttpFetcher()
        self.keywords = keywords or load_keywords()
        self.registry = registry if registry is not None else load_registry()

    def _raw_path(self, lang: str, start: dt.datetime, end: dt.datetime) -> Path:
        return self.out / "raw" / "gdelt_doc" / lang / f"{_fmt(start)}_{_fmt(end)}.json"

    def _query(self, lang: str, query: str, start: dt.datetime, end: dt.datetime,
               raw_dir: str | None = None) -> tuple[list[dict], Path]:
        raw = (self.out / "raw" / "gdelt_doc" / "domain" / raw_dir / f"{_fmt(start)}_{_fmt(end)}.json"
               if raw_dir else self._raw_path(lang, start, end))
        if raw.exists():
            body = raw.read_text(encoding="utf-8")
        else:
            body = self.fetch({
                "query": query, "mode": "artlist", "format": "json", "sort": "datedesc",
                "maxrecords": MAX_RECORDS, "startdatetime": _fmt(start), "enddatetime": _fmt(end),
            })
            arts = _decode(body)  # raises before caching a bad response
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_text(body, encoding="utf-8")
            return arts, raw
        return _decode(body), raw

    def windows(self, lang: str, query: str, start: dt.datetime, end: dt.datetime,
                raw_dir: str | None = None) -> Iterator[tuple[list[dict], Path]]:
        """Yield results for [start, end), splitting windows that hit the 250 cap."""
        arts, raw = self._query(lang, query, start, end, raw_dir)
        if len(arts) < MAX_RECORDS or end - start <= MIN_WINDOW:
            if len(arts) >= MAX_RECORDS:
                log.warning("%s %s-%s still has %d+ articles at 15 min; some are missing",
                            lang, start, end, MAX_RECORDS)
            yield arts, raw
            return
        mid = start + (end - start) / 2
        mid = mid.replace(minute=mid.minute - mid.minute % 15, second=0, microsecond=0)
        if mid <= start:
            mid = start + MIN_WINDOW
        yield from self.windows(lang, query, start, mid, raw_dir)
        yield from self.windows(lang, query, mid, end, raw_dir)

    def to_records(self, arts: list[dict], lang: str, raw: Path, terms: list[str]) -> list[dict]:
        now = dt.datetime.now(UTC)
        recs = []
        for a in arts:
            if not a.get("url"):
                continue
            rec = make_record(a["url"], collection_method="gdelt", collected_at=now,
                              title=a.get("title") or None, language=lang,
                              published_at=parse_seendate(a["seendate"]) if a.get("seendate") else None,
                              raw_path=str(raw), query_terms=terms)
            src = lookup_source(self.registry, rec["canonical_url"])
            if src:
                rec["source_type"] = src.get("source_type") or "unknown"
                rec["source_name"] = src.get("name") or None
            recs.append(rec)
        return recs

    def collect_day(self, lang: str, day: dt.date) -> list[Path]:
        kw = self.keywords[lang]
        query = build_query(lang, kw)
        start = dt.datetime.combine(day, dt.time(), UTC)
        end = start + dt.timedelta(days=1)
        seen: dict[str, dict] = {}
        for arts, raw in self.windows(lang, query, start, end):
            for rec in self.to_records(arts, lang, raw, list(kw.all)):
                seen.setdefault(rec["doc_id"], rec)
        log.info("%s %s: %d articles", lang, day, len(seen))
        return write_articles(seen.values(), self.out, name=f"gdelt-{lang}-{day:%Y%m%d}")

    def collect(self, langs: list[str], start: dt.date, end: dt.date) -> list[Path]:
        """Collect every day in [start, end] for each language, oldest first,
        because the oldest days are the next to leave the API's 3-month range.
        Raw responses are cached, so a rerun after a crash resumes cheaply."""
        files = []
        day = start
        while day <= end:
            for lang in langs:
                files += self.collect_day(lang, day)
            day += dt.timedelta(days=1)
        return files

    def collect_domains(self, keys: list[str], start: dt.date, end: dt.date) -> list[Path]:
        """Backfill named outlets (registry keys or domains) over the whole window
        with one ``domainis:`` query each, split only where it hits the 250 cap.
        For outlets the language queries miss, e.g. foreign-language state media."""
        files = []
        t0 = dt.datetime.combine(start, dt.time(), UTC)
        t1 = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), UTC)
        for key in keys:
            row = self.registry.get(key) or next(
                (r for k, r in self.registry.items() if k.split("/", 1)[0] == key), None)
            if row is None:
                log.warning("%s is not in the registry; skipped", key)
                continue
            domain, lang = row["domain"].strip().lower(), row["language"]
            kw = self.keywords.get(lang)
            if kw is None:
                log.warning("%s: no keyword list for %r; skipped", key, lang)
                continue
            queries = build_domain_queries(kw, domain, domestic=row.get("country") == "FR")
            seen: dict[str, dict] = {}
            try:
                for n, query in enumerate(queries):
                    for arts, raw in self.windows(lang, query, t0, t1, raw_dir=f"{domain}/q{n}"):
                        for rec in self.to_records(arts, lang, raw, list(kw.all)):
                            seen.setdefault(rec["doc_id"], rec)
            except GdeltError as e:
                log.error("%s: %s", domain, e)
                continue
            log.info("%s: %d articles", domain, len(seen))
            if seen:
                files += write_articles(seen.values(), self.out, name=f"gdelt-domain-{domain}")
        return files
