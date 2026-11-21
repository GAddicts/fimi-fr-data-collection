"""Public Telegram channels from their web preview (``https://t.me/s/<channel>``).

Telegram shows the latest ~20 posts of every public channel at ``t.me/s/<channel>``
without an account, and older ones at ``?before=<post id>``. We page back until
the window start, keep posts that match the keywords, and write one row per post:
``url = https://t.me/<channel>/<id>``, ``title`` = its first line, ``text`` = the
whole post, ``collection_method = "telegram"``.

Channels are registry rows with ``domain = t.me`` and ``path_prefix = /<channel>``
and ``planned_method = telegram``. robots.txt of t.me is obeyed and requests go
through the same polite client as ``fimi direct`` (honest User-Agent, throttle,
raw cache). No login, no API key.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from pathlib import Path

from lxml import html as lxml_html

from ..config import load_keywords, load_registry, lookup_source
from ..schema import make_record
from ..storage import write_articles
from .direct.collector import Outlet
from .direct.feeds import parse_date
from .direct.http import OutletClient, requests_get
from .direct.match import Matcher

log = logging.getLogger(__name__)


def parse_page(body: str) -> list[dict]:
    """Posts on one t.me/s page, oldest first: id, url, published_at, text, forwarded_from."""
    doc = lxml_html.fromstring(body)
    out = []
    for m in doc.xpath('//div[contains(@class, "tgme_widget_message ")][@data-post]'):
        post = m.get("data-post")  # "channel/123"
        chan, _, pid = post.partition("/")
        if not pid.isdigit():
            continue
        t = m.xpath('.//a[contains(@class, "tgme_widget_message_date")]//time/@datetime')
        texts = m.xpath('.//div[contains(@class, "tgme_widget_message_text")]')
        text = None
        if texts:
            el = texts[-1]  # the last one is the post itself; a first one may be a reply quote
            for br in el.xpath(".//br"):
                br.tail = "\n" + (br.tail or "")
            text = el.text_content().strip() or None
        fwd = m.xpath('.//*[contains(@class, "tgme_widget_message_forwarded_from_name")]')
        out.append({"id": int(pid), "channel": chan, "url": f"https://t.me/{chan}/{pid}",
                    "published_at": parse_date(t[0]) if t else None, "text": text,
                    "forwarded_from": fwd[0].text_content().strip() if fwd else None})
    out.sort(key=lambda p: p["id"])
    return out


def first_line(text: str | None, limit: int = 200) -> str | None:
    if not text:
        return None
    line = text.strip().splitlines()[0].strip()
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


class TelegramCollector:
    def __init__(self, out: str | Path, registry: dict | None = None, keywords: dict | None = None,
                 raw_get=None, interval: float = 2.0, max_pages: int = 400):
        self.out = Path(out)
        self.registry = registry if registry is not None else load_registry()
        self.keywords = keywords or load_keywords()
        self.client = OutletClient("t.me", raw_get or requests_get(), cache_dir=self.out / "raw" / "telegram",
                                   interval=interval)
        self.max_pages = max_pages

    def channel(self, outlet: Outlet, start: dt.date, end: dt.date) -> dict:
        chan = outlet.prefix.strip("/")
        rep = {"channel": chan, "pages": 0, "posts_in_window": 0, "kept": 0, "note": ""}
        matcher = Matcher(self.keywords[outlet.language])
        recs: dict[str, dict] = {}
        before = None
        for _ in range(self.max_pages):
            url = f"https://t.me/s/{chan}" + (f"?before={before}" if before else "")
            page = self.client.get(url, cache=before is not None)  # the newest page changes
            rep["pages"] += 1
            if not page.ok:
                rep["note"] = page.skipped or f"HTTP {page.status}"
                break
            posts = parse_page(page.text())
            if not posts:
                if before is None:
                    rep["note"] = "no posts (private, renamed or not a channel)"
                break
            for p in posts:
                d = p["published_at"]
                if d is None or not (start <= d.date() <= end):
                    continue
                rep["posts_in_window"] += 1
                terms = matcher.relevant(p["text"], None, domestic=outlet.domestic)
                if not terms:
                    continue
                rec = make_record(p["url"], collection_method="telegram", title=first_line(p["text"]),
                                  text=p["text"], published_at=d, language=outlet.language,
                                  source_name=outlet.row.get("name") or None, query_terms=terms,
                                  raw_path=str(self.client.cache_path(url) or "") or None)
                src = lookup_source(self.registry, rec["canonical_url"]) or outlet.row
                rec["source_type"] = src.get("source_type") or "unknown"
                recs.setdefault(rec["doc_id"], rec)
            oldest = posts[0]
            if oldest["published_at"] and oldest["published_at"].date() < start:
                break
            if before is not None and oldest["id"] >= before:
                break  # no progress
            before = oldest["id"]
        else:
            rep["note"] = f"stopped at {self.max_pages} pages"
        rep["kept"] = len(recs)
        name = f"telegram-{chan}-{start:%Y%m%d}-{end:%Y%m%d}"
        rep["files"] = [str(p) for p in write_articles(recs.values(), self.out, name=name)]
        log.info("t.me/%s: %d pages, %d posts in window, %d kept %s", chan, rep["pages"],
                 rep["posts_in_window"], rep["kept"], rep["note"])
        return rep

    def collect(self, outlets: list[Outlet], start: dt.date, end: dt.date) -> list[dict]:
        reps = []
        for o in outlets:
            try:
                reps.append(self.channel(o, start, end))
            except Exception as e:  # noqa: BLE001
                log.exception("%s failed", o.key)
                reps.append({"channel": o.prefix.strip("/"), "pages": 0, "posts_in_window": 0, "kept": 0,
                             "note": f"crashed: {type(e).__name__}: {e}"})
        return reps


CHANNEL = re.compile(r"^/[A-Za-z0-9_]{4,64}$")
