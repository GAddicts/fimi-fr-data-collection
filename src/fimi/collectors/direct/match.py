"""Keyword matching on titles, URL slugs and article text.

Matching is case- and accent-insensitive and works on word prefixes, so
``grève`` matches ``grèves`` and ``protest`` matches ``protesters``. Multi-word
terms match as phrases. The lists are the shared ones in config/keywords.toml.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from ...config import Keywords


def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("’", "'")
    return re.sub(r"\s+", " ", s)


def slug_text(url: str) -> str:
    """The words in a URL path: ``/2026/10/18/greve-a-paris_123.html`` -> ``2026 10 18 greve a paris 123 html``."""
    return re.sub(r"[-_/.+%,]+", " ", unquote(urlsplit(url).path))


@dataclass
class Matcher:
    keywords: Keywords

    def __post_init__(self):
        def rx(terms, infix=False):
            alts = sorted({re.escape(normalize(t)) for t in terms}, key=len, reverse=True)
            # word start; Cyrillic and Latin both count as word characters for \b in Python.
            # With infix, a term may also start inside a word (German "Schülerproteste").
            start = "" if infix else r"(?<!\w)"
            return re.compile(start + "(" + "|".join(alts) + r")", re.UNICODE) if alts else None
        self._place = rx(self.keywords.place)
        self._topic = rx(self.keywords.topic, self.keywords.topic_infix)
        self._by_norm = {normalize(t): t for t in self.keywords.all}

    def terms(self, text: str) -> tuple[list[str], list[str]]:
        t = normalize(text)
        place = sorted({self._by_norm[m] for m in self._place.findall(t)}) if self._place else []
        topic = sorted({self._by_norm[m] for m in self._topic.findall(t)}) if self._topic else []
        return place, topic

    def candidate(self, title: str | None, url: str, *, domestic: bool) -> bool:
        """Cheap first pass on what we know before fetching the article.

        French outlets write about France all the time, so for them a topic term
        is required. Foreign outlets need a place term or a topic term; the full
        text check after fetching asks for both.
        """
        place, topic = self.terms(f"{title or ''} {slug_text(url)}")
        return bool(topic) if domestic else bool(place or topic)

    def relevant(self, title: str | None, text: str | None = None, *, domestic: bool = False) -> list[str] | None:
        """Matched terms if title + text has a place term AND a topic term, else None.
        For French outlets (``domestic``) a topic term is enough: they rarely name France.

        With body text, the topic also has to be more than a passing mention: a
        topic term in the title, or topic terms at least twice in the text. That
        drops e.g. a tennis report from Paris with one aside about a strike.
        """
        place, topic = self.terms(f"{title or ''} {text or ''}")
        if not topic or not (place or domestic):
            return None
        if text is not None and not self.terms(title or "")[1]:
            if len(self._topic.findall(normalize(text))) < 2:
                return None
        return place + topic
