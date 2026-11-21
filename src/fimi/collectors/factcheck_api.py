"""Fact-checks (ClaimReview) about the protests from the Google Fact Check Tools API.

One row per fact-check article: ``url`` = the review, ``title`` = the review title
or the claim, ``text`` = "Claim: ... / Claimant: ... / Rating: ...",
``published_at`` = the review date, ``source_type = factcheck``,
``collection_method = "api"``. These are the ground truth for known false claims
(validation set), not news coverage.

Needs ``FACTCHECK_API_KEY``: a Google Cloud API key with the Fact Check Tools API
enabled (free).
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from pathlib import Path

import requests

from ..config import load_keywords, load_registry, lookup_source
from ..schema import make_record
from ..storage import write_articles
from .direct.feeds import parse_date

log = logging.getLogger(__name__)
API = "https://factchecktools.googleapis.com/v1alpha1/claims:search"
# (query, languageCode) pairs; the API matches words in the claim text
QUERIES = [("France manifestations", "fr"), ("grève France", "fr"), ("émeutes France", "fr"), ("Macron manifestation", "fr"),
           ("Paris manifestation", "fr"), ("France protests", "en"), ("France riots", "en"), ("Paris protest", "en"),
           ("Frankreich Proteste", "de"), ("Francia protestas", "es"), ("Francia proteste", "it"),
           ("Francja protesty", "pl"), ("Франция протесты", "ru"), ("Франція протести", "uk")]


def claims(key: str, query: str, lang: str, max_age_days: int, session: requests.Session) -> list[dict]:
    out, token = [], None
    for _ in range(20):
        params = {"query": query, "languageCode": lang, "maxAgeDays": max_age_days, "pageSize": 100, "key": key}
        if token:
            params["pageToken"] = token
        r = session.get(API, params=params, timeout=60)
        if not r.ok:
            log.warning("%s/%s: HTTP %s %s", query, lang, r.status_code, r.text[:200])
            break
        data = r.json()
        out += data.get("claims", [])
        token = data.get("nextPageToken")
        if not token:
            break
        time.sleep(1)
    return out


def collect(key: str, out: str | Path, start: dt.date, end: dt.date) -> tuple[list[Path], dict]:
    registry, kw = load_registry(), load_keywords()
    s = requests.Session()
    max_age = (dt.date.today() - start).days + 1
    recs: dict[str, dict] = {}
    stats = {"claims": 0, "reviews_in_window": 0}
    for query, lang in QUERIES:
        for c in claims(key, query, lang, max_age, s):
            stats["claims"] += 1
            for rv in c.get("claimReview", []):
                d = parse_date(rv.get("reviewDate"))
                if not rv.get("url") or d is None or not (start <= d.date() <= end):
                    continue
                stats["reviews_in_window"] += 1
                text = "\n".join(x for x in (f"Claim: {c.get('text', '')}",
                                             f"Claimant: {c['claimant']}" if c.get("claimant") else "",
                                             f"Claim date: {c['claimDate']}" if c.get("claimDate") else "",
                                             f"Rating: {rv.get('textualRating', '')}",
                                             f"Publisher: {rv.get('publisher', {}).get('name', '')}") if x)
                rlang = (rv.get("languageCode") or lang)[:2]
                rec = make_record(rv["url"], collection_method="api", title=rv.get("title") or c.get("text"),
                                  text=text, published_at=d, language=rlang if rlang in kw else None,
                                  source_name=rv.get("publisher", {}).get("name"), source_type="factcheck",
                                  query_terms=[query])
                src = lookup_source(registry, rec["canonical_url"])
                if src and src.get("source_name"):
                    rec["source_name"] = src["name"]
                recs.setdefault(rec["doc_id"], rec)
    stats["rows"] = len(recs)
    return write_articles(recs.values(), out, name=f"factcheckapi-{start:%Y%m%d}-{end:%Y%m%d}"), stats
