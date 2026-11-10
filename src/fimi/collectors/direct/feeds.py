"""Parsing sitemaps (plain, index and Google News), RSS and Atom into entries."""
from __future__ import annotations

import datetime as dt
import gzip
import re
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from lxml import etree, html as lxml_html

UTC = dt.timezone.utc


@dataclass
class Entry:
    url: str
    published_at: dt.datetime | None = None
    title: str | None = None
    language: str | None = None
    via: str = "sitemap"  # sitemap | rss


@dataclass
class Parsed:
    entries: list[Entry]
    children: list[tuple[str, dt.datetime | None]]
    """Child sitemaps of a sitemap index, with their lastmod."""
    kind: str  # urlset | sitemapindex | rss | atom | unknown


def parse_date(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(s)
        except (TypeError, ValueError):
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC)


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(el, name: str) -> str | None:
    for c in el.iter():
        if _local(c.tag) == name and c.text and c.text.strip():
            return c.text.strip()
    return None


def maybe_gunzip(body: bytes) -> bytes:
    return gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body


def parse(body: bytes) -> Parsed:
    body = maybe_gunzip(body).lstrip()
    try:
        root = etree.fromstring(body, parser=etree.XMLParser(recover=True, huge_tree=True,
                                                               resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError:
        root = None
    if root is None:
        return Parsed([], [], "unknown")
    kind = _local(root.tag)
    entries: list[Entry] = []
    children: list[tuple[str, dt.datetime | None]] = []
    if kind == "sitemapindex":
        for sm in root:
            if _local(sm.tag) == "sitemap":
                loc = _child_text(sm, "loc")
                if loc:
                    children.append((loc, parse_date(_child_text(sm, "lastmod"))))
    elif kind == "urlset":
        for u in root:
            if _local(u.tag) != "url":
                continue
            loc = _child_text(u, "loc")
            if not loc:
                continue
            news_date = news_title = news_lang = None
            for c in u:
                if _local(c.tag) == "news":
                    news_date = _child_text(c, "publication_date")
                    news_title = _child_text(c, "title")
                    news_lang = _child_text(c, "language")
            entries.append(Entry(loc, parse_date(news_date or _child_text(u, "lastmod")),
                                 news_title, (news_lang or "")[:2].lower() or None, "sitemap"))
    elif kind in ("rss", "rdf"):
        for item in root.iter():
            if _local(item.tag) != "item":
                continue
            link = _child_text(item, "link") or _child_text(item, "guid")
            if link and link.startswith("http"):
                entries.append(Entry(link, parse_date(_child_text(item, "pubdate") or _child_text(item, "date")),
                                     _child_text(item, "title"), None, "rss"))
        kind = "rss"
    elif kind == "feed":
        for e in root:
            if _local(e.tag) != "entry":
                continue
            link = None
            for c in e:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href")
            if link:
                entries.append(Entry(link, parse_date(_child_text(e, "published") or _child_text(e, "updated")),
                                     _child_text(e, "title"), None, "rss"))
        kind = "atom"
    return Parsed(entries, children, kind)


def feed_links(page_html: str, base_url: str) -> list[str]:
    """RSS/Atom feeds a page advertises with ``<link rel="alternate">``."""
    page_html = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", page_html)
    try:
        doc = lxml_html.fromstring(page_html, base_url=base_url)
        doc.make_links_absolute(base_url)
    except (etree.ParserError, ValueError):
        return []
    out = []
    for link in doc.xpath('//link[@rel="alternate"][@href]'):
        if re.search(r"(rss|atom)\+xml", link.get("type") or ""):
            out.append(link.get("href"))
    return list(dict.fromkeys(out))


_YM = re.compile(r"(?<!\d)(20\d\d)[-/_]?(0[1-9]|1[0-2])(?:[-/_]?(0[1-9]|[12]\d|3[01]))?(?!\d)")


def date_hint(url: str) -> tuple[int, int, int | None] | None:
    """Year, month and maybe day embedded in a sitemap URL, e.g. ``sitemap-2026-09.xml``."""
    m = _YM.search(url)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None


def child_in_window(url: str, lastmod: dt.datetime | None, start: dt.date, end: dt.date) -> bool:
    """Should we open this child sitemap for articles published in [start, end]?"""
    if lastmod is not None and lastmod.date() < start:
        return False  # nothing in it changed since before the window
    hint = date_hint(url)
    if hint:
        y, m, d = hint
        if d:
            try:
                return start <= dt.date(y, m, d) <= end
            except ValueError:
                return True
        return (start.year, start.month) <= (y, m) <= (end.year, end.month)
    return True


_URL_DAY = re.compile(r"(?<!\d)(20\d\d)[/-](0[1-9]|1[0-2])[/-](0[1-9]|[12]\d|3[01])(?!\d)"
                      r"|/(20\d\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=/|$)")  # /2026/10/18/ or /20261018/


def url_date(url: str) -> dt.datetime | None:
    """Publication day from an article URL such as ``/2026/10/18/...`` (midnight UTC)."""
    m = _URL_DAY.search(urlsplit(url).path)
    if not m:
        return None
    try:
        y, mo, d = (g for g in m.groups() if g)
        return dt.datetime(int(y), int(mo), int(d), tzinfo=UTC)
    except ValueError:
        return None
