"""Command line: ``fimi validate``, ``gdelt``, ``gdelt-gkg``, ``direct``, ``ccindex``, ``corpus`` and ``exorde``."""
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
    if args.domain:
        from .collectors.gdelt_doc import HttpFetcher
        files = Collector(args.out, fetch=HttpFetcher(min_interval=args.interval, retries=6)).collect_domains(args.domain.split(","), args.start, end)
        print(f"wrote {len(files)} files under {args.out}/articles")
        return 0
    files = Collector(args.out).collect(langs, args.start, end)
    print(f"wrote {len(files)} files under {args.out}/articles")
    return 0


def cmd_direct(args) -> int:
    from .collectors.direct import DirectCollector, select_outlets
    registry = load_registry(args.registry)
    outlets = select_outlets(registry, keys=args.outlet.split(",") if args.outlet else None,
                             statuses=args.status.split(",") if args.status else None,
                             methods=args.method.split(",") if args.method else None)
    outlets = [o for o in outlets if o.row.get("planned_method") != "telegram"]  # fimi telegram
    if not outlets:
        sys.exit("no outlets match; check --outlet/--status/--method against config/sources.csv")
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    from .collectors.direct.collector import load_seeds
    seeds = load_seeds(args.seed, registry) if args.seed else None
    col = DirectCollector(args.out, registry=registry, max_sitemaps=args.max_sitemaps,
                          max_articles=args.max_articles, seeds=seeds, interval=args.interval)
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


def cmd_ccindex(args) -> int:
    from .collectors.ccindex import ArchiveRun
    from .collectors.direct import select_outlets
    from .collectors.direct.collector import load_seeds
    registry = load_registry(args.registry)
    outlets = select_outlets(registry, keys=args.outlet.split(",") if args.outlet else None,
                             statuses=args.status.split(",") if args.status else None)
    if args.type:
        outlets = [o for o in outlets if o.row.get("source_type") in args.type.split(",")]
    if not outlets:
        sys.exit("no outlets match")
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    seeds = load_seeds(args.seed, registry) if args.seed else None
    run = ArchiveRun(args.out, args.start, end, seeds=seeds, max_articles=args.max_articles,
                     slug_filter=not args.no_slug_filter, exact=args.exact)
    for r in run.run(outlets):
        print(f"{r.key[:28]:28} captures {r.entries_in_window:7} cands {r.candidates:6} seed {r.seeded:5} "
              f"text {r.relevant:5} title {r.title_only:5} off-topic {r.not_relevant:5}  {r.note[:60]}")
    print(f"\nreport: {args.out}/ccindex/report.csv")
    return 0


def cmd_telegram(args) -> int:
    from .collectors.direct import select_outlets
    from .collectors.telegram import TelegramCollector
    registry = load_registry(args.registry)
    outlets = [o for o in select_outlets(registry, keys=args.channel.split(",") if args.channel else None)
               if o.row["domain"] == "t.me" and o.prefix]
    if not outlets:
        sys.exit("no Telegram channels match; registry rows need domain t.me and path_prefix /<channel>")
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    for r in TelegramCollector(args.out, registry=registry, interval=args.interval, max_pages=args.max_pages).collect(outlets, args.start, end):
        print(f"t.me/{r['channel'][:30]:30} pages {r['pages']:4} in window {r['posts_in_window']:6} "
              f"kept {r['kept']:5}  {r['note'][:60]}")
    return 0


def cmd_factcheck_api(args) -> int:
    import os
    from .collectors.factcheck_api import collect
    key = os.environ.get("FACTCHECK_API_KEY")
    if not key:
        sys.exit("set FACTCHECK_API_KEY (a Google Cloud API key with the Fact Check Tools API enabled)")
    end = args.end or dt.datetime.now(dt.timezone.utc).date()
    files, stats = collect(key, args.out, args.start, end)
    print(stats)
    print(f"wrote {len(files)} files under {args.out}/articles")
    return 0


def cmd_corpus(args) -> int:
    from .corpus import build
    stats = build(args.roots, args.out, crosslang=args.crosslang, quality_pass=not args.no_quality)
    for k, v in stats.items():
        print(f"{k:32} {v}")
    print(f"wrote {args.out}: articles, doc_meta, copies, manifest.json")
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
    g.add_argument("--domain", help="comma-separated registry keys or domains: one keyword query per outlet "
                                    "over the whole window instead of per-language queries")
    g.add_argument("--interval", type=float, default=5.5, help="seconds between API requests")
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
    d.add_argument("--interval", type=float, default=1.0,
                   help="seconds between requests to one outlet (raise it for outlets that throttle us)")
    d.add_argument("--seed", help="Parquet file or folder with extra article URLs to fetch, e.g. GDELT output")
    d.add_argument("--registry", help="source registry CSV (default config/sources.csv)")
    d.add_argument("--out", default="data")
    d.set_defaults(func=cmd_direct)

    k = sub.add_parser("gdelt-gkg", help="article URLs + titles from GDELT's bulk 15-minute GKG files")
    k.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    k.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    k.add_argument("--out", default="data/gdelt")
    k.set_defaults(func=cmd_gdelt_gkg)

    c = sub.add_parser("ccindex", help="article text from Common Crawl's archive (outlets that refuse us)")
    c.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    c.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    c.add_argument("--outlet", help="comma-separated registry keys or domains")
    c.add_argument("--status", help="comma-separated registry status values")
    c.add_argument("--type", help="comma-separated source types, e.g. fringe,state_foreign")
    c.add_argument("--seed", help="Parquet file or folder with known article URLs, e.g. data/gdelt/articles")
    c.add_argument("--no-slug-filter", action="store_true",
                   help="read every archived article URL in the window, not only those whose slug matches")
    c.add_argument("--max-articles", type=int, default=5000, help="archived pages to read per outlet")
    c.add_argument("--exact", action="store_true",
                   help="look up only the --seed URLs, one small index query each (when outlet-wide queries time out)")
    c.add_argument("--registry", help="source registry CSV (default config/sources.csv)")
    c.add_argument("--out", default="data")
    c.set_defaults(func=cmd_ccindex)

    t = sub.add_parser("telegram", help="public Telegram channels from the t.me/s web preview")
    t.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    t.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    t.add_argument("--channel", help="comma-separated registry keys, e.g. t.me/rybar (default: all t.me rows)")
    t.add_argument("--interval", type=float, default=2.0, help="seconds between requests to t.me")
    t.add_argument("--max-pages", type=int, default=400, help="preview pages (about 20 posts each) per channel")
    t.add_argument("--registry", help="source registry CSV (default config/sources.csv)")
    t.add_argument("--out", default="data")
    t.set_defaults(func=cmd_telegram)

    f = sub.add_parser("factcheck-api", help="ClaimReview fact-checks from the Google Fact Check Tools API")
    f.add_argument("--start", type=_date, default=dt.date(2026, 9, 1))
    f.add_argument("--end", type=_date, help="inclusive, default today (UTC)")
    f.add_argument("--out", default="data/factcheck")
    f.set_defaults(func=cmd_factcheck_api)

    m = sub.add_parser("corpus", help="merge all collectors into one table and find wire copies")
    m.add_argument("roots", nargs="*", default=["data", "data/gdelt", "data/warp", "data/warp-ru"],
                   help="folders with articles/ (and direct/); missing ones are skipped")
    m.add_argument("--out", default="data/corpus")
    m.add_argument("--crosslang", action="store_true",
                   help="also write cross-language title links (needs the crosslang extra)")
    m.add_argument("--no-quality", action="store_true",
                   help="skip the quality pass (re-dating, boilerplate, flags, language detection)")
    m.set_defaults(func=cmd_corpus)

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
