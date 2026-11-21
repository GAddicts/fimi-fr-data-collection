"""Add the analytic typing columns to config/sources.csv (10 Nov 2026 review).

    python scripts/recode_registry.py config/sources.csv [data/corpus/articles.parquet]

Adds or refreshes these columns, by the rules in docs/source-typing.md:

- control: who owns or steers the outlet (ru_state, ru_state_aligned,
  other_state_foreign, ua_state, western_external, domestic_public,
  exile_independent, private)
- alignment: reference, partisan, hyperpartisan_fringe or state
- role: corpus, validation_factcheck or validation_fimi_research
- sanctioned: yes if the EU suspended its broadcasting or froze its assets
- audience: domestic or foreign_facing
- outlet_group: one name for the language editions of one newsroom
- coverage_status (only with the corpus): collected, title_only, not_run,
  blocked or probed_no_coverage
- type_evidence: why a row got a non-obvious code

It also moves Izvestia, Lenta.ru and Vzglyad out of ``source_type=partisan``
into ``state_foreign`` so the partisan category holds no Russian pro-government press.
Re-running it is safe: hand edits to type_evidence survive.
"""
from __future__ import annotations

import csv
import sys
from collections import Counter

# EU measures: Reg. 833/2014 broadcast suspensions (packages 6, 9, 10, 14, 16) and asset freezes.
SANCTIONED = {
    "rt.com": "RT, suspended Mar 2022", "francais.rt.com": "RT, suspended Mar 2022",
    "de.rt.com": "RT, suspended Mar 2022", "actualidad-rt.com": "RT, suspended Mar 2022",
    "russiatoday.ru": "RT, suspended Mar 2022", "sputnikglobe.com": "Sputnik, suspended Mar 2022",
    "fr.sputniknews.africa": "Sputnik, suspended Mar 2022", "sputniknews.lat": "Sputnik, suspended Mar 2022",
    "ria.ru": "14th package, May 2024", "inosmi.ru": "RIA Novosti group, 14th package, May 2024",
    "rg.ru": "14th package, May 2024", "iz.ru": "14th package, May 2024",
    "vesti.ru": "VGTRK / Rossiya 24, 6th package, Jun 2022",
    "1tv.ru": "Pervyi Kanal, 9th package, Dec 2022 (verify)",
    "lenta.ru": "16th package, Feb 2025", "tvzvezda.ru": "16th package, Feb 2025",
    "tsargrad.tv": "registry note: sanctioned (verify the measure)",
    "presstv.ir": "registry note: EU-sanctioned host", "french.presstv.ir": "registry note: EU-sanctioned host",
    "presstv.co.uk": "registry note: EU-sanctioned host", "parstoday.ir": "registry note: EU-sanctioned host",
}
RU_STATE = {"rt.com", "francais.rt.com", "de.rt.com", "actualidad-rt.com", "russiatoday.ru", "sputnikglobe.com",
            "fr.sputniknews.africa", "sputniknews.lat", "ria.ru", "inosmi.ru", "tass.com", "tass.ru", "rg.ru",
            "vesti.ru", "1tv.ru", "tvzvezda.ru", "iz.ru", "lenta.ru"}
RU_STATE_ALIGNED = {"vz.ru", "kp.ru", "tsargrad.tv"}
FR_STATE = {"diplomatie.gouv.fr"}
UA_STATE = {"ukrinform.ua", "united24media.com"}
DOMESTIC_PUBLIC = {"suspilne.media", "francetvinfo.fr", "rtbf.be", "rtve.es", "tagesschau.de", "zdf.de",
                   "zdfheute.de", "rainews.it", "polskieradio.pl", "tvp.info", "bbc.co.uk", "orf.at", "srf.ch",
                   "radiofrance.fr", "franceculture.fr", "francebleu.fr", "lalibre.be"}
DOMESTIC_PUBLIC.discard("lalibre.be")  # private; listed by mistake in an earlier draft
EURONEWS = {"euronews.com", "de.euronews.com", "es.euronews.com", "it.euronews.com", "fr.euronews.com"}
FIMI_RESEARCH = {"sgdsn.gouv.fr", "euvsdisinfo.eu", "dfrlab.org", "alliance4europe.eu", "checkfirst.network"}
HOME_LANG = {"RU": {"ru"}, "UA": {"uk"}, "CN": {"zh"}, "IR": {"fa"}, "TR": {"tr"}, "QA": {"ar"},
             "CU": {"es"}, "VE": {"es"}, "DZ": {"ar", "fr"}, "NE": {"fr"}, "AL": {"sq"}}
GROUPS = [("euronews.", "Euronews"), ("france24.com", "France 24"), ("dw.com", "DW"), ("rt.com", "RT"),
          ("russiatoday", "RT"), ("sputnik", "Sputnik"), ("cgtn.com", "CGTN"), ("trt", "TRT"),
          ("presstv", "Press TV"), ("news.cn", "Xinhua"), ("tass.", "TASS"), ("svoboda.org", "RFE/RL"),
          ("rfi.fr", "RFI"), ("aljazeera", "Al Jazeera")]
TITLE_ONLY_NOTES = ("robots.txt disallows", "refused", "anti-bot", "datadome", "cloudflare", "blocked")
NO_COVERAGE_NOTES = ("no in-window", "no entries in the window", "no item", "nothing in the window",
                     "no news sitemap or feed with entries")
NEW_COLS = ["control", "alignment", "role", "sanctioned", "audience", "outlet_group", "coverage_status",
            "type_evidence"]


def code(row: dict, counts: Counter | None, text_counts: Counter | None) -> dict:
    dom, ctry, lang, st = row["domain"].strip().lower(), row["country"], row["language"], row["source_type"]
    ev = []
    if dom in ("iz.ru", "lenta.ru", "vz.ru") and st == "partisan":
        row["source_type"] = st = "state_foreign"
        ev.append("moved from partisan: Russian pro-government press (review 10 Nov)")
    if dom in RU_STATE:
        control = "ru_state"
    elif dom in RU_STATE_ALIGNED:
        control = "ru_state_aligned"
        ev.append("state-aligned private owner, not state-owned")
    elif dom in UA_STATE:
        control = "ua_state"
    elif st == "fimi_known":
        control = "ru_state_aligned"
        ev.append("attributed to a Russian information operation (Viginum: Portal Kombat)")
    elif st == "official":
        control = ("ru_state" if ctry == "RU" else "fr_state" if dom in FR_STATE
                   else "ua_state" if ctry == "UA" else "other_state_foreign")
    elif st == "state_foreign":
        control = "other_state_foreign"
    elif st == "intl_broadcaster" or dom in EURONEWS:
        control = "western_external"
        if dom in EURONEWS:
            ev.append("Euronews: one multilingual newsroom, typed with external broadcasters")
    elif dom in DOMESTIC_PUBLIC:
        control = "domestic_public"
    elif st == "exile":
        control = "exile_independent"
    else:
        control = "private"
    if control in ("ru_state", "other_state_foreign", "ua_state", "fr_state"):
        alignment = "state"
    elif st in ("fringe", "fimi_known"):
        alignment = "hyperpartisan_fringe"
    elif st in ("partisan", "amplifier") or control == "ru_state_aligned":
        alignment = "partisan"
    else:
        alignment = "reference"
    role = "corpus"
    if row.get("is_validation_set") == "yes":
        role = "validation_fimi_research" if dom in FIMI_RESEARCH else "validation_factcheck"
    sanctioned = "yes" if dom in SANCTIONED else "no"
    if dom in SANCTIONED:
        ev.append("EU: " + SANCTIONED[dom])
    foreign = control == "western_external" or dom == "anti-spiegel.ru" or (
        control in ("ru_state", "ru_state_aligned", "other_state_foreign", "ua_state")
        and lang not in HOME_LANG.get(ctry, {lang}))
    if lang == "en" and ctry not in ("GB", "US", "IE", "CA") and control == "private":
        foreign = True  # English-language outlets based elsewhere (The Local France, Kyiv Independent)
    audience = "foreign_facing" if foreign else "domestic"
    group = next((g for k, g in GROUPS if k in dom), row["name"])
    cov = row.get("coverage_status", "")
    if counts is not None:
        n, nt = counts.get(row["name"], 0), text_counts.get(row["name"], 0)
        flags = row.get("flags", "").lower()
        if nt:
            cov = "collected"
        elif n:
            cov = "title_only"
        elif any(k in flags for k in NO_COVERAGE_NOTES):
            cov = "probed_no_coverage"
        elif any(k in flags for k in TITLE_ONLY_NOTES):
            cov = "blocked"
        else:
            cov = "not_run"
    old = row.get("type_evidence", "")
    auto = "; ".join(ev)
    keep = old if old and not old.startswith(("moved from", "state-aligned", "Euronews:", "EU:")) else ""
    return {"control": control, "alignment": alignment, "role": role, "sanctioned": sanctioned,
            "audience": audience, "outlet_group": group, "coverage_status": cov,
            "type_evidence": "; ".join(x for x in (keep, auto) if x)}


def main(path: str, corpus: str | None = None) -> None:
    counts = text_counts = None
    if corpus:
        import pyarrow.parquet as pq
        t = pq.read_table(corpus, columns=["source_name", "text"]).to_pylist()
        counts = Counter(r["source_name"] for r in t)
        text_counts = Counter(r["source_name"] for r in t if r["text"])
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames)
        rows = list(reader)
    for c in NEW_COLS:
        if c not in fields:
            fields.append(c)
    for r in rows:
        r.update(code(r, counts, text_counts))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    for c in ("control", "alignment", "role", "sanctioned", "audience", "coverage_status"):
        print(c, dict(Counter(r[c] for r in rows)))


if __name__ == "__main__":
    main(*sys.argv[1:])
