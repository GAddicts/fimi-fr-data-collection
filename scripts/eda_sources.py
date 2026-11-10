"""Source profile of the merged corpus (EDA, 9 Nov 2026; revised 10 Nov after the expert review).

    python scripts/eda_sources.py data/corpus config/sources.csv data/analysis/sources

Reads ``articles.parquet`` and ``copies.parquet`` from the corpus folder and the
source registry, and writes aggregate tables only (counts, shares, lengths,
dates). No article text or titles are written, so the output is safe to share
even though the corpus holds text from EU-sanctioned outlets. Text is read only
to measure its length, find wire credits and check the script.

10 Nov revision: times come from ``doc_meta.parquet`` when the corpus has it
(``published_at_source``; GDELT seen times and date-only rows are not clock
times), days are Paris days, 6 and 7 Nov are marked partial, peaks count
active outlets rather than rows, and group shares get outlet-bootstrap
intervals because a few outlets dominate each group.
"""
from __future__ import annotations

import collections as C
import csv
import datetime as dt
import json
import re
import statistics as S
import sys
from pathlib import Path

import pyarrow.parquet as pq

TYPES = ["mainstream", "partisan", "state_foreign", "regional", "intl_broadcaster",
         "wire", "fringe", "tabloid", "factcheck", "exile"]
LANGS = ["fr", "en", "ru", "es", "de", "it", "uk", "pl"]
PHASES = [  # anchors from the work-split doc
    ("1 Sep to 16 Oct (build-up)", dt.date(2026, 9, 1), dt.date(2026, 10, 16)),
    ("17 to 23 Oct (first weekend)", dt.date(2026, 10, 17), dt.date(2026, 10, 23)),
    ("24 to 31 Oct (second weekend)", dt.date(2026, 10, 24), dt.date(2026, 10, 31)),
    ("1 to 5 Nov", dt.date(2026, 11, 1), dt.date(2026, 11, 5)),
    ("6 to 7 Nov (partial: sitemap collection stopped 5 Nov)", dt.date(2026, 11, 6), dt.date(2026, 11, 7)),
]
LAST_COMPLETE_DAY = dt.date(2026, 11, 5)
RELIABLE_TIME = {"page_meta", "feed"}


WIRES = {  # same patterns as fimi.corpus.WIRES
    "AFP": r"\bAFP\b|Agence France[- ]Presse", "Reuters": r"\bReuters\b|Рейтер",
    "AP": r"\bAssociated Press\b|\(AP\)", "dpa": r"\bdpa\b", "EFE": r"\bEFE\b", "ANSA": r"\bANSA\b",
    "Europa Press": r"Europa Press", "PAP": r"\bPAP\b", "TASS": r"\bTASS\b|ТАСС",
    "RIA Novosti": r"РИА Новости|RIA Novosti", "Interfax": r"Interfax|Интерфакс|Інтерфакс",
    "Ukrinform": r"Ukrinform|Укрінформ", "UNIAN": r"\bUNIAN\b|УНІАН", "Xinhua": r"Xinhua|Синьхуа",
    "Anadolu": r"Anadolu",
}
_WIRE_RX = {k: re.compile(v) for k, v in WIRES.items()}
OWN = {"ANSA": "ANSA", "EFE": "EFE", "Europa Press": "Europa Press", "RIA Novosti": "RIA Novosti",
       "Ukrinform": "Укрінформ", "UNIAN": "UNIAN", "Xinhua": "Xinhua (English)", "Anadolu": "Anadolu Agency"}
GROUPS = ["Russian outlets", "Other foreign state media", "International press", "French domestic press",
          "French outlets in other languages"]
_CYR = re.compile("[а-яА-ЯёЁіїєґІЇЄҐ]")
_UK = re.compile("[іїєґІЇЄҐ]")


def wire_credit(text: str | None, outlet: str) -> list[str]:
    """Agencies credited in the first and last 600 characters, not counting an agency's own copy."""
    if not text:
        return []
    probe = text[:600] + " " + text[-600:]
    return [k for k, rx in _WIRE_RX.items() if rx.search(probe) and OWN.get(k) != outlet]


def looks_russian(text: str) -> bool:
    """Cyrillic text with almost none of the letters only Ukrainian uses."""
    s = text[:3000]
    return len(_UK.findall(s)) / max(1, len(_CYR.findall(s))) < 0.02


def source_group(r: dict) -> str:
    """The four groups of the timeline: outlet country first, then type."""
    if r["country"] == "RU":
        return GROUPS[0]
    if r["source_type"] == "state_foreign":
        return GROUPS[1]
    if r["country"] == "FR":
        return GROUPS[3] if r["language"] == "fr" else GROUPS[4]
    return GROUPS[2]


def boot_share(rs: list[dict], pred, reps: int = 2000, seed: int = 7) -> tuple[float, float, float]:
    """Pooled share of rows with pred(row), and a 95% interval from resampling outlets."""
    import random
    by = C.defaultdict(list)
    for r in rs:
        by[r["source_name"]].append(pred(r))
    outlets = list(by.values())
    if not outlets:
        return 0.0, 0.0, 0.0
    rnd = random.Random(seed)
    sims = []
    for _ in range(reps):
        pick = [outlets[rnd.randrange(len(outlets))] for _ in outlets]
        n = sum(len(o) for o in pick)
        sims.append(sum(sum(o) for o in pick) / n if n else 0)
    sims.sort()
    pooled = sum(sum(o) for o in outlets) / sum(len(o) for o in outlets)
    return round(pooled, 3), round(sims[int(0.025 * reps)], 3), round(sims[int(0.975 * reps)], 3)


def write(path: Path, header: list[str], rows: list[list]) -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def pct(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


def main(corpus: str, registry: str, out: str) -> None:
    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    reg = list(csv.DictReader(open(registry)))
    by_name = {r["name"]: r for r in reg}
    rows = pq.read_table(Path(corpus) / "articles.parquet").to_pylist()
    copies = pq.read_table(Path(corpus) / "copies.parquet").to_pylist()
    meta_path = Path(corpus) / "doc_meta.parquet"
    meta = {m["doc_id"]: m for m in pq.read_table(meta_path).to_pylist()} if meta_path.exists() else {}
    for r in rows:
        g = by_name.get(r["source_name"], {})
        m = meta.get(r["doc_id"], {})
        r["country"] = g.get("country") or "??"
        r["source_type"] = g.get("source_type") or r["source_type"]
        r["control"] = g.get("control") or "?"
        r["paywall"] = g.get("paywall") or "?"
        r["sanctioned"] = (g.get("sanctioned") == "yes") if "sanctioned" in g else "sanction" in (g.get("flags") or "").lower()
        r["validation"] = g.get("is_validation_set") == "yes"
        r["has_text"] = bool(r["text"])
        r["n_chars"] = len(r["text"] or "")
        r["time_source"] = m.get("published_at_source") or ("gdelt_seen" if r["collection_method"] == "gdelt" else "unknown")
        r["day"] = m.get("pub_day_paris") or r["published_at"].date()
        r["midnight"] = (r["published_at"].hour, r["published_at"].minute, r["published_at"].second) == (0, 0, 0)
        # a clock time we can use for lags: the outlet's own (page or feed), not GDELT's or a bare date
        r["reliable_time"] = (r["time_source"] in RELIABLE_TIME and not r["midnight"]) if meta else (
            not r["midnight"] and r["collection_method"] != "gdelt")
        r["text_status"] = m.get("text_status") or ("full" if r["text"] else "title_only")
        r["page_kind"] = m.get("page_kind") or "article"
        r["lang_detected"] = m.get("lang_detected")
        r["lang_conf"] = m.get("lang_confidence") or 0
        r["group"] = source_group(r)
        r["credits"] = wire_credit(r["text"], r["source_name"])
        r["reads_as_russian"] = r["language"] == "uk" and r["has_text"] and looks_russian(r["text"])
        r["text"] = None  # lengths only from here on
    n = len(rows)
    days = sorted({r["day"] for r in rows})
    all_days = [days[0] + dt.timedelta(d) for d in range((days[-1] - days[0]).days + 1)]
    summary: dict = {
        "rows": n, "with_text": sum(r["has_text"] for r in rows),
        "outlets": len({r["source_name"] for r in rows}),
        "registry_outlets": len(reg),
        "first_day": str(days[0]), "last_day": str(days[-1]), "days_in_window": len(all_days),
        "text_chars_total_millions": round(sum(r["n_chars"] for r in rows) / 1e6, 1),
    }

    def group(key):
        g = C.defaultdict(list)
        for r in rows:
            g[key(r)].append(r)
        return g

    def stats(rs: list[dict]) -> list:
        t = [r for r in rs if r["has_text"]]
        chars = [r["n_chars"] for r in t]
        return [len(rs), len(t), len(rs) - len(t), pct(len(t), len(rs)),
                int(S.median(chars)) if chars else 0,
                len({r["source_name"] for r in rs}),
                len({r["day"] for r in rs}), len({r["day"] for r in t}),
                str(min(r["day"] for r in rs)), str(max(r["day"] for r in rs)),
                pct(sum(not r["reliable_time"] for r in rs), len(rs))]
    SH = ["rows", "with_text", "title_only", "share_text", "median_text_chars", "outlets",
          "days_with_rows", "days_with_text", "first_day", "last_day", "share_no_reliable_clock_time"]

    # ---- by type / language / country / method / paywall
    reg_n = C.Counter(r["source_type"] for r in reg)
    g = group(lambda r: r["source_type"])
    write(out_dir / "by_source_type.csv", ["source_type", "registry_outlets"] + SH + ["languages", "top_outlet", "top_outlet_share", "top3_share"],
          [[t, reg_n[t]] + stats(g[t]) + [" ".join(sorted({r["language"] for r in g[t]})),
            *(lambda c: [c.most_common(1)[0][0], pct(c.most_common(1)[0][1], len(g[t])), pct(sum(v for _, v in c.most_common(3)), len(g[t]))])(C.Counter(r["source_name"] for r in g[t]))]
           for t in TYPES if g[t]])
    g = group(lambda r: r["language"])
    write(out_dir / "by_language.csv", ["language"] + SH, [[k] + stats(g[k]) for k in LANGS if g[k]])
    g = group(lambda r: r["country"])
    reg_c = C.Counter(r["country"] for r in reg)
    write(out_dir / "by_country.csv", ["country", "registry_outlets"] + SH,
          sorted([[k, reg_c[k]] + stats(v) for k, v in g.items()], key=lambda x: -x[2]))
    g = group(lambda r: r["collection_method"])
    write(out_dir / "by_method.csv", ["collection_method"] + SH, sorted([[k] + stats(v) for k, v in g.items()], key=lambda x: -x[1]))
    g = group(lambda r: r["paywall"])
    write(out_dir / "by_paywall.csv", ["registry_paywall"] + SH, sorted([[k] + stats(v) for k, v in g.items()], key=lambda x: -x[1]))
    g = group(lambda r: (r["language"], r["source_type"]))
    write(out_dir / "by_language_type.csv", ["language", "source_type"] + SH,
          [[l, t] + stats(g[(l, t)]) for l in LANGS for t in TYPES if g[(l, t)]])
    g = group(lambda r: "sanctioned" if r["sanctioned"] else "not sanctioned")
    write(out_dir / "by_sanction_flag.csv", ["registry_flag"] + SH, [[k] + stats(v) for k, v in g.items()])
    # Russian state versus other foreign state media
    g = group(lambda r: (r["source_type"], r["country"]))
    write(out_dir / "state_foreign_by_country.csv", ["country"] + SH,
          sorted([[k[1]] + stats(v) for k, v in g.items() if k[0] == "state_foreign"], key=lambda x: -x[1]))

    # ---- by outlet
    in_copy = {c["doc_id"]: c for c in copies}
    g = group(lambda r: r["source_name"])
    out_rows = []
    for name, rs in g.items():
        reg_row = by_name.get(name, {})
        meth = C.Counter(r["collection_method"] for r in rs)
        out_rows.append([name, rs[0]["source_domain"], rs[0]["country"], rs[0]["language"], rs[0]["source_type"],
                         reg_row.get("paywall", ""), "yes" if rs[0]["sanctioned"] else "no",
                         "yes" if rs[0]["validation"] else "no"] + stats(rs)[:5] + stats(rs)[6:] +
                        [" ".join(f"{k}:{v}" for k, v in meth.most_common()),
                         pct(sum(r["doc_id"] in in_copy for r in rs), len(rs))])
    out_rows.sort(key=lambda x: -x[8])
    write(out_dir / "by_outlet.csv", ["outlet", "domain", "country", "language", "source_type", "paywall", "sanction_flag", "validation_set"]
          + SH[:5] + SH[6:] + ["methods", "share_in_copy_group"], out_rows)
    have = set(g)
    write(out_dir / "registry_zero_rows.csv", ["outlet", "domain", "country", "language", "source_type", "paywall", "status"],
          [[r["name"], r["domain"] + ("/" + r["path_prefix"].strip("/") if r["path_prefix"] else ""), r["country"], r["language"], r["source_type"], r["paywall"], r["status"]]
           for r in reg if r["name"] not in have])
    zero = C.Counter(r["source_type"] for r in reg if r["name"] not in have)
    summary["registry_outlets_zero_rows"] = sum(zero.values())
    summary["registry_zero_rows_by_type"] = dict(zero)

    # ---- concentration
    cnt = C.Counter(r["source_name"] for r in rows)
    top = cnt.most_common()
    summary["top10_outlets_share"] = pct(sum(v for _, v in top[:10]), n)
    summary["top20_outlets_share"] = pct(sum(v for _, v in top[:20]), n)
    summary["outlets_under_10_rows"] = sum(v < 10 for v in cnt.values())
    summary["outlets_under_30_rows"] = sum(v < 30 for v in cnt.values())
    summary["outlets_title_only_all"] = sum(1 for name, rs in g.items() if not any(r["has_text"] for r in rs))
    summary["median_rows_per_outlet"] = S.median(cnt.values())

    # ---- timeline
    gd = group(lambda r: r["day"])
    write(out_dir / "by_day.csv", ["day", "partial", "rows", "with_text", "active_outlets"] + LANGS + TYPES,
          [[str(d), "yes" if d > LAST_COMPLETE_DAY else "no", len(gd[d]), sum(r["has_text"] for r in gd[d]),
            len({r["source_name"] for r in gd[d]})]
           + [sum(r["language"] == l for r in gd[d]) for l in LANGS]
           + [sum(r["source_type"] == t for r in gd[d]) for t in TYPES] for d in all_days])
    ph_rows = []
    for label, a, b in PHASES:
        rs = [r for r in rows if a <= r["day"] <= b]
        nd = (b - a).days + 1
        ph_rows.append([label, nd, len(rs), round(len(rs) / nd, 1), pct(len(rs), n)]
                       + [sum(r["language"] == l for r in rs) for l in LANGS]
                       + [sum(r["source_type"] == t for r in rs) for t in TYPES])
    write(out_dir / "by_phase.csv", ["phase", "days", "rows", "rows_per_day", "share_of_corpus"] + LANGS + TYPES, ph_rows)
    def peak(rs):
        """Day with the most active outlets (rows per day would let one prolific outlet set the peak)."""
        act = C.defaultdict(set)
        for r in rs:
            if r["day"] <= LAST_COMPLETE_DAY:
                act[r["day"]].add(r["source_name"])
        if not act:
            return None
        d = max(act, key=lambda k: (len(act[k]), k))
        return (str(d), len(act[d]))
    summary["peak_day"] = peak(rows)
    summary["peak_day_by_language"] = {l: peak([r for r in rows if r["language"] == l]) for l in LANGS}
    summary["peak_day_by_type"] = {t: peak([r for r in rows if r["source_type"] == t]) for t in TYPES}
    summary["rows_in_october_fr_en"] = sum(r["day"].month == 10 and r["language"] in ("fr", "en") for r in rows)
    summary["rows_in_october"] = sum(r["day"].month == 10 for r in rows)
    hours = C.Counter(r["published_at"].hour for r in rows if r["reliable_time"])
    summary["share_no_reliable_clock_time"] = pct(sum(not r["reliable_time"] for r in rows), n)
    summary["time_source"] = dict(C.Counter(r["time_source"] for r in rows))
    summary["share_reliable_clock_time_by_language"] = {
        l: pct(sum(r["reliable_time"] for r in rows if r["language"] == l), sum(r["language"] == l for r in rows))
        for l in LANGS}
    summary["hour_utc_histogram_reliable_times"] = {h: hours[h] for h in range(24)}
    summary["text_status"] = dict(C.Counter(r["text_status"] for r in rows))
    summary["page_kind"] = dict(C.Counter(r["page_kind"] for r in rows))
    summary["lang_detected_differs_conf_0_9"] = dict(C.Counter(
        f'{r["language"]}->{r["lang_detected"]}' for r in rows
        if r["lang_detected"] and r["lang_detected"] != r["language"] and r["lang_conf"] >= 0.9).most_common(10))
    # effective number of outlets per language (1 / Herfindahl), the real sample size for outlet-level claims
    summary["effective_outlets_by_language"] = {}
    for l in LANGS:
        c = C.Counter(r["source_name"] for r in rows if r["language"] == l)
        tot_l = sum(c.values())
        summary["effective_outlets_by_language"][l] = round(1 / sum((v / tot_l) ** 2 for v in c.values()), 1) if tot_l else 0

    # ---- title-only rows
    g2 = group(lambda r: r["source_name"])
    to = sorted([[k, v[0]["language"], v[0]["source_type"], v[0]["paywall"], len(v), sum(not r["has_text"] for r in v),
                  pct(sum(not r["has_text"] for r in v), len(v)),
                  " ".join(f"{a}:{b}" for a, b in C.Counter(r["collection_method"] for r in v if not r["has_text"]).most_common())]
                 for k, v in g2.items() if any(not r["has_text"] for r in v)], key=lambda x: -x[5])
    write(out_dir / "title_only_by_outlet.csv", ["outlet", "language", "source_type", "paywall", "rows", "title_only", "share_title_only", "methods_of_title_only"], to)
    tl = [len(r["title"] or "") for r in rows if not r["has_text"]]
    summary["title_only_rows"] = len(tl)
    summary["title_only_median_title_chars"] = int(S.median(tl)) if tl else 0
    summary["title_only_top5_outlets_share"] = pct(sum(x[5] for x in to[:5]), len(tl))

    # ---- copies
    by_id = {r["doc_id"]: r for r in rows}
    groups = C.defaultdict(list)
    for c in copies:
        groups[c["group_id"]].append(c)
    kinds = C.Counter(c["kind"] for c in copies)
    cross_outlet = cross_lang = cross_type = 0
    first_type = C.Counter()
    excess_by_type = C.Counter()
    lag_hours = []
    for gid, ms in groups.items():
        rs = [by_id[m["doc_id"]] for m in ms if m["doc_id"] in by_id]
        if len({r["source_name"] for r in rs}) > 1:
            cross_outlet += 1
            first = by_id.get(ms[0]["first_doc_id"])
            if first:
                first_type[first["source_type"]] += 1
                for r in rs:
                    if r["doc_id"] != first["doc_id"] and r["reliable_time"] and first["reliable_time"]:
                        lag_hours.append((r["published_at"] - first["published_at"]).total_seconds() / 3600)
        if len({r["language"] for r in rs}) > 1:
            cross_lang += 1
        if len({r["source_type"] for r in rs}) > 1:
            cross_type += 1
        for r in rs:
            if r["doc_id"] != ms[0]["first_doc_id"]:
                excess_by_type[r["source_type"]] += 1
    summary["copies"] = {
        "rows_in_groups": len(copies), "groups": len(groups), "share_of_corpus": pct(len(copies), n),
        "kinds": dict(kinds), "groups_cross_outlet": cross_outlet, "groups_cross_language": cross_lang,
        "groups_cross_type": cross_type, "largest_group": max(len(v) for v in groups.values()),
        "excess_rows": sum(excess_by_type.values()), "excess_rows_by_type": dict(excess_by_type),
        "first_mover_type_in_cross_outlet_groups": dict(first_type),
        "median_lag_hours_after_first": round(S.median(lag_hours), 1) if lag_hours else None,
        "lag_pairs_with_clock_time": len(lag_hours),
    }
    credit = C.Counter()
    credit_by_type = C.defaultdict(C.Counter)
    for c in copies:
        for a in c["wire_credit"] or []:
            credit[a] += 1
            if c["doc_id"] in by_id:
                credit_by_type[a][by_id[c["doc_id"]]["source_type"]] += 1
    write(out_dir / "wire_credit_in_copy_groups.csv", ["agency", "articles_in_copy_groups"] + TYPES,
          [[a, v] + [credit_by_type[a][t] for t in TYPES] for a, v in credit.most_common()])
    ct = C.Counter(by_id[c["doc_id"]]["source_type"] for c in copies if c["doc_id"] in by_id)
    tot = C.Counter(r["source_type"] for r in rows)
    write(out_dir / "copies_by_source_type.csv", ["source_type", "rows", "rows_in_copy_groups", "share", "excess_rows_not_first"],
          [[t, tot[t], ct[t], pct(ct[t], tot[t]), excess_by_type[t]] for t in TYPES if tot[t]])

    # ---- query terms
    empty = sum(not r["query_terms"] for r in rows)
    summary["rows_empty_query_terms"] = empty
    tc = C.defaultdict(C.Counter)
    for r in rows:
        for q in r["query_terms"] or []:
            tc[r["language"]][q] += 1
    write(out_dir / "query_terms.csv", ["language", "term", "rows", "share_of_language_rows"],
          [[l, q, v, pct(v, sum(r["language"] == l for r in rows))] for l in LANGS for q, v in tc[l].most_common(12)])

    # ---- timeline by source group, and where sitemap collection stops
    gg = group(lambda r: (r["group"], r["day"]))
    write(out_dir / "by_day_source_group.csv", ["day"] + GROUPS,
          [[str(d)] + [len(gg[(k, d)]) for k in GROUPS] for d in all_days])
    summary["source_groups"] = {}
    for k in GROUPS:
        rs = [r for r in rows if r["group"] == k]
        sep = [r for r in rs if r["day"].month == 9]
        summary["source_groups"][k] = {
            "rows": len(rs), "outlets": len({r["source_name"] for r in rs}),
            "september_rows_per_day": round(len(sep) / 30, 1),
            "share_on_or_after_17_oct": pct(sum(r["day"] >= dt.date(2026, 10, 17) for r in rs), len(rs)),
            "share_on_or_after_17_oct_outlet_bootstrap": boot_share(rs, lambda r: r["day"] >= dt.date(2026, 10, 17)),
            "effective_outlets": (lambda c: round(1 / sum((v / len(rs)) ** 2 for v in c.values()), 1) if rs else 0)(
                C.Counter(r["source_name"] for r in rs)),
            "peak_day": peak(rs)}
    sm = C.Counter(r["day"] for r in rows if r["collection_method"] == "sitemap")
    summary["sitemap_rows_last_days"] = {str(d): sm[d] for d in all_days[-5:]}
    summary["rows_after_5_nov"] = sum(r["day"] > LAST_COMPLETE_DAY for r in rows)

    # ---- concentration inside each language
    conc = []
    for l in LANGS:
        c = C.Counter(r["source_name"] for r in rows if r["language"] == l)
        tot_l, run, half = sum(c.values()), 0, 0
        for _, v in c.most_common():
            run += v
            half += 1
            if run >= tot_l / 2:
                break
        conc.append([l, len(c), half, "; ".join(a for a, _ in c.most_common(3)), pct(sum(v for _, v in c.most_common(3)), tot_l)])
    write(out_dir / "concentration_by_language.csv", ["language", "outlets", "outlets_holding_half", "three_largest", "their_share"], conc)

    # ---- wire credits in every text (copies.parquet only has them for grouped rows)
    cred, cred_t = C.Counter(), C.defaultdict(C.Counter)
    for r in rows:
        for a in r["credits"]:
            cred[a] += 1
            cred_t[a][r["source_type"]] += 1
    texts_t = C.Counter(r["source_type"] for r in rows if r["has_text"])
    any_t = C.Counter(r["source_type"] for r in rows if r["credits"])
    write(out_dir / "wire_credit_all_texts.csv", ["agency", "texts"] + TYPES, [[a, v] + [cred_t[a][t] for t in TYPES] for a, v in cred.most_common()])
    summary["share_of_texts_crediting_a_wire_by_type"] = {t: pct(any_t[t], texts_t[t]) for t in TYPES if texts_t[t]}

    # ---- copy groups (anchor-based since 10 Nov, so no group chains unrelated stories)
    multi = [v for v in groups.values() if len({by_id[m["doc_id"]]["source_name"] for m in v if m["doc_id"] in by_id}) > 1]
    single = [v for v in groups.values() if len({by_id[m["doc_id"]]["source_name"] for m in v if m["doc_id"] in by_id}) == 1]
    lags = sorted(m["hours_after_first"] for v in multi for m in v
                  if m["doc_id"] != m["first_doc_id"] and m.get("hours_after_first") is not None
                  and by_id[m["doc_id"]]["reliable_time"] and by_id[m["first_doc_id"]]["reliable_time"])
    summary["copy_groups"] = {
        "groups": len(groups), "largest_group": max((len(v) for v in groups.values()), default=0),
        "cross_outlet_groups": len(multi), "cross_outlet_rows": sum(len(v) for v in multi),
        "same_outlet_groups": len(single), "same_outlet_rows": sum(len(v) for v in single),
        "same_outlet_rows_by_outlet": dict(C.Counter(by_id[m["doc_id"]]["source_name"] for v in single for m in v).most_common(8)),
        "median_lag_hours_after_first_reliable_times": round(S.median(lags), 1) if lags else None,
        "lag_pairs": len(lags),
        "first_mover_type": dict(C.Counter(by_id[v[0]["first_doc_id"]]["source_type"] for v in multi).most_common())}

    # ---- odd rows
    summary["texts_over_20k_chars"] = sum(r["n_chars"] > 20000 for r in rows)
    summary["uk_rows_that_read_as_russian"] = sum(r["reads_as_russian"] for r in rows)
    summary["rows_gdelt_seen_time"] = sum(r["time_source"] == "gdelt_seen" for r in rows)
    summary["rows_midnight_timestamp"] = sum(r["midnight"] for r in rows)

    json.dump(summary, open(out_dir / "summary.json", "w"), indent=2, ensure_ascii=False, default=str)
    print(json.dumps(summary, indent=1, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main(*sys.argv[1:4])
