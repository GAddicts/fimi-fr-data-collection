"""Article text from HTML with trafilatura."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .feeds import parse_date


@dataclass
class Article:
    title: str | None
    text: str | None
    author: str | None
    published_at: dt.datetime | None


def extract(html: str, url: str) -> Article | None:
    import trafilatura
    doc = trafilatura.bare_extraction(html, url=url, with_metadata=True, include_comments=False,
                                      include_tables=False, favor_precision=True)
    if doc is None:
        return None
    d = doc if isinstance(doc, dict) else doc.as_dict()
    text = (d.get("text") or "").strip() or None
    return Article(d.get("title") or None, text, d.get("author") or None, parse_date(d.get("date")))
