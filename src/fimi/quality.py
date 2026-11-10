"""Corpus quality pass: publication times, text clean-up and per-article flags.

``fimi corpus`` runs this between the merge and copy detection. It fixes what
the 10 Nov review found and records how much each row can be trusted, in
``doc_meta.parquet`` (one row per ``doc_id``):

- ``published_at_source``: where the time comes from. ``page_meta`` (the
  outlet's own ``article:published_time`` or JSON-LD ``datePublished``),
  ``feed`` (news sitemap or RSS), ``url_date`` (a date in the URL),
  ``gdelt_seen`` (when GDELT first saw the page, often hours late) or
  ``date_only``. ``published_precision`` is ``datetime`` or ``date``.
  ``published_at_original`` keeps what the collector wrote.
- ``pub_day_paris``: the publication day in Paris time, the unit for daily
  statistics (summer time ended on 25 Oct).
- ``text_status``: ``full``, ``teaser`` (paywall stub), ``title_only`` or
  ``extraction_failed`` (the extractor returned a page template shared with
  other pages of the outlet, not the article).
- ``page_kind``: ``article``, ``live`` (live blog), ``show`` (radio or TV
  show page) or ``factcheck`` (a fact-check section of a news outlet; these
  belong with the validation set, not the frequency counts).
- ``lang_detected`` and ``lang_confidence`` from the text, not the registry.
- ``keyword_relevant``: the current keyword lists still match title + text.
- ``boilerplate_chars``: characters of repeated outlet boilerplate removed.

The article table keeps its schema; ``published_at`` and ``text`` hold the
corrected values. The raw HTML cache is never changed.
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa

from .config import load_keywords, load_registry, lookup_source
from .collectors.direct.feeds import url_date
from .collectors.direct.match import Matcher

log = logging.getLogger(__name__)
UTC = dt.timezone.utc
PARIS = ZoneInfo("Europe/Paris")

COUNTRY_TZ = {
    "FR": "Europe/Paris", "BE": "Europe/Brussels", "DE": "Europe/Berlin", "AT": "Europe/Vienna",
    "CH": "Europe/Zurich", "ES": "Europe/Madrid", "IT": "Europe/Rome", "PL": "Europe/Warsaw",
    "UA": "Europe/Kyiv", "RU": "Europe/Moscow", "BY": "Europe/Minsk", "LV": "Europe/Riga",
    "GB": "Europe/London", "IE": "Europe/Dublin", "US": "America/New_York", "CA": "America/Toronto",
    "TR": "Europe/Istanbul", "IR": "Asia/Tehran", "CN": "Asia/Shanghai", "QA": "Asia/Qatar",
    "DZ": "Africa/Algiers", "MA": "Africa/Casablanca", "CU": "America/Havana",
    "VE": "America/Caracas", "AR": "America/Argentina/Buenos_Aires", "AL": "Europe/Tirane",
    "NL": "Europe/Amsterdam", "LU": "Europe/Luxembourg", "PT": "Europe/Lisbon",
}

META_SCHEMA = pa.schema([
    ("doc_id", pa.string()),
    ("published_at_original", pa.timestamp("us", tz="UTC")),
    ("published_at_source", pa.string()),
    ("published_precision", pa.string()),
    ("pub_day_paris", pa.date32()),
    ("text_status", pa.string()),
    ("page_kind", pa.string()),
    ("lang_detected", pa.string()),
    ("lang_confidence", pa.float32()),
    ("keyword_relevant", pa.bool_()),
    ("boilerplate_chars", pa.int32()),
    ("text_chars", pa.int32()),
])

# ---- publication times ---------------------------------------------------------

_META_KEYS = ("article:published_time", "og:article:published_time", "datepublished",
              "date_published", "pubdate", "publishdate", "publish-date", "parsely-pub-date",
              "sailthru.date", "dc.date.issued", "dcterms.created", "date")
_META_RX = re.compile(
    r"<meta\b(?=[^>]*\b(?:property|name|itemprop)\s*=\s*[\"']([^\"']+)[\"'])"
    r"(?=[^>]*\bcontent\s*=\s*[\"']([^\"']+)[\"'])[^>]*>", re.I)
_JSONLD_RX = re.compile(r"\"datePublished\"\s*:\s*\"([^\"]+)\"")


def _parse(value: str, tz: ZoneInfo) -> tuple[dt.datetime, bool] | None:
    """(UTC time, has_time_of_day). Naive values are read in the outlet's timezone."""
    v = value.strip().replace("Z", "+00:00")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        d = dt.date.fromisoformat(v)
        return dt.datetime(d.year, d.month, d.day, tzinfo=UTC), False
    v = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)  # +0200 -> +02:00
    try:
        t = dt.datetime.fromisoformat(v.replace(" ", "T", 1))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=tz)
    return t.astimezone(UTC), True


def page_time(html: str, tz: ZoneInfo) -> tuple[dt.datetime, bool] | None:
    """The outlet's own publication time from meta tags or JSON-LD, best tag first."""
    found: dict[str, str] = {}
    for key, val in _META_RX.findall(html[:300_000]):
        found.setdefault(key.strip().lower(), val)
    m = _JSONLD_RX.search(html)
    if m:
        found.setdefault("jsonld", m.group(1))
    for key in ("article:published_time", "og:article:published_time", "jsonld") + _META_KEYS[2:]:
        if key in found:
            p = _parse(found[key], tz)
            if p and dt.datetime(2020, 1, 1, tzinfo=UTC) < p[0] < dt.datetime(2030, 1, 1, tzinfo=UTC):
                return p
    return None


def read_cached(raw_path: str | None, base: Path) -> str | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if not p.is_absolute() and not p.exists():
        p = base / raw_path
    try:
        with gzip.open(p, "rb") as f:
            body = f.read()
    except (OSError, EOFError):
        return None
    if body[:1] == b"{":  # cache entries may hold JSON-wrapped responses
        try:
            body = json.loads(body).get("body", "").encode()
        except (ValueError, AttributeError):
            pass
    return body.decode("utf-8", "replace")


def _midnight(t: dt.datetime | None) -> bool:
    return t is not None and t.astimezone(UTC).time() == dt.time()


def fix_time(row: dict, html: str | None, tz: ZoneInfo, gdelt_seen: dt.datetime | None
             ) -> tuple[dt.datetime | None, str, str]:
    """(published_at, source, precision) for one row."""
    cur = row.get("published_at")
    method = row["collection_method"]
    u = url_date(row["url"])
    meta = page_time(html, tz) if html else None
    if meta:
        t, has_time = meta
        local_day = t.astimezone(tz).date()
        # the URL date is set at publication; a page date far from it is an update time
        if u is None or abs((local_day - u.date()).days) <= 1:
            if has_time:
                return t, "page_meta", "datetime"
            if cur is None or _midnight(cur) or method in ("gdelt", "html"):
                return dt.datetime(local_day.year, local_day.month, local_day.day, tzinfo=UTC), "page_meta", "date"
    if cur is None:
        return None, "none", "none"
    if method == "gdelt" or (gdelt_seen is not None and cur == gdelt_seen):
        return cur, "gdelt_seen", "datetime"
    if _midnight(cur):
        return cur, ("url_date" if u and u.date() == cur.date() else "date_only"), "date"
    if method in ("sitemap", "rss"):
        return cur, "feed", "datetime"
    return cur, method, "datetime"


# ---- text --------------------------------------------------------------------

def _paragraphs(text: str) -> list[str]:
    return [p for p in text.split("\n")]


def _phash(p: str) -> str:
    return hashlib.blake2b(" ".join(p.split()).casefold().encode(), digest_size=8).hexdigest()


def strip_boilerplate(rows: list[dict], min_share: float = 0.05, min_docs: int = 5) -> dict[str, int]:
    """Drop paragraphs that recur across an outlet's pages (newsletter blurbs, credits,
    'read also' boxes). Returns characters removed per doc_id. A page whose whole
    text was boilerplate keeps its text: it is a template page (see find_templates)."""
    by_outlet: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("text"):
            by_outlet[r["source_domain"]].append(r)
    removed: dict[str, int] = {}
    for outlet, rs in by_outlet.items():
        if len(rs) < 10:
            continue
        df = Counter()
        for r in rs:
            df.update({_phash(p) for p in _paragraphs(r["text"]) if len(p.strip()) >= 20})
        cut = max(min_docs, int(min_share * len(rs)))
        common = {h for h, n in df.items() if n >= cut}
        if not common:
            continue
        for r in rs:
            keep, gone = [], 0
            for p in _paragraphs(r["text"]):
                if len(p.strip()) >= 20 and _phash(p) in common:
                    gone += len(p)
                else:
                    keep.append(p)
            new = "\n".join(keep).strip()
            if gone and new:
                removed[r["doc_id"]] = gone
                r["text"] = new
    return removed


def _text_key(t: str) -> str:
    return hashlib.blake2b(" ".join(t.split()).encode(), digest_size=12).hexdigest()


def find_templates(rows: list[dict]) -> set[str]:
    """doc_ids whose text is identical to another page of the same outlet."""
    seen: dict[tuple, list[str]] = defaultdict(list)
    for r in rows:
        if r.get("text"):
            seen[(r["source_domain"], _text_key(r["text"]))].append(r["doc_id"])
    return {d for ids in seen.values() if len(ids) > 1 for d in ids}


def reextract(html: str, url: str) -> str | None:
    import trafilatura
    t = trafilatura.extract(html, url=url, favor_recall=True, include_comments=False, include_tables=False)
    return t.strip() if t else None


_TEASER_RX = re.compile(
    r"réservé aux abonnés|article réservé|il vous reste \d+ ?%|abonnez-vous pour lire|"
    r"reserved for subscribers|subscribe to (?:continue|read)|"
    r"nur für abonnenten|jetzt weiterlesen mit|zugang zu allen artikeln|"
    r"riservato agli abbonati|contenuto riservato|abbonati per (?:leggere|continuare)|"
    r"exclusivo para suscriptores|contenido exclusivo para|"
    r"tylko dla subskrybentów|dostęp do całego artykułu|"
    r"доступно только подписчикам|материал доступен", re.I)

_LIVE_URL = re.compile(
    r"(?:^|[/_-])(?:live|lives|direct|en-direct|liveblog|live-blog|ticker|liveticker|newsblog|"
    r"diretta|in-diretta|directo|en-directo|en-vivo|onlajn|online-translyatsiya)(?:[/_.-]|$)", re.I)
_TIMESTAMP_LINE = re.compile(r"^\s*(?:\d{1,2}[:h.]\d{2})\b", re.M)
_FACTCHECK_URL = re.compile(
    r"les-decodeurs|checknews|vrai-ou-fake|vrai-ou-faux|info-ou-intox|fact-?check|faktencheck|"
    r"euroverify|les-verificateurs|fake-off|desintox|verificat", re.I)
_SHOW_URL = {"europe1.fr": re.compile(r"^/emissions/")}


def page_kind(row: dict) -> str:
    from urllib.parse import urlsplit
    path = urlsplit(row["url"]).path
    if _FACTCHECK_URL.search(path):
        return "factcheck"
    rx = _SHOW_URL.get(row["source_domain"])
    if rx and rx.search(path):
        return "show"
    text = row.get("text") or ""
    if _LIVE_URL.search(path) or (len(text) > 20_000 and len(_TIMESTAMP_LINE.findall(text)) >= 8):
        return "live"
    return "article"


def text_status(row: dict, templates: set[str], paywall: str) -> str:
    text = row.get("text")
    if not text:
        return "title_only"
    if row["doc_id"] in templates:
        return "extraction_failed"
    tail = text[-600:]
    if _TEASER_RX.search(tail) or (paywall in ("yes", "partial") and len(text) < 1200
                                   and _TEASER_RX.search(text)):
        return "teaser"
    return "full"


# ---- language ----------------------------------------------------------------

_DETECTOR = None


def _detector():
    global _DETECTOR
    if _DETECTOR is None:
        from lingua import Language, LanguageDetectorBuilder
        langs = [Language.FRENCH, Language.ENGLISH, Language.GERMAN, Language.SPANISH, Language.ITALIAN,
                 Language.POLISH, Language.UKRAINIAN, Language.RUSSIAN, Language.DUTCH, Language.PORTUGUESE,
                 Language.BELARUSIAN, Language.ALBANIAN, Language.CATALAN, Language.ARABIC]
        _DETECTOR = LanguageDetectorBuilder.from_languages(*langs).with_preloaded_language_models().build()
    return _DETECTOR


def detect_language(title: str | None, text: str | None) -> tuple[str | None, float | None]:
    probe = " ".join(x for x in (title, (text or "")[:1500]) if x).strip()
    if len(probe) < 20:
        return None, None
    try:
        det = _detector()
    except ImportError:
        return None, None
    conf = det.compute_language_confidence_values(probe)
    if not conf:
        return None, None
    top = conf[0]
    return top.language.iso_code_639_1.name.lower(), round(float(top.value), 3)


# ---- driver ------------------------------------------------------------------

def run(rows: list[dict], gdelt_seen: dict[str, dt.datetime], base: Path,
        registry: dict | None = None, keywords: dict | None = None,
        detect_lang: bool = True) -> tuple[list[dict], dict]:
    """Fix rows in place and return (doc_meta rows, stats)."""
    registry = registry if registry is not None else load_registry()
    keywords = keywords or load_keywords()
    matchers = {lang: Matcher(kw) for lang, kw in keywords.items()}
    src = {r["doc_id"]: (lookup_source(registry, r["canonical_url"]) or {}) for r in rows}
    stats: Counter = Counter()

    # 0. outlet typing from the current registry (rows keep what the collector saw)
    for r in rows:
        s = src[r["doc_id"]]
        if s.get("source_type") and s["source_type"] != r.get("source_type"):
            r["source_type"] = s["source_type"]
            stats["source_type_updated"] += 1

    # 1. times, from the cached page where we have one
    times = {}
    for r in rows:
        s = src[r["doc_id"]]
        tz = ZoneInfo(COUNTRY_TZ.get(s.get("country", ""), "UTC"))
        html = read_cached(r.get("raw_path"), base)
        orig = r.get("published_at")
        t, source, prec = fix_time(r, html, tz, gdelt_seen.get(r["doc_id"]))
        times[r["doc_id"]] = (orig, source, prec)
        if t != orig:
            stats["time_changed"] += 1
        r["published_at"] = t
        stats[f"time_{source}"] += 1

    # 2. text: repeated outlet boilerplate, then template pages
    removed = strip_boilerplate(rows)
    stats["boilerplate_docs"] = len(removed)
    templates = find_templates(rows)
    stats["template_docs"] = len(templates)
    fixed = set()
    for r in rows:
        if r["doc_id"] not in templates:
            continue
        html = read_cached(r.get("raw_path"), base)
        new = reextract(html, r["url"]) if html else None
        if new and len(new) >= 300 and _text_key(new) != _text_key(r["text"]):
            r["text"] = new
            fixed.add(r["doc_id"])
    templates = find_templates(rows)  # what re-extraction could not separate
    stats["template_reextracted"] = len(fixed - templates)
    stats["template_unresolved"] = len(templates)

    # 3. per-row flags
    meta = []
    for r in rows:
        s = src[r["doc_id"]]
        orig, source, prec = times[r["doc_id"]]
        lang = r.get("language")
        m = matchers.get(lang)
        rel = None
        if m is not None:
            rel = m.relevant(r.get("title"), r.get("text"), domestic=s.get("country") == "FR") is not None
        ld, lc = detect_language(r.get("title"), r.get("text")) if detect_lang else (None, None)
        if ld and lang and ld != lang and (lc or 0) >= 0.9:
            stats["lang_mismatch"] += 1
        status = text_status(r, templates, (s.get("paywall") or "").strip())
        kind = page_kind(r)
        stats[f"status_{status}"] += 1
        stats[f"kind_{kind}"] += 1
        t = r.get("published_at")
        meta.append({
            "doc_id": r["doc_id"], "published_at_original": orig, "published_at_source": source,
            "published_precision": prec,
            "pub_day_paris": (t.astimezone(PARIS).date() if t and prec == "datetime" else t.date() if t else None),
            "text_status": status, "page_kind": kind, "lang_detected": ld, "lang_confidence": lc,
            "keyword_relevant": rel, "boilerplate_chars": removed.get(r["doc_id"], 0),
            "text_chars": len(r.get("text") or ""),
        })
    return meta, dict(stats)
