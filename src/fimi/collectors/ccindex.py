"""Article text from Common Crawl's archive, for outlets that refuse our crawler.

Common Crawl crawls the web every month or so and publishes an index of every
page it stored (the CDX index at index.commoncrawl.org) plus the pages
themselves (WARC files at data.commoncrawl.org, readable by byte range).
For each outlet we:

1. list the outlet's URLs in each crawl that overlaps the window (one CDX
   query per crawl, paged, cached under ``<out>/raw/ccindex/``);
2. keep article URLs whose slug matches the keywords, plus every URL that
   another collector already found (``--seed``, e.g. GDELT titles);
3. read those pages from the WARC files and run them through the same
   extraction, date and relevance checks as ``fimi direct``.

Rows get ``collection_method="ccnews"`` (Common Crawl).

Why not CC-NEWS: it has no index, so finding one outlet means downloading
every WARC of the period (~1 GB each, dozens a day; terabytes for our window).

robots.txt: Common Crawl's own crawler obeys robots.txt. We additionally skip
any URL the outlet's live robots.txt disallows for us or for ``*``. An outlet
that answers robots.txt with 401/403/429 (bot protection) is read from the
archive, since that is a block on live crawling, not a rule we can read.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

import requests

from ..config import load_registry
from ..storage import write_articles
from .direct import feeds as F
from .direct.collector import (DirectCollector, Outlet, OutletReport, _in_window, is_article_url,
                               other_language_edition)
from .direct.http import BOT_NAME, USER_AGENT, OutletClient, Page
from .direct.match import Matcher

log = logging.getLogger(__name__)
INDEX = "https://index.commoncrawl.org/"
DATA = "https://data.commoncrawl.org/"
UTC = dt.timezone.utc


class CCIndex:
    def __init__(self, cache: Path, pause: float = 1.5):
        self.cache = cache
        self.pause = pause
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self._last = 0.0

    def _get(self, url: str, params: dict | None = None, *, headers: dict | None = None,
             timeout: float = 120) -> requests.Response | None:
        for attempt in range(6):
            wait = self._last + self.pause - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.http.get(url, params=params, headers=headers, timeout=timeout)
            except requests.RequestException as e:
                log.warning("%s: %s", url, e)
                time.sleep(10 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                log.warning("%s: HTTP %s, retrying", url, r.status_code)
                time.sleep(15 * (attempt + 1))
                continue
            return r
        return None

    def crawls(self, start: dt.date, end: dt.date, after_days: int = 45) -> list[dict]:
        """Crawls that ran between the window start and ``after_days`` past its end."""
        r = self._get(INDEX + "collinfo.json")
        if r is None or not r.ok:
            raise RuntimeError(f"Common Crawl index unavailable (collinfo.json: "
                               f"{r.status_code if r is not None else 'no answer'}); nothing was checked")
        out = []
        for c in r.json():
            if not c["id"].startswith("CC-MAIN-"):
                continue
            frm = dt.datetime.fromisoformat(c["from"].replace("Z", "+00:00")).date()
            to = dt.datetime.fromisoformat(c["to"].replace("Z", "+00:00")).date()
            if to >= start and frm <= end + dt.timedelta(days=after_days):
                out.append(c)
        return out

    def records(self, crawl: dict, pattern: str) -> list[dict]:
        """Every HTML 200 capture under ``pattern`` (e.g. ``lemonde.fr/*``) in one crawl."""
        api = crawl["cdx-api"]
        safe = pattern.replace("/", "_").replace("*", "")
        base = {"url": pattern, "output": "json", "fl": "url,timestamp,status,mime,filename,offset,length",
                "filter": ["status:200", "mime:text/html"]}
        r = self._get(api, dict(base, showNumPages="true"))
        if r is None or not r.ok:
            log.warning("%s %s: no page count (%s)", crawl["id"], pattern, r.status_code if r is not None else "error")
            return []
        try:
            pages = int(r.json()["pages"])
        except (ValueError, KeyError, TypeError):
            pages = int(r.text.strip() or 0)
        out = []
        for p in range(pages):
            f = self.cache / crawl["id"] / f"{safe}-{p}.jsonl.gz"
            if f.exists():
                body = gzip.decompress(f.read_bytes()).decode()
            else:
                r = self._get(api, dict(base, page=p))
                if r is None or r.status_code == 404:
                    continue  # 404: no captures on this page
                if not r.ok:
                    log.warning("%s %s page %d: HTTP %s", crawl["id"], pattern, p, r.status_code)
                    continue
                body = r.text
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(gzip.compress(body.encode()))
            for line in body.splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        log.info("%s %s: %d pages, %d captures", crawl["id"], pattern, pages, len(out))
        return out

    def lookup(self, crawl: dict, url: str) -> list[dict]:
        """Captures of one exact URL in one crawl: a light query, for when prefix queries time out."""
        import hashlib
        f = self.cache / crawl["id"] / "exact" / f"{hashlib.sha1(url.encode()).hexdigest()}.jsonl"
        if f.exists():
            body = f.read_text()
        else:
            r = self._get(crawl["cdx-api"], {"url": url, "output": "json",
                                             "fl": "url,timestamp,status,mime,filename,offset,length",
                                             "filter": ["status:200", "mime:text/html"]}, timeout=60)
            if r is None or r.status_code not in (200, 404):
                return []
            body = r.text if r.status_code == 200 else ""
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(body)
        out = []
        for line in body.splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def fetch(self, rec: dict) -> tuple[int, bytes, dict]:
        """The archived HTTP response for one CDX record: (status, body, headers)."""
        off, length = int(rec["offset"]), int(rec["length"])
        r = self._get(DATA + rec["filename"], headers={"Range": f"bytes={off}-{off + length - 1}"}, timeout=60)
        if r is None or r.status_code not in (200, 206):
            return 0, b"", {"x-error": f"warc HTTP {r.status_code if r is not None else 'error'}"}
        return parse_warc_record(gzip.decompress(r.content))


def parse_warc_record(raw: bytes) -> tuple[int, bytes, dict]:
    """Split one WARC response record into HTTP status, body and headers."""
    _, _, http = raw.partition(b"\r\n\r\n")  # WARC headers
    head, _, body = http.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return 0, b"", {"x-error": "bad WARC record"}
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        headers[k.strip()] = v.strip()
    if "chunked" in headers.get("Transfer-Encoding", "").lower() and "X-Crawler-Transfer-Encoding" not in headers:
        body = _dechunk(body)
    if headers.get("Content-Encoding", "").lower() == "gzip" and "X-Crawler-Content-Encoding" not in headers:
        try:
            body = zlib.decompressobj(31).decompress(body)  # ignores the record's trailing CRLFs
        except zlib.error:
            pass
    return status, body, headers


def _dechunk(b: bytes) -> bytes:
    out, i = bytearray(), 0
    try:
        while i < len(b):
            j = b.index(b"\r\n", i)
            n = int(b[i:j].split(b";")[0], 16)
            if n == 0:
                break
            out += b[j + 2:j + 2 + n]
            i = j + 2 + n + 2
        return bytes(out)
    except ValueError:
        return b


class ArchiveClient(OutletClient):
    """An OutletClient that reads pages from Common Crawl instead of the outlet."""

    def __init__(self, domain: str, cc: CCIndex, captures: dict[str, dict], live_robots, cache_dir: Path):
        super().__init__(domain, lambda url, timeout: cc.fetch(captures[url]), cache_dir=cache_dir, interval=0)
        self.live_robots = live_robots

    def allowed(self, url: str) -> bool:
        rp = self.live_robots
        return rp is None or (rp.can_fetch(url, BOT_NAME) and rp.can_fetch(url, "*"))


def live_robots(domain: str):
    """The outlet's robots.txt rules, or None when it does not let us read them (block or error)."""
    from protego import Protego
    for host in (domain, "www." + domain):
        try:
            r = requests.get(f"https://{host}/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=30)
        except requests.RequestException:
            continue
        if r.ok and "<html" not in r.text[:500].lower():
            return Protego.parse(r.text)
        if 400 <= r.status_code < 500 and r.status_code not in (401, 403, 429):
            return Protego.parse("")
    return None


@dataclass
class ArchiveRun:
    out: Path
    start: dt.date
    end: dt.date
    seeds: dict | None = None
    max_articles: int = 5000
    slug_filter: bool = True
    exact: bool = False
    """Look up only the seed URLs one by one instead of listing the whole outlet."""

    def __post_init__(self):
        self.out = Path(self.out)
        self.cc = CCIndex(self.out / "raw" / "ccindex" / "cdx")
        self.direct = DirectCollector(self.out, registry=load_registry(), seeds=self.seeds)
        self.direct._window = (self.start, self.end)
        self._crawls = None

    def outlet(self, outlet: Outlet) -> OutletReport:
        rep = OutletReport(outlet.key, outlet.row.get("name", ""), outlet.language, "ccindex")
        rp = live_robots(outlet.row["domain"])
        rep.robots = "rules" if rp is not None else "blocked or unreachable (archive only)"
        if self._crawls is None:
            self._crawls = self.cc.crawls(self.start, self.end)
            log.info("crawls: %s", [c["id"] for c in self._crawls])
        captures: dict[str, dict] = {}
        pattern = f"{outlet.row['domain']}{outlet.prefix}/*"
        seed_urls = [e.url for e in (self.seeds or {}).get(outlet.row["domain"].lower(), [])
                     if outlet.owns(e.url) and is_article_url(e.url)]
        for crawl in self._crawls:
            recs = ([r for u in seed_urls for r in self.cc.lookup(crawl, u)] if self.exact
                    else self.cc.records(crawl, pattern))
            for rec in recs:
                url = rec["url"]
                if url not in captures or rec["timestamp"] < captures[url]["timestamp"]:
                    captures[url] = rec
        rep.entries_in_window = len(captures)
        matcher = Matcher(self.direct.keywords[outlet.language])
        seeds = {e.url: e for e in (self.seeds or {}).get(outlet.row["domain"].lower(), [])}
        from ..urls import canonicalize_url
        by_canon = {canonicalize_url(u): u for u in captures}
        cands: list[F.Entry] = []
        for su, e in seeds.items():
            u = by_canon.get(canonicalize_url(su))
            if u:
                cands.append(F.Entry(u, e.published_at, e.title, None, "ccnews"))
                rep.seeded += 1
        seeded = {c.url for c in cands}
        for u, rec in captures.items():
            if u in seeded or not outlet.owns(u) or not is_article_url(u) or other_language_edition(u, outlet):
                continue
            d = F.url_date(u)
            crawled = dt.datetime.strptime(rec["timestamp"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
            if d is not None and not _in_window(d, self.start, self.end):
                continue
            if d is None and crawled.date() < self.start:
                continue
            if self.slug_filter and not matcher.candidate(None, u, domestic=outlet.domestic):
                continue
            cands.append(F.Entry(u, None, None, None, "ccnews"))
        rep.candidates = len(cands)
        if len(cands) > self.max_articles:
            rep.note = f"capped at {self.max_articles} of {len(cands)} candidates"
            cands = cands[:self.max_articles]
        client = ArchiveClient(outlet.row["domain"], self.cc, captures, rp,
                               self.out / "raw" / "ccindex" / "warc")
        recs = self.direct.to_records(outlet, cands, client, rep)
        name = f"ccindex-{outlet.key.replace('/', '_')}-{self.start:%Y%m%d}-{self.end:%Y%m%d}"
        rep.files = [str(p) for p in write_articles(recs, self.out, name=name)]
        rep.requests = client.requests_made
        log.info("%s: %d captures, %d candidates (%d seeded), %d with text, %d title-only", outlet.key,
                 len(captures), rep.candidates, rep.seeded, rep.relevant, rep.title_only)
        return rep

    def run(self, outlets: list[Outlet]) -> list[OutletReport]:
        self._crawls = self.cc.crawls(self.start, self.end)  # fails loudly if the index is down
        if not self._crawls:
            raise RuntimeError("no Common Crawl crawls overlap the window")
        reports = []
        for o in outlets:
            try:
                reports.append(self.outlet(o))
            except Exception as e:  # noqa: BLE001
                log.exception("%s failed", o.key)
                reports.append(OutletReport(o.key, o.row.get("name", ""), o.language, "ccindex",
                                            note=f"crashed: {type(e).__name__}: {e}"))
        path = self.out / "ccindex" / "report.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.direct.write_report(reports, probe=False, path=path)  # also updates direct/rejected.txt
        return reports
