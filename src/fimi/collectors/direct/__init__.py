"""A: direct collection from outlet sites (robots.txt, news sitemaps, RSS)."""
from .collector import DirectCollector, Outlet, OutletReport, select_outlets

__all__ = ["DirectCollector", "Outlet", "OutletReport", "select_outlets"]
