# Collecting from outlet sites

Notes for A (direct sources) and C (fetch service). The goal is the least
scraping that gets the text: cheaper, less fragile, and less likely to get us
blocked.

## Order of methods per outlet

Try these in order and record the first one that works in `planned_method`
in `config/sources.csv`:

1. **Official API** (Guardian Open Platform, NYT Article Search, tagesschau API).
2. **RSS** for new items, **news sitemaps** (`/sitemap.xml`, `/news-sitemap.xml`,
   often listed in `robots.txt`) for the backfill to 1 Sep.
3. **The site's own JSON API.** Open the section page with devtools → Network →
   Fetch/XHR, scroll or page through, and look for the request that returns the
   article list. Calling it directly is usually faster and more stable than parsing
   HTML. Note the endpoint in the registry's `flags` column.
4. **Playwright** for pages that only render with JavaScript. Extract with
   trafilatura from the rendered HTML.
5. **Anti-bot sites** (`datadome`, `akamai`, `cloudflare`, `anti-bot` in the
   registry): take the URL from GDELT or the sitemap, then try the fetch service.
   If it still fails, keep the title and lead from GDELT or the feed and mark the
   outlet `title_only`. Don't put effort into captcha solving or proxy rotation for
   one outlet; check with the team first.

## Rules

- Read `robots.txt` before writing a collector, and note anything that rules
  out the paths we need in `flags`.
- At most about 1 request per second per domain, a real User-Agent, and a cache
  of every raw response so nothing is fetched twice (`raw_path` in the schema).
- No logins to paywalled sites. Title + lead is enough to detect a frame.

## Playwright tips

- Save browser state (`context.storage_state(path=...)`) after accepting cookie
  banners once, and reuse it so every run doesn't hit the consent wall again.
- Run the browser on the same machine (and IP) for the whole crawl; sessions
  tied to one IP are less likely to be challenged.
- Record a flow once with `playwright codegen <url>` and turn it into the collector.

## The direct collector (`fimi direct`)

```bash
uv pip install -e '.[scrape]'
fimi -v direct --probe                       # all outlets: find sitemaps/feeds, count candidates
fimi -v direct --outlet lemonde.fr,dw.com/ru # collect two outlets, 1 Sep to today
fimi -v direct --method sitemap,rss --status candidate
fimi validate data/articles
```

What it does per outlet (`src/fimi/collectors/direct/`):

1. Reads `robots.txt` and obeys it for our name (`iasa-bd-france-fimi`) and for `*`,
   including `Crawl-delay`. If `robots.txt` is unreachable or refused, it does not crawl
   the outlet at all (RFC 9309).
2. Takes the sitemaps `robots.txt` lists (news sitemaps first), or tries the usual paths,
   and the RSS/Atom feeds the homepage or section page advertises.
3. Walks sitemap indexes, opening only children whose `lastmod` or dated URL can fall in
   the window, newest first, up to `--max-sitemaps` files.
4. Keeps entries in the window whose title or URL slug matches `config/keywords.toml`.
   French outlets need a topic term (they mention France all the time); foreign outlets
   need a place or topic term.
5. Fetches each candidate at 1 request/s per domain, extracts text with trafilatura and
   keeps it only if the title + text has a place term AND a topic term, and the topic is
   more than a passing mention (a topic term in the title, or at least two in the text).
   Pages under 300 characters of text (video pages, stubs) are treated as title-only.
   Undated sitemap entries take the page's own date; rows still outside the window are dropped.
   Outlet suffixes like " - EFE" or " | Niezalezna.pl" are cut from titles.
   Dates: a date in the URL (`/2026/10/18/`, `/20261018/`) wins, then the page's own date,
   then the sitemap's (whose `lastmod` often means "last updated").
   Tag, author, video and podcast pages (`/tag/`, `video.` hosts, BFMTV `_VN…` URLs) are skipped.
   HTTP 401, 402, 403, 406 and 429 count as refusals; near-empty 200 bodies count as failures
   and are not cached.
6. A refused page (401/403/429) with a matching title from the sitemap or feed is kept as
   a title-only row (`text` empty). After 3 refusals in a row it stops asking that outlet.

Raw responses are cached gzipped under `data/raw/direct/<domain>/`, so reruns resume.
Each run writes `data/direct/report.csv` (or `probe.csv`) with one row per outlet:
what robots.txt said, sitemaps and feeds found, entries in the window, candidates,
kept, title-only, refused, and a `suggested_method` for the registry.

It identifies itself with an honest User-Agent and does not impersonate a browser.

### Scrapling

We looked at [Scrapling](https://github.com/D4Vinci/Scrapling) (v0.5.1). Its main
strengths are the stealth fetchers: curl_cffi with a browser TLS fingerprint, and a
patched browser that can solve Cloudflare Turnstile. Those are exactly the bot-protection
workarounds the team has not agreed to, so the collector does not use them. The rest of
what we need from it (robots.txt via protego, a sitemap spider) is thin, and its sitemap
spider drops `lastmod` and `news:title`, which we need to filter by date and keyword
before fetching. If the team decides to allow browser-like fetching for the anti-bot
outlets, Scrapling is a reasonable backend to plug into `http.RawGet`.

### Maximum recall (8 Nov)

Recall comes first, within the same rules: outlets that refuse us are not worked around.
Article URLs found by other collectors, e.g. GDELT, are added with `--seed`, so outlets
whose sitemaps only reach back a few days still get their September articles, and
outlets that refuse us still appear as GDELT title rows.

```bash
fimi -v gdelt --start 2026-09-01 --out data/gdelt            # URLs for the seed
fimi -v direct --seed data/gdelt/articles --workers 6
```

robots.txt: 404 and other "missing" answers mean no rules; 5xx, no answer, or a refusal
(401/403/429) means do not crawl. No logins: paywalled articles stay title + lead.

### Blocked networks

On some networks a "robots.txt unreachable" row is a local DNS block, not the outlet. Check
with `dig +short <domain>` against `dig +short @1.1.1.1 <domain>`: if they differ and the
certificate issuer is a sinkhole, the outlet was never asked. Those outlets stay GDELT
title rows. Don't bypass the block from the collector; running from another network is a
team decision, and EU-sanctioned hosts need checking first.

### Common Crawl archive (`fimi ccindex`)

For outlets that refuse our crawler (402/403/429) or that a local network blocks,
`fimi ccindex` reads the pages from Common Crawl's monthly crawls: it lists the
outlet's URLs in the CDX index of each crawl that overlaps the window, keeps
article URLs whose slug matches the keywords plus every URL another collector found
(`--seed data/gdelt/articles`), reads them from the WARC files by byte range and
runs the same extraction and relevance checks as `fimi direct`. Rows have
`collection_method = "ccnews"`. A URL that the outlet's live robots.txt disallows
for us is skipped; an outlet whose robots.txt is behind bot protection is read
from the archive (Common Crawl's own crawler obeys robots.txt).

CC-NEWS is not used: it has no index, so one outlet means downloading every WARC of
the period, terabytes for our window. Coverage of the monthly crawls is partial: a
big outlet typically has a few thousand pages per crawl, not every article.

Fringe sites: `fimi ccindex --type fringe` plus GDELT titles. Sites that disallow
crawlers in robots.txt are not in Common Crawl and stay out.

### Corpus and wire copies (`fimi corpus`)

`fimi corpus` merges `data/articles` and `data/gdelt/articles` into
`data/corpus/articles.parquet` (one row per article; a row with text wins) and
drops GDELT rows the direct collector fetched and found off-topic
(`data/direct/rejected.txt`). It also writes `data/corpus/copies.parquet`: groups
of articles carrying the same story (same-language near-identical text, same
title within 3 days, and with `--crosslang` titles with the same meaning across
languages from a multilingual embedding model), with the earliest member and the
agencies each text credits (AFP, Reuters, TASS, ...).

Relevance rules (8 Nov): French outlets need only a topic term (they rarely name
France); English "strike" counts only in labour phrases ("general strike",
"on strike", ...), since alone it mostly matched military strikes.

### Sources added 21 Nov (research review)

- Pravda network (`fimi_known`), Iranian, Algerian and Chinese state media, RT in
  French and Sputnik Afrique, fact-check desks, foreign amplifiers (`amplifier`)
  and ministries (`official`) are registry rows like any other outlet; `fimi direct`
  probes and collects them. Domains came from published reports and are verified
  by the probe.
- `fimi telegram` reads public channels from the `t.me/s/<channel>` web preview
  (no account, robots.txt obeyed). Channels are registry rows with `domain = t.me`
  and `path_prefix = /<channel>`.
- `fimi factcheck-api` pulls ClaimReview fact-checks about the protests from the
  Google Fact Check Tools API (needs `FACTCHECK_API_KEY`); rows are the
  validation set, not news coverage.
