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

    @property
    def all(self) -> tuple[str, ...]:
        return self.place + self.topic


def load_keywords(path: str | Path | None = None) -> dict[str, Keywords]:
    with open(path or CONFIG_DIR / "keywords.toml", "rb") as f:
        raw = tomllib.load(f)
    return {lang: Keywords(tuple(v["place"]), tuple(v["topic"])) for lang, v in raw.items()}


def load_registry(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """Source registry keyed by domain."""
    with open(path or CONFIG_DIR / "sources.csv", newline="", encoding="utf-8") as f:
        return {row["domain"].strip().lower(): row for row in csv.DictReader(f)}
