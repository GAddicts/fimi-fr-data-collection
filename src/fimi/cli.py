"""Command line: ``fimi validate``, ``fimi gdelt``, ``fimi direct`` and ``fimi exorde``."""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys

from .config import load_registry
from .validate import validate_path


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def cmd_validate(args) -> int:
    registry = None if args.no_registry else load_registry(args.registry)
    reports = validate_path(args.path, registry=registry, strict=args.strict)
    if not reports:
        print(f"no .parquet files under {args.path}")
        return 1
    bad = 0
    for r in reports:
        if r.errors or r.warnings or args.verbose:
            print(f"{'FAIL' if r.errors else 'ok  '} {r.path} ({r.rows} rows)")
            for e in r.errors:
                print(f"  error: {e}")
            for w in r.warnings:
                print(f"  warning: {w}")
        bad += not r.ok
    print(f"{len(reports) - bad}/{len(reports)} files valid, {sum(r.rows for r in reports)} rows")
    return 1 if bad else 0


def cmd_gdelt(args) -> int:
    from .collectors.gdelt_doc import GDELT_LANG, Collector
    langs = args.lang.split(",") if args.lang else list(GDELT_LANG)
    unknown = set(langs) - set(GDELT_LANG)
    if unknown:
        sys.exit(f"unknown language codes: {sorted(unknown)}; use {sorted(GDELT_LANG)}")
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    files = Collector(args.out).collect(langs, args.start, end)
    print(f"wrote {len(files)} files under {args.out}/articles")
    return 0


def cmd_direct(args) -> int:
    from .collectors.direct import DirectCollector, select_outlets
    registry = load_registry(args.registry)
    outlets = select_outlets(registry, keys=args.outlet.split(",") if args.outlet else None,
                             statuses=args.status.split(",") if args.status else None,
                             methods=args.method.split(",") if args.method else None)
    if not outlets:
        sys.exit("no outlets match; check --outlet/--status/--method against config/sources.csv")
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    from .collectors.direct.collector import load_seeds
    seeds = load_seeds(args.seed, registry) if args.seed else None
    col = DirectCollector(args.out, registry=registry, max_sitemaps=args.max_sitemaps,
                          max_articles=args.max_articles, seeds=seeds)
    reports = col.collect(outlets, args.start, end, probe=args.probe, workers=args.workers)
    print(f"{'outlet':28} {'method':10} {'window':>7} {'cands':>6} {'seed':>5} {'kept':>5} {'title':>5} "
          f"{'refused':>7} {'retry':>5}  suggested")
    for r in reports:
        print(f"{r.key[:28]:28} {r.planned_method[:10]:10} {r.entries_in_window:7} {r.candidates:6} {r.seeded:5} "
              f"{r.relevant:5} {r.title_only:5} {r.refused:7} {r.browser_fetches:5}  {r.suggested_method}  {r.note[:60]}")
    kind = "probe.csv" if args.probe else "report.csv"
    print(f"\nreport: {args.out}/direct/{kind}")
    return 0


def cmd_gdelt_gkg(args) -> int:
    from .collectors.gdelt_gkg import GkgCollector
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    files = GkgCollector(args.out).collect(args.start, end)
    print(f"wrote {len(files)} files under {args.out}/articles")
    return 0


def cmd_exorde(args) -> int:
    from .social.exorde import convert_dir
    files = convert_dir(args.src, args.out, keep_pii=args.keep_pii, overwrite=args.overwrite)
    print(f"wrote {len(files)} files under {args.out}/social/exorde")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fimi")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="check Parquet files against the article schema")
    v.add_argument("path", help="a .parquet file or a folder")
    v.add_argument("--registry", help="source registry CSV (default config/sources.csv)")
    v.add_argument("--no-registry", action="store_true", help="skip the source registry check")
    v.add_argument("--strict", action="store_true", help="unregistered domains are errors, not warnings")
    v.set_defaults(func=cmd_validate)

    g = sub.add_parser("gdelt", help="pull article URLs from the GDELT DOC API")
    g.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    g.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    g.add_argument("--lang", help="comma-separated ISO codes, default all 8")
    g.add_argument("--out", default="data")
    g.set_defaults(func=cmd_gdelt)

    d = sub.add_parser("direct", help="collect from outlet sites via robots.txt, news sitemaps and RSS")
    d.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    d.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    d.add_argument("--outlet", help="comma-separated registry keys or domains, e.g. lemonde.fr,dw.com/ru")
    d.add_argument("--status", help="comma-separated registry status values, e.g. candidate")
    d.add_argument("--method", help="only outlets whose planned_method is one of these, e.g. sitemap,rss")
    d.add_argument("--probe", action="store_true",
                   help="find sitemaps/feeds and count candidates only; write data/direct/probe.csv")
    d.add_argument("--max-sitemaps", type=int, default=5000, help="sitemap files to read per outlet")
    d.add_argument("--max-articles", type=int, default=20000, help="articles to fetch per outlet")
    d.add_argument("--workers", type=int, default=6, help="domains crawled in parallel (1 req/s each)")
    d.add_argument("--seed", help="Parquet file or folder with extra article URLs to fetch, e.g. GDELT output")
    d.add_argument("--registry", help="source registry CSV (default config/sources.csv)")
    d.add_argument("--out", default="data")
    d.set_defaults(func=cmd_direct)

    k = sub.add_parser("gdelt-gkg", help="article URLs + titles from GDELT's bulk 15-minute GKG files")
    k.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    k.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    k.add_argument("--out", default="data/gdelt")
    k.set_defaults(func=cmd_gdelt_gkg)

    e = sub.add_parser("exorde", help="convert Veronika's Exorde JSONL exports to Parquet")
    e.add_argument("src", help="folder with *.jsonl.gz and MANIFEST.md, e.g. data/raw/fr")
    e.add_argument("--out", default="data")
    e.add_argument("--keep-pii", action="store_true", help="keep username, profile URL and location")
    e.add_argument("--overwrite", action="store_true")
    e.set_defaults(func=cmd_exorde)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
