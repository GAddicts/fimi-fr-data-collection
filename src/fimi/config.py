"""Loaders for the source registry and keyword lists in ``config/``."""
from __future__ import annotations

import csv
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"


@dataclass(frozen=True)
class Keywords:
    place: tuple[str, ...]
    topic: tuple[str, ...]
    topic_infix: bool = False  # topic terms may start inside a word (German compounds)

    @property
    def all(self) -> tuple[str, ...]:
        return self.place + self.topic


def load_keywords(path: str | Path | None = None) -> dict[str, Keywords]:
    with open(path or CONFIG_DIR / "keywords.toml", "rb") as f:
        raw = tomllib.load(f)
    return {lang: Keywords(tuple(v["place"]), tuple(v["topic"]), bool(v.get("topic_infix", False)))
            for lang, v in raw.items()}


def registry_key(domain: str, path_prefix: str = "") -> str:
    """``dw.com`` or ``dw.com/ru``: one outlet can be a section of a shared domain."""
    return domain.strip().lower() + (path_prefix.strip().rstrip("/") if path_prefix else "")


def load_registry(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """Source registry keyed by ``registry_key(domain, path_prefix)``."""
    with open(path or CONFIG_DIR / "sources.csv", newline="", encoding="utf-8") as f:
        return {registry_key(row["domain"], row.get("path_prefix") or ""): row for row in csv.DictReader(f)}


def registry_domains(registry: dict) -> set[str]:
    return {key.split("/", 1)[0] for key in registry}


def lookup_source(registry: dict, canonical_url: str) -> dict[str, str] | None:
    """Registry row for a URL: the longest matching ``domain/path_prefix``, else the bare domain."""
    from urllib.parse import urlsplit
    parts = urlsplit(canonical_url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    best = None
    for key, row in registry.items():
        dom, _, prefix = key.partition("/")
        if dom != host:
            continue
        prefix = "/" + prefix if prefix else ""
        if prefix and not (path == prefix or path.startswith(prefix + "/")):
            continue
        if best is None or len(prefix) > best[0]:
            best = (len(prefix), row)
    return best[1] if best else None
