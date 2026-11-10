"""URL canonicalisation and the doc_id primary key.

Every collector must derive ``doc_id`` the same way, otherwise the same
article found by A (direct) and B (aggregators) will not merge.
"""
from __future__ import annotations

import hashlib
import html
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Query parameters that only track the click and never change the page.
TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "igshid", "mc_cid", "mc_eid",
    "ref", "ref_src", "cmpid", "xtor", "at_medium", "at_campaign", "ito",
    "ns_mchannel", "ns_source", "ns_campaign", "ns_linkname", "ocid", "smid",
}
TRACKING_PREFIXES = ("utm_", "at_", "pk_", "mtm_")


def _is_tracking(key: str) -> bool:
    k = key.lower()
    return k in TRACKING_PARAMS or k.startswith(TRACKING_PREFIXES)


def canonicalize_url(url: str) -> str:
    """Return a stable form of ``url``.

    Lowercases scheme and host, drops ``www.``, default ports, the fragment,
    tracking parameters and a trailing slash, and sorts the remaining query.
    It does not follow redirects; resolve those before calling this.
    """
    # URLs scraped out of HTML sometimes keep "&amp;", which hides tracking keys
    parts = urlsplit(html.unescape(url.strip()))
    scheme = (parts.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                             if not _is_tracking(k)))
    return urlunsplit((scheme, netloc, path, query, ""))


def domain_of(url: str) -> str:
    """Registered host of ``url`` without ``www.``, e.g. ``lemonde.fr``."""
    host = (urlsplit(url.strip()).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def make_doc_id(canonical_url: str) -> str:
    """sha1 hex digest of the canonical URL."""
    return hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()
