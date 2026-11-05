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
