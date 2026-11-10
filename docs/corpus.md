# The corpus build and how to use it

```bash
fimi -v corpus --crosslang            # roots default to data, data/gdelt, data/warp, data/warp-ru
python scripts/eda_sources.py data/corpus config/sources.csv data/analysis/sources-YYYY-MM-DD
```

`fimi corpus` merges every collector's files, runs a quality pass
(`src/fimi/quality.py`), finds copies and writes to `data/corpus/`:

| File | One row per | What it holds |
| --- | --- | --- |
| `articles.parquet` | article | The article schema. `published_at` and `text` are the corrected values; `source_type` follows the current registry |
| `doc_meta.parquet` | article | How far each row can be trusted (below) |
| `copies.parquet` | article in a copy group | `group_id` (= the anchor, the earliest member), `group_size`, `group_outlets`, `kind`, `hours_after_first`, `wire_credit` |
| `crosslang_links.parquet` | pair of titles | Same-meaning titles in two languages within 48 h, with similarity. An edge list, never merged into groups |
| `manifest.json` | build | Git commit, a hash of the inputs, hashes of the outputs, all stats |

Snapshot a build before replacing it as `data/corpus-YYYYMMDD` and keep its
`manifest.json`; the git commit in it says which code made it.

## doc_meta.parquet

| Column | Values | Use |
| --- | --- | --- |
| `published_at_source` | `page_meta`, `feed`, `url_date`, `date_only`, `gdelt_seen` | Only `page_meta` and `feed` are the outlet's own clock time. `gdelt_seen` is when GDELT saw the page, often hours late |
| `published_precision` | `datetime`, `date` | |
| `published_at_original` | timestamp | What the collector wrote, for comparison |
| `pub_day_paris` | date | The day to count by (Paris time; summer time ended 25 Oct) |
| `text_status` | `full`, `teaser`, `title_only`, `extraction_failed` | `extraction_failed` means the extractor returned a page template shared with other pages, not the article: treat as title-only |
| `page_kind` | `article`, `live`, `show`, `factcheck` | Leave `show` (Europe 1 radio pages) and `factcheck` out of frequency counts; split or flag `live` blogs |
| `lang_detected`, `lang_confidence` | ISO code, 0 to 1 | `language` comes from the registry; trust detection above 0.9 |
| `keyword_relevant` | bool | Whether the current keyword lists still match. GDELT rows only have a title to check |
| `boilerplate_chars` | int | Characters of repeated outlet boilerplate removed from the text |

## Rules for analysis (from the 10 Nov review)

- Count by day, never by hour. Sub-day lags only on rows whose
  `published_at_source` is `page_meta` or `feed`.
- 6 and 7 Nov are partial: sitemap collection stopped on 5 Nov.
- Treat the outlet as the unit. Report equal-outlet-weighted numbers next to
  pooled ones and use outlet-bootstrap intervals: the effective number of
  outlets is 3.3 in Polish and 4.9 in Italian.
- Count a story once per copy group, and a frame once per `outlet_group`
  when asking whether it crossed languages.
- Report frame rates on `text_status = full`; show the title-only share per
  language beside them.
- Every row matched the keyword lists, so frequencies are shares of
  protest-related coverage, not of an outlet's total output.

## What the 10 Nov quality pass found

On the 9 Nov inputs (14,916 articles): 10,278 rows now carry the outlet's own
page time and 3,997 still carry GDELT's seen time (2,944 GDELT rows plus 1,053
pages fetched from GDELT links with no time in the page). 8,071 times changed,
median by about half an hour. 679 rows are template pages, mostly ANSA,
L'Humanité, Vzglyad and Xinhua; re-extraction recovered only 18. Copy groups
are now at most 9 articles (was one group of 1,220).
