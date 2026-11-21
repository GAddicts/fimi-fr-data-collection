"""A: articles straight from outlet sites, via news sitemaps and RSS.

For each outlet in the source registry:

1. Read robots.txt and take the sitemaps it lists; if none, try the usual
   sitemap paths. Look for RSS/Atom feeds on the section page and homepage.
2. Walk sitemap indexes, opening only child sitemaps that can hold articles
   from the window (by ``lastmod`` and dates in the child URL).
3. Keep entries published in the window whose title or URL slug matches the
   keyword lists (see ``match.Matcher.candidate``).
4. Fetch each candidate (cached), extract text with trafilatura, and keep it
   if the text has a place term AND a topic term.
5. If the article page is refused or blocked by robots.txt but the sitemap or
   feed gave a title, keep a title-only row (``text`` empty) when the title
   itself matches.

``--probe`` stops after step 3 and only writes the per-outlet report, which is
what we use to fill ``planned_method`` and ``flags`` in the registry.
"""
from __future__ import annotations

import csv
import datetime as dt
import logging
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ...config import Keywords, load_keywords, load_registry, lookup_source, registry_key
from ...schema import make_record
from ...storage import write_articles
from ...urls import canonicalize_url
from . import feeds as F
from .http import REFUSED, OutletClient, Page, RawGet, host_of, requests_get
from .match import Matcher, normalize

log = logging.getLogger(__name__)
UTC = dt.timezone.utc

SITEMAP_GUESSES = ("/news-sitemap.xml", "/sitemap_news.xml", "/sitemap-news.xml", "/sitemaps/news.xml",
                   "/sitemap.xml", "/sitemap_index.xml")
FEED_GUESSES = ("/rss", "/feed", "/rss.xml", "/feed.xml")


@dataclass
class OutletReport:
    key: str
    name: str
    language: str
    planned_method: str
    robots: str = ""
    crawl_delay: float | None = None
    sitemaps: int = 0
    news_sitemap: bool = False
    feeds: int = 0
    sitemap_files_read: int = 0
    entries_in_window: int = 0
    entries_undated: int = 0
    candidates: int = 0
    fetched: int = 0
    relevant: int = 0
    title_only: int = 0
    not_relevant: int = 0
    out_of_window: int = 0
    seeded: int = 0
    browser_fetches: int = 0
    refused: int = 0
    robots_disallowed: int = 0
    errors: int = 0
    requests: int = 0
    suggested_method: str = ""
    note: str = ""
    files: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    """doc_ids fetched with text and found off-topic (written to direct/rejected.txt)."""


@dataclass
class Outlet:
    row: dict

    @property
    def key(self) -> str:
        return registry_key(self.row["domain"], self.row.get("path_prefix") or "")

    @property
    def prefix(self) -> str:
        return (self.row.get("path_prefix") or "").rstrip("/")

    @property
    def language(self) -> str:
        return self.row.get("language") or ""

    @property
    def domestic(self) -> bool:
        return self.row.get("country") == "FR" and self.language == "fr"

    @property
    def start_urls(self) -> list[str]:
        base = f"https://{self.row['domain']}{self.prefix}/"
        urls = [self.row.get("section_url") or "", base]
        if not self.row["domain"].count(".") > 1:
            urls.append(f"https://www.{self.row['domain']}{self.prefix}/")
        return [u for u in dict.fromkeys(urls) if u]

    def owns(self, url: str) -> bool:
        """Is this URL on the outlet's domain (and under its path prefix)?"""
        host = host_of(url)
        dom = self.row["domain"].lower()
        if not (host == dom or host.endswith("." + dom)):
            return False
        if self.prefix:
            path = urlsplit(url).path
            return path == self.prefix or path.startswith(self.prefix + "/")
        return True


def _in_window(d: dt.datetime | None, start: dt.date, end: dt.date) -> bool:
    return d is None or start <= d.date() <= end


class DirectCollector:
    def __init__(self, out: str | Path, *, raw_get: RawGet | None = None, keywords: dict | None = None,
                 registry: dict | None = None, max_sitemaps: int = 1000, max_articles: int = 3000,
                 interval: float = 1.0, min_chars: int = 300, fallback_get: RawGet | None = None,
                 seeds: dict[str, list[F.Entry]] | None = None):
        self.out = Path(out)
        self.raw_get = raw_get or requests_get()
        self.fallback_get = fallback_get
        self.seeds = seeds or {}
        """Extra article URLs per registry domain, e.g. from GDELT, fetched without the title prefilter."""
        self.keywords: dict[str, Keywords] = keywords or load_keywords()
        self.registry = registry if registry is not None else load_registry()
        self.max_sitemaps = max_sitemaps
        self.max_articles = max_articles
        self.interval = interval
        self.min_chars = min_chars
        self._window = (dt.date(2026, 9, 1), dt.date.today())

    # ---- discovery -------------------------------------------------------
    def discover(self, outlet: Outlet, client: OutletClient, rep: OutletReport) -> tuple[list[str], list[str]]:
        hosts = list(dict.fromkeys(host_of(u) for u in outlet.start_urls))
        sitemaps: list[str] = []
        for host in hosts:
            sitemaps += client.sitemaps_from_robots(host)
        status = client.robots_status.get(hosts[0])
        # report the host that serves the site: the first one whose robots.txt answered 200
        best = next((h for h in hosts if client.robots_status.get(h) == 200), hosts[0])
        st = client.robots_status.get(best)
        rep.robots = (f"HTTP {st}" if st else "unreachable") + (f" ({best})" if best != hosts[0] else "")
        rep.crawl_delay = client.interval if client.interval > self.interval else None
        if outlet.prefix:
            # a shared domain lists sitemaps for every edition; prefer this edition's
            own = [s for s in sitemaps if outlet.prefix.strip("/") in s]
            sitemaps = own or sitemaps
        if not sitemaps:
            for host in hosts[:1]:
                for path in SITEMAP_GUESSES:
                    url = f"https://{host}{outlet.prefix}{path}" if outlet.prefix and path == "/sitemap.xml" else f"https://{host}{path}"
                    page = client.get(url)
                    if page.ok and F.parse(page.body).kind in ("urlset", "sitemapindex"):
                        sitemaps.append(url)
                        if "news" in path:
                            break
        sitemaps = list(dict.fromkeys(sitemaps))
        news = [s for s in sitemaps if "news" in s.lower()]
        rep.news_sitemap = bool(news)
        sitemaps = news + [s for s in sitemaps if s not in news]

        feed_urls: list[str] = []
        for url in outlet.start_urls[:2]:
            page = client.get(url)
            if page.ok:
                feed_urls += F.feed_links(page.text(), url)
        if not feed_urls and outlet.row.get("planned_method") == "rss":
            for host in hosts[:1]:
                for path in FEED_GUESSES:
                    page = client.get(f"https://{host}{outlet.prefix}{path}")
                    if page.ok and F.parse(page.body).kind in ("rss", "atom"):
                        feed_urls.append(page.url)
                        break
        feed_urls = [u for u in dict.fromkeys(feed_urls) if not ("comments" in u.lower())]
        rep.sitemaps, rep.feeds = len(sitemaps), len(feed_urls)
        if all(not client.robots_status.get(h) or client.robots_status[h] >= 500
               or client.robots_status[h] in REFUSED for h in hosts):
            rep.note = f"robots.txt {'unreachable' if not status else f'returned HTTP {status}'}; not crawled"
        elif not client.robots_for(best).can_fetch(f"https://{best}{outlet.prefix}/some-article", "*"):
            rep.note = "robots.txt disallows article paths for generic crawlers"
        return sitemaps, feed_urls

    def walk_sitemaps(self, roots: list[str], client: OutletClient, start: dt.date, end: dt.date,
                      rep: OutletReport) -> list[F.Entry]:
        queue = deque((u, 0) for u in roots)
        seen: set[str] = set()
        entries: list[F.Entry] = []
        while queue and rep.sitemap_files_read < self.max_sitemaps:
            url, depth = queue.popleft()
            if url in seen:
                continue
            seen.add(url)
            page = client.get(url)
            if not page.ok:
                continue
            rep.sitemap_files_read += 1
            parsed = F.parse(page.body)
            entries += parsed.entries
            if depth < 3:
                kids = [(u, m) for u, m in parsed.children if F.child_in_window(u, m, start, end)]
                # newest first, so a capped walk still covers the most recent part of the window
                kids.sort(key=lambda c: (c[1] or dt.datetime.max.replace(tzinfo=UTC)), reverse=True)
                queue.extend((u, depth + 1) for u, _ in kids)
        if queue:
            rep.note = (rep.note + "; " if rep.note else "") + f"stopped after {self.max_sitemaps} sitemap files"
        return entries

    def candidates(self, outlet: Outlet, entries: list[F.Entry], start: dt.date, end: dt.date,
                   rep: OutletReport) -> list[F.Entry]:
        kw = self.keywords.get(outlet.language)
        if kw is None:
            rep.note = (rep.note + "; " if rep.note else "") + f"no keyword list for language {outlet.language!r}"
            return []
        matcher = Matcher(kw)
        out: dict[str, F.Entry] = {}
        for e in entries:
            if not outlet.owns(e.url) or not _in_window(e.published_at, start, end):
                continue
            if not is_article_url(e.url) or not _in_window(F.url_date(e.url), start, end) \
                    or other_language_edition(e.url, outlet):
                continue
            rep.entries_in_window += 1
            rep.entries_undated += e.published_at is None
            if matcher.candidate(e.title, e.url, domestic=outlet.domestic):
                key = canonicalize_url(e.url)
                prev = out.get(key)
                if prev is None or (not prev.title and e.title):
                    out[key] = e
        cands = sorted(out.values(), key=lambda e: e.published_at or dt.datetime.min.replace(tzinfo=UTC))
        rep.candidates = len(cands)
        if len(cands) > self.max_articles:
            rep.note = (rep.note + "; " if rep.note else "") + f"capped at {self.max_articles} of {len(cands)} candidates"
            cands = cands[-self.max_articles:]
        return cands

    # ---- articles --------------------------------------------------------
    def to_records(self, outlet: Outlet, cands: list[F.Entry], client: OutletClient,
                   rep: OutletReport) -> list[dict]:
        from .extract import extract
        matcher = Matcher(self.keywords[outlet.language])
        recs: dict[str, dict] = {}
        for e in cands:
            page: Page = client.get(e.url)
            art = extract(page.text(), e.url) if page.ok else None
            title = clean_title((art.title if art else None) or e.title, outlet)
            # The page's own date wins: sitemap lastmod often means "last updated".
            # A date in the URL beats both, since it is set at publication.
            published = F.url_date(e.url) or (art.published_at if art else None) or e.published_at
            # URL and page dates are often day-only; keep a real time of day from the
            # sitemap/feed or the page when it falls on the same day
            for t in (e.published_at, art.published_at if art else None):
                if t and published and t.date() == published.date() and t.time() != dt.time():
                    published = t
                    break
            if not _in_window(published, *self._window):
                rep.out_of_window += 1
                continue
            if art and art.text and len(art.text) < self.min_chars:
                art.text = None  # video pages and stubs: keep as title-only if the title matches
            if art and art.text:
                rep.fetched += 1
                terms = matcher.relevant(title, art.text, domestic=outlet.domestic)
                if not terms:
                    rep.not_relevant += 1
                    rep.rejected.append(make_record(e.url, collection_method=e.via)["doc_id"])
                    continue
                text, author, raw = art.text, art.author, str(client.cache_path(e.url) or "") or None
            else:
                if page.skipped == "robots.txt":
                    rep.robots_disallowed += 1
                elif page.skipped and page.skipped.startswith("refused"):
                    rep.refused += 1
                elif not page.ok:
                    rep.errors += 1
                terms = matcher.relevant(title, domestic=outlet.domestic)
                if not title or not terms:
                    continue
                text, author, raw = None, None, None
                rep.title_only += 1
            rec = make_record(e.url, collection_method=e.via, title=title, text=text, author=author,
                              published_at=published, language=outlet.language, raw_path=raw,
                              query_terms=terms, source_name=outlet.row.get("name") or None)
            src = lookup_source(self.registry, rec["canonical_url"]) or outlet.row
            rec["source_type"] = src.get("source_type") or "unknown"
            recs.setdefault(rec["doc_id"], rec)
        rep.relevant = len(recs) - rep.title_only
        return list(recs.values())

    # ---- driver ----------------------------------------------------------
    def collect_outlet(self, outlet: Outlet, client: OutletClient, start: dt.date, end: dt.date,
                       probe: bool = False) -> OutletReport:
        r = outlet.row
        rep = OutletReport(outlet.key, r.get("name", ""), outlet.language, r.get("planned_method", ""))
        try:
            sitemaps, feed_urls = self.discover(outlet, client, rep)
            entries = self.walk_sitemaps(sitemaps, client, start, end, rep)
            for url in feed_urls:
                page = client.get(url)
                if page.ok:
                    entries += [F.Entry(e.url, e.published_at, e.title, e.language, "rss")
                                for e in F.parse(page.body).entries]
            self._window = (start, end)
            cands = self.candidates(outlet, entries, start, end, rep)
            seeded = [e for e in self.seeds.get(outlet.row["domain"].lower(), [])
                      if outlet.owns(e.url) and is_article_url(e.url) and _in_window(e.published_at, start, end)]
            have = {canonicalize_url(c.url) for c in cands}
            extra = [e for e in seeded if canonicalize_url(e.url) not in have]
            rep.seeded = len(extra)
            cands += extra
            if not probe and cands:
                recs = self.to_records(outlet, cands, client, rep)
                name = f"direct-{outlet.key.replace('/', '_')}-{start:%Y%m%d}-{end:%Y%m%d}"
                rep.files = [str(p) for p in write_articles(recs, self.out, name=name)]
        except Exception as e:  # noqa: BLE001 - one broken outlet must not stop the run
            log.exception("%s failed", outlet.key)
            rep.note = (rep.note + "; " if rep.note else "") + f"crashed: {type(e).__name__}: {e}"
        rep.requests = client.requests_made
        rep.browser_fetches = client.fallback_used
        if client.stopped:
            rep.note = (rep.note + "; " if rep.note else "") + "outlet refused repeated requests; stopped"
        rep.suggested_method = suggest_method(rep)
        log.info("%s: %d in window, %d candidates, %d relevant, %d title-only (%s)", outlet.key,
                 rep.entries_in_window, rep.candidates, rep.relevant, rep.title_only, rep.suggested_method)
        return rep

    def collect(self, outlets: list[Outlet], start: dt.date, end: dt.date, *, probe: bool = False,
                workers: int = 6) -> list[OutletReport]:
        """Outlets on the same domain run one after another in one thread, so the
        per-domain rate limit holds; different domains run in parallel."""
        by_domain: dict[str, list[Outlet]] = {}
        for o in outlets:
            by_domain.setdefault(site_of(o.row["domain"]), []).append(o)

        def run(domain: str, group: list[Outlet]) -> list[OutletReport]:
            client = OutletClient(domain, self.raw_get, cache_dir=self.out / "raw" / "direct",
                                  interval=self.interval, fallback_get=self.fallback_get)
            return [self.collect_outlet(o, client, start, end, probe) for o in group]

        reports: list[OutletReport] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(run, d, g) for d, g in by_domain.items()]
            for f in as_completed(futs):
                reports += f.result()
        reports.sort(key=lambda r: r.key)
        self.write_report(reports, probe)
        return reports

    def write_report(self, reports: list[OutletReport], probe: bool, path: Path | None = None) -> Path:
        path = path or self.out / "direct" / ("probe.csv" if probe else "report.csv")
        path.parent.mkdir(parents=True, exist_ok=True)
        cols = [k for k in asdict(reports[0]) if k not in ("files", "rejected")] if reports else []
        rejected = self.out / "direct" / "rejected.txt"
        rejected.parent.mkdir(parents=True, exist_ok=True)
        old = set(rejected.read_text().split()) if rejected.exists() else set()
        new = old | {d for r in reports for d in r.rejected}
        if new != old:
            rejected.write_text("".join(f"{d}\n" for d in sorted(new)))
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for r in reports:
                w.writerow(asdict(r))
        return path


NON_ARTICLE_SEGMENTS = re.compile(r"/(tags?|topics?|themes?|thema|dossiers?|video|videos|vidéos?|видео|відео|wideo|"
                                  r"replay|replays|podcast|podcasts|live-tv|direct-tv|"
                                  r"auteur|author|authors|page|search|recherche)(/|$)", re.I)
LANGS = ("fr", "en", "de", "es", "it", "pl", "uk", "ru", "sq", "ba", "bs", "hr", "sr", "tr", "ar", "fa", "pt", "nl",
         "ro", "hu", "cs", "sk", "el", "bg", "zh", "ja", "ko", "kk", "az", "ka", "mk", "ua")
NON_ARTICLE_HOSTS = ("video.", "videos.", "tv.", "podcast.", "podcasts.", "replay.")
VIDEO_SUFFIX = re.compile(r"_VN-?\d+\.html$|/(video|vid[eé]o|replay)-[^/]*$", re.I)
"""BFMTV ``_VN-202610050086.html`` and slugs that start with ``video-`` (TF1 Info)."""


def load_seeds(path: str | Path, registry: dict) -> dict[str, list[F.Entry]]:
    """Article URLs from other collectors' Parquet files (e.g. GDELT), grouped by registry domain."""
    import pyarrow.parquet as pq
    domains = {row["domain"].lower() for row in registry.values()}
    out: dict[str, list[F.Entry]] = {}
    files = sorted(Path(path).rglob("*.parquet")) if Path(path).is_dir() else [Path(path)]
    for f in files:
        t = pq.ParquetFile(f).read(columns=["url", "source_domain", "published_at", "title"])
        for r in t.to_pylist():
            dom = r["source_domain"] or ""
            key = next((d for d in (dom, ".".join(dom.split(".")[-2:])) if d in domains), None)
            if key:
                out.setdefault(key, []).append(F.Entry(r["url"], r["published_at"], r["title"], None, "html"))
    return out


def site_of(domain: str) -> str:
    """Registrable domain, so es.euronews.com and euronews.com share one throttle."""
    labels = domain.lower().split(".")
    n = 3 if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in ("co", "com", "org", "net", "gov", "ac") else 2
    return ".".join(labels[-n:])


def is_article_url(url: str) -> bool:
    """False for tag, author, video and podcast pages, which carry little or no text."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.startswith(NON_ARTICLE_HOSTS):
        return False
    path = unquote(parts.path)
    if path in ("", "/") or NON_ARTICLE_SEGMENTS.search(path) or VIDEO_SUFFIX.search(path):
        return False
    return True


def other_language_edition(url: str, outlet: "Outlet") -> bool:
    """True for /sq/... on an English outlet: a different language edition of the same site."""
    if outlet.prefix:
        return False  # owns() already restricts the outlet to its edition
    first = unquote(urlsplit(url).path).strip("/").split("/", 1)[0].lower()
    return first in LANGS and first != outlet.language and not (first == "ua" and outlet.language == "uk")


def clean_title(title: str | None, outlet: Outlet) -> str | None:
    """Drop a trailing " - EFE" / " | Niezalezna.pl" / " - Notizie - Ansa.it" outlet suffix."""
    if not title:
        return title
    names = {normalize(n) for n in (outlet.row.get("name") or "", outlet.row["domain"],
                                    outlet.row["domain"].rsplit(".", 1)[0]) if n}
    parts = re.split(r"\s+[|\-–—]\s+", title.strip())

    def is_outlet(seg: str) -> bool:
        n = normalize(seg)
        return n in names or any(len(x) > 3 and x in n for x in names)

    if len(parts) > 1 and is_outlet(parts[-1]):
        parts.pop()
        # a section label left before the outlet name: "... - Notizie - Ansa.it"
        if len(parts) > 1 and len(parts[-1].split()) == 1 and len(parts[-1]) <= 12:
            parts.pop()
    return " - ".join(parts)


def suggest_method(rep: OutletReport) -> str:
    """What to put in ``planned_method`` given what the run saw."""
    if rep.robots == "unreachable" or rep.robots.startswith("HTTP 403") or rep.robots.startswith("HTTP 429"):
        return "gdelt"  # refused at the door: take URLs from GDELT, text from the fetch service
    if rep.sitemaps and rep.entries_in_window:
        method = "sitemap"
    elif rep.feeds and rep.entries_in_window:
        method = "rss"
    else:
        return "gdelt"
    if rep.candidates and rep.title_only and rep.title_only >= rep.relevant:
        return f"{method} (title_only)"
    return method


def select_outlets(registry: dict, *, keys: list[str] | None = None, statuses: list[str] | None = None,
                   methods: list[str] | None = None, include_validation: bool = True) -> list[Outlet]:
    out = []
    for key, row in registry.items():
        # a bare domain picks its prefixed editions too, unless it is itself a registry key
        if keys and key not in keys and (row["domain"] not in keys or row["domain"] in registry):
            continue
        if statuses and row.get("status") not in statuses:
            continue
        if methods and row.get("planned_method") not in methods:
            continue
        if not include_validation and row.get("is_validation_set") == "yes":
            continue
        out.append(Outlet(row))
    return out


__all__ = ["DirectCollector", "Outlet", "OutletReport", "select_outlets", "suggest_method"]
