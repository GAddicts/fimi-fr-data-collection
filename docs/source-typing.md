# Source typing: coding rules

`config/sources.csv` describes each outlet on several separate axes, so that "who
controls it", "how it leans" and "what it is for in the study" are not mixed in
one `source_type`. `scripts/recode_registry.py` fills the columns below by these
rules; hand corrections go in the CSV with a reason in `type_evidence`.

Adopted 10 Nov 2026 after the expert review. `source_type` stays for
compatibility, but analysis should group by `control` and `alignment`.

## control: who owns or steers the outlet

| Value | Rule | Examples |
| --- | --- | --- |
| `ru_state` | Owned or controlled by the Russian state or a state company, or under an EU broadcast suspension | RT, Sputnik, RIA, TASS, Vesti, Izvestia, Lenta.ru |
| `ru_state_aligned` | Private Russian owner, consistently pro-government, not state-owned | Vzglyad, Komsomolskaya Pravda, Tsargrad |
| `other_state_foreign` | State media of another non-EU state | TRT, CGTN, Xinhua, Press TV, Al Jazeera, APS, teleSUR |
| `ua_state` | Ukrainian state media, kept apart so both warring states are treated alike | Ukrinform, UNITED24 |
| `western_external` | Publicly funded broadcasters aimed at foreign audiences, and Euronews | France 24, RFI, DW, BBC Russian, RFE/RL, Swissinfo |
| `domestic_public` | Public service media for their own country | franceinfo, RTBF, Suspilne, RaiNews |
| `exile_independent` | Independent outlets of Russia or Belarus working from abroad | Meduza, Novaya Gazeta Europe, The Insider, Zerkalo |
| `fr_state` | The French state itself (only the foreign ministry, as a comparator for official statements) | diplomatie.gouv.fr |
| `private` | Everything else | |

`source_type` values added 21 Nov: `fimi_known` for sites attributed to a foreign
information operation (the Pravda / Portal Kombat network: control
`ru_state_aligned`, alignment `hyperpartisan_fringe`); `amplifier` for foreign
partisan outlets that amplified the protests (Breitbart, Daily Wire, Daily Signal,
GB News, i24NEWS), a separate group and not FIMI; `official` for ministry and
embassy statements, with control set by the state that speaks.

## alignment: how the outlet leans

| Value | Rule |
| --- | --- |
| `state` | `control` is a state value. Alignment is not coded separately |
| `partisan` | Openly declared camp or party line, but a factual record rated mixed or better (MBFC or equivalent) |
| `hyperpartisan_fringe` | Rated questionable or conspiratorial, or named by EUvsDisinfo, the US GEC or a national agency as a relay of pro-Kremlin narratives |
| `reference` | Press of record, wires, regional and mainstream outlets without a declared line |

Two coders should agree on `partisan` and `hyperpartisan_fringe`. A tie goes to
the less extreme code. Cases the review flagged as inconsistent and still to be
double-coded: Il Fatto Quotidiano vs ABC, Mediapart vs Politis, Europe 1 and
CNews vs BFMTV, and the Polish outlets (70% of Polish rows are `partisan`).

## role: what the outlet is for

- `corpus`: counted in frequencies.
- `validation_factcheck`: fact-checkers. Their dated debunks are onset anchors
  and test match precision; they stay out of frequency counts.
- `validation_fimi_research`: attribution bodies (Viginum, EUvsDisinfo, DFRLab,
  CheckFirst, Alliance4Europe). Not fact-checkers, not news.

Fact-check sections of news outlets (Les Décodeurs, CheckNews, Vrai ou Fake and
others) are found by URL in the corpus build (`page_kind = factcheck` in
`doc_meta.parquet`) and belong with the validation set too.

## Other columns

- `sanctioned`: `yes` when the EU suspended the outlet's broadcasting (Reg.
  833/2014) or froze its assets. The measure is cited in `type_evidence`;
  entries marked "verify" were taken from memory or registry notes.
- `audience`: `foreign_facing` for external broadcasters, state media in a
  language other than their country's, and English-language outlets based
  outside the anglophone countries (The Local France, Kyiv Independent).
  Otherwise `domestic`. Russian outlets in Russian speak to a domestic audience;
  do not generalise from them to influence aimed at France.
- `outlet_group`: one name for the language editions of one newsroom
  (Euronews, France 24, DW, RT, Sputnik, TRT, CGTN, Xinhua). Count a frame once
  per group when asking whether it "appeared in another language".
- `coverage_status` (as of the last recode): `collected`, `title_only`,
  `not_run`, `blocked` (robots.txt or bot protection), `probed_no_coverage`
  (checked, nothing in the window: a real zero). Report the last as zeros and
  the others as gaps.
