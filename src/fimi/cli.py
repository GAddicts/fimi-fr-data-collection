"""Command line: ``fimi validate`` and ``fimi gdelt``."""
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
