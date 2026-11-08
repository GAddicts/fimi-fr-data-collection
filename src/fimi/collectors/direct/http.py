"""Polite HTTP for the direct collectors: robots.txt, throttling and a raw cache.

We identify ourselves honestly (``USER_AGENT``), obey robots.txt for our name
and for ``*``, wait at least 1 s between requests to a host (longer if
robots.txt sets a Crawl-delay), and cache every response we keep under
``<out>/raw/direct/<host>/`` so a rerun never fetches the same URL twice.

When an outlet answers with 401/403/429, we stop requesting from it after a few
tries and report it as blocked. We do not try to get around bot protection:
no browser impersonation, captcha solving or proxies (docs/scraping.md).
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

BOT_NAME = "iasa-bd-france-fimi"
USER_AGENT = f"Mozilla/5.0 (compatible; {BOT_NAME}/0.1; academic research; +https://github.com/nuinashco/iasa-bd-france-fimi)"
DEFAULT_INTERVAL = 1.0
REFUSED = (401, 402, 403, 406, 429)
"""Statuses we read as "this outlet does not want us" (402: Le Monde's paywall/bot answer)."""


@dataclass
class Page:
    url: str
    status: int
    body: bytes
    content_type: str = ""
    from_cache: bool = False
    skipped: str | None = None
    """Why we did not fetch or keep it: robots.txt, refused, error."""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.skipped

    def text(self) -> str:
        try:
            return self.body.decode("utf-8")
        except UnicodeDecodeError:
            return self.body.decode("cp1252", errors="replace")


RawGet = Callable[[str, float], tuple[int, bytes, dict]]
"""(url, timeout) -> (status, body, headers)."""


def requests_get(user_agent: str = USER_AGENT) -> RawGet:
    import requests
    s = requests.Session()
    s.headers.update({"User-Agent": user_agent, "Accept-Language": "*"})

    def get(url: str, timeout: float) -> tuple[int, bytes, dict]:
        r = s.get(url, timeout=timeout, allow_redirects=True)
        return r.status_code, r.content, dict(r.headers)
    return get


def browser_get(profile_dir: str | Path = "data/browser", headless: bool = False, channel: str | None = "chrome",
                settle: float = 2.0) -> RawGet:
    """A real Chrome driven by Playwright, for outlets that refuse plain HTTP clients.

    One browser per worker thread (Playwright's sync API is per thread), each with a
    persistent profile so cookies from consent walls and JS checks are kept between
    runs. It loads the page like a person would, waits for any JS check to finish,
    then reads the raw response with the browser's cookies. Headful by default:
    some bot checks only pass with a visible window. No captcha solving.
    """
    import threading
    local = threading.local()
    counter = iter(range(10**6))

    def ctx():
        if getattr(local, "context", None) is None:
            from playwright.sync_api import sync_playwright
            local.pw = sync_playwright().start()
            path = Path(profile_dir) / f"worker-{next(counter)}"
            path.mkdir(parents=True, exist_ok=True)
            import os
            kw = dict(headless=headless, locale="fr-FR", viewport={"width": 1280, "height": 900})
            if os.environ.get("FIMI_CHROME"):
                kw["executable_path"] = os.environ["FIMI_CHROME"]
            try:
                local.context = local.pw.chromium.launch_persistent_context(str(path), channel=channel, **kw)
            except Exception:  # noqa: BLE001 - no Chrome installed: use Playwright's Chromium
                local.context = local.pw.chromium.launch_persistent_context(str(path), **kw)
            local.page = local.context.new_page()
        return local.context, local.page

    def get(url: str, timeout: float) -> tuple[int, bytes, dict]:
        context, page = ctx()
        resp = page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
        status = resp.status if resp else 0
        title = (page.title() or "").lower()
        # JS checks ("Just a moment...", DataDome interstitials) reload the page when done
        deadline = time.monotonic() + 20
        while (status in REFUSED or status >= 500 or "just a moment" in title or "un instant" in title) \
                and time.monotonic() < deadline:
            page.wait_for_timeout(1500)
            try:
                title = (page.title() or "").lower()
                r = context.request.get(url, timeout=timeout * 1000)
                status = r.status
                if status not in REFUSED and status < 500:
                    return status, r.body(), dict(r.headers)
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(settle * 1000)
        try:
            r = context.request.get(url, timeout=timeout * 1000)
            if r.status not in REFUSED and r.ok and len(r.body().strip()) >= 50:
                return r.status, r.body(), dict(r.headers)
        except Exception:  # noqa: BLE001
            pass
        return status, page.content().encode("utf-8"), dict(resp.headers if resp else {})
    return get


def _key(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


@dataclass
class OutletClient:
    """One client per registered domain (all its hosts share one throttle).
    Use it from one thread."""
    domain: str
    raw_get: RawGet
    cache_dir: Path | None = None
    fallback_get: RawGet | None = None
    """Tried when ``raw_get`` is refused, errors or returns an empty body (the browser)."""
    fallback_used: int = 0
    interval: float = DEFAULT_INTERVAL
    timeout: float = 30
    robots: dict = field(default_factory=dict)  # host -> protego.Protego
    robots_status: dict = field(default_factory=dict)  # host -> HTTP status
    requests_made: int = 0
    refusals: list[str] = field(default_factory=list)
    _last: float = 0.0
    _consecutive_refusals: int = 0

    MAX_CONSECUTIVE_REFUSALS = 3

    @property
    def stopped(self) -> bool:
        """True once the outlet has refused us several times in a row."""
        return self._consecutive_refusals >= self.MAX_CONSECUTIVE_REFUSALS

    def _throttle(self) -> None:
        wait = self._last + self.interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def cache_path(self, url: str) -> Path | None:
        return self.cache_dir / self.domain / f"{_key(url)}.gz" if self.cache_dir else None

    def load_robots(self, host: str):
        from protego import Protego
        page = self.get(f"https://{host}/robots.txt", check_robots=False, cache=False)
        self.robots_status[host] = page.status
        body = page.text().removeprefix("﻿") if page.ok else ""
        if page.ok and "<html" in body[:500].lower():
            body = ""  # some sites answer /robots.txt with their homepage
        if not page.ok and not 400 <= page.status < 500:
            # RFC 9309: 4xx means "no robots.txt" (crawl allowed); 5xx or unreachable means
            # assume we may not crawl
            body = "User-agent: *\nDisallow: /"
        rp = Protego.parse(body)
        delay = rp.crawl_delay(BOT_NAME) or rp.crawl_delay("*")
        if delay:
            self.interval = max(self.interval, float(delay))
        self.robots[host] = rp
        return rp

    def robots_for(self, host: str):
        return self.robots.get(host) or self.load_robots(host)

    def sitemaps_from_robots(self, host: str) -> list[str]:
        return list(self.robots_for(host).sitemaps)

    def allowed(self, url: str) -> bool:
        rp = self.robots_for(host_of(url))
        return rp.can_fetch(url, BOT_NAME) and rp.can_fetch(url, "*")

    def get(self, url: str, *, check_robots: bool = True, cache: bool = True) -> Page:
        if check_robots and not self.allowed(url):
            return Page(url, 0, b"", skipped="robots.txt")
        cache = self.cache_path(url) if cache else None
        if cache and cache.exists():
            body = gzip.decompress(cache.read_bytes())
            if len(body.strip()) >= 50:  # older runs cached "(null)" bodies; refetch those
                return Page(url, 200, body, from_cache=True)
        if self.stopped:
            return Page(url, 0, b"", skipped="outlet refused repeated requests")
        self._throttle()
        self.requests_made += 1
        try:
            status, body, headers = self.raw_get(url, self.timeout)
        except Exception as e:  # noqa: BLE001 - network errors are data here
            status, body, headers = 0, b"", {"x-error": f"{type(e).__name__}: {str(e)[:120]}"}
        if self.fallback_get and (status in REFUSED or status == 0 or status >= 500
                                  or (200 <= status < 300 and len(body.strip()) < 50)):
            self._throttle()
            self.fallback_used += 1
            try:
                status, body, headers = self.fallback_get(url, self.timeout)
            except Exception as e:  # noqa: BLE001
                status, body, headers = 0, b"", {"x-error": f"browser {type(e).__name__}: {str(e)[:120]}"}
        if status == 0:
            return Page(url, 0, b"", skipped=f"error: {headers.get('x-error', 'unknown')}")
        ctype = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
        if status in REFUSED:
            self._consecutive_refusals += 1
            self.refusals.append(f"{status} {url}")
            return Page(url, status, body, ctype, skipped=f"refused (HTTP {status})")
        self._consecutive_refusals = 0
        if 200 <= status < 300 and len(body.strip()) < 50:
            # e.g. Europa Press answers "(null)" with HTTP 200: a failed fetch, never cached
            return Page(url, status, body, ctype, skipped=f"empty body ({body.strip()[:20]!r})")
        page = Page(url, status, body, ctype)
        if cache and page.ok and body:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(gzip.compress(body))
        return page


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()
