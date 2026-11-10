# iasa-bd-france-fimi

International news corpus on the autumn 2026 French protests, for the FIMI France
study. Our question: do frames that Veronika's team finds in Russian-linked and
French social media also appear in international news in other languages, and when?

Work is split by how news is collected (see the work-split doc):

- **A. Direct sources:** outlet APIs, RSS and news sitemaps for 40 to 60 chosen outlets.
- **B. Aggregators:** GDELT, Media Cloud, Common Crawl CC-NEWS.
- **C. Pipeline:** schema, validator, fetch service, dedup, relevance filter, translation.

## Setup

```bash
uv venv && uv pip install -e '.[dev]'   # or: python -m venv .venv && pip install -e '.[dev]'
pytest -q
```

## The three day-1 contracts

| Contract | Where | Owner |
|---|---|---|
| Article record | `src/fimi/schema.py` (`ARTICLE_SCHEMA`) | C |
| Source registry | `config/sources.csv` | A (B adds domains it finds) |
| Keyword lists | `config/keywords.toml` (draft, sign off on the kickoff call) | all |

Rules every collector follows:

- Build rows with `fimi.schema.make_record(url, collection_method=..., ...)`. It fills
  `doc_id = sha1(canonical_url)`, so the same article found by A and B merges.
- Timestamps are UTC. Keep the original language text; translations go in a separate table.
- Write with `fimi.storage.write_articles`, which lays files out as
  `data/articles/source_type=<type>/date=<YYYY-MM-DD>/<name>.parquet`.
- Run `fimi validate data/articles` before sharing anything. Errors fail; unregistered
  domains only warn unless you pass `--strict`.
- Polite fetching: about 1 request per second per domain, a real User-Agent, cache raw responses.

`data/` is git-ignored until we agree on the shared bucket.

## GDELT DOC pull (B, time-sensitive)

The DOC API only searches the last ~3 months, so 1 September drops out of range in
early December. Start it now:

```bash
fimi -v gdelt --start 2026-09-01            # all 8 languages up to today
fimi -v gdelt --start 2026-09-01 --lang fr,en
fimi validate data/articles
```

It runs one query per language per day (any place term AND any topic term from
`keywords.toml`), splits windows that hit the 250-article cap, waits 5 s between
requests as GDELT asks, and caches raw JSON under `data/raw/gdelt_doc/`, so a rerun
resumes where it stopped. A full run is roughly 8 languages × 66 days ≈ 530+ requests,
about an hour. Rows are URL-only (`text` empty) for C's fetch service to fill.

## Veronika's social media data (Exorde)

Her export goes in `data/raw/<lang>/` as the provider's `*.jsonl.gz` files plus
`MANIFEST.md`. Never commit it: it has usernames. Convert it once:

```bash
fimi exorde data/raw/fr          # -> data/social/exorde/lang=<fr|en>/date=<day>/*.parquet
```

```python
from fimi.social.exorde import load_posts
posts = load_posts("data")       # one pyarrow table, duplicate URLs dropped
```

What the October 2026 cut holds (`data/raw/fr`, profiled 5 Nov):

- 1,486,549 posts in 62 daily files, 1 to 31 Oct, in two halves: French (`local`, 750k)
  and English (`en`, 737k). No other languages yet.
- Social platforms only: X 50%, YouTube 14%, TikTok 13%, Threads 7%, Reddit 6%,
  Instagram 5%, Bluesky 5%, plus 4chan and Mastodon. No news sites, so it does not
  feed the article corpus; it is the side we match news against.
- Volume peaks 17 to 20 Oct (232k posts on the 18th), in line with the protest timeline.
- 22,589 rows (1.5%) repeat a URL; `load_posts` keeps the latest copy.
- Topic labels mix cases (`Politics`/`politics`); the converter lowercases them.
- Usernames are dropped by default (`--keep-pii` keeps them); `author` is already a hash.
- Likes, followers and post type are missing for most rows, so don't build on engagement.

## Corpus build and analysis rules

`fimi corpus` merges all collectors, fixes publication times from the cached
pages, strips outlet boilerplate, flags template pages, live blogs, show pages
and fact-check sections, detects language, and groups copies around an anchor.
See [docs/corpus.md](docs/corpus.md) for the output files and the rules for
analysis, and [docs/source-typing.md](docs/source-typing.md) for how outlets
are typed (`control`, `alignment`, `role`, `sanctioned`, `audience`).

To backfill named outlets through GDELT (one query per outlet over the whole
window): `fimi -v gdelt --domain lesoir.be,pap.pl --interval 15 --out data/gdelt`.
Caveat found on 10 Nov: `domainis:` queries came back empty even for Le Monde and
franceinfo, and a sample of GKG files had no rows from Le Monde, Le Figaro,
franceinfo, Reuters, AP, the Telegraph or the Daily Mail. GDELT no longer sees
these outlets, so it cannot fill their gaps; RT and TASS are absent too.

## Layout

```
config/            source registry and keyword lists
src/fimi/          schema, URL canonicalisation, validator, storage, CLI
src/fimi/collectors/  one module per collector (gdelt_doc so far)
src/fimi/social/      Veronika's social media data (exorde)
tests/
```
