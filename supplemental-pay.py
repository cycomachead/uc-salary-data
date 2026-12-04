#!/usr/bin/env python3
"""How much do UC faculty supplement their salary with other pay?

Reads one year of the raw salary download (data/json/all-records-<year>.json.gz),
joins data/title_categories.csv on title, and answers two questions for
general-campus faculty (health sciences titles excluded):

  1. What % of faculty receive any "other pay"?
  2. How large is other pay as a % of regular (academic-year) pay?

each by Senate / Lecturer x Jr / Sr and by campus.

  python3 supplemental-pay.py                  # 2025, health sciences excluded
  python3 supplemental-pay.py --year 2024
  python3 supplemental-pay.py --include-health # keep is_health = 'Y' titles (adds UCSF)

Outputs
  output/supplemental_pay_<year>.pdf   two pages, one per question: bars by campus, a panel per group
  output/supplemental_pay_<year>.csv   every campus x group cell behind the charts

Definitions
  * Other income = the `other` pay column (> 0 counts as supplementing).
    AY salary = the `regular` pay column.  Rows with regular <= 0 are dropped.
  * Senate = category "Senate Faculty" in the series listed in SENATE_SERIES
    (ladder rank, in residence, clinical X, teaching professor, agronomist /
    astronomer, acting professor).  Jr = level 1 (assistant rank), Sr =
    associate and above.  UNIV PROF carries level 1 in the CSV but is Sr.
  * Lecturer (non-Senate) = Unit 18 lecturers only.  Jr = "Lecturer (Pre-Six)",
    Sr = "Lecturer (Continuing)" and "Senior Lecturer (Continuing)".
  * Not included: adjunct, Health Sciences Clinical and visiting titles; recall
    and emeritus titles; summer-session-only and miscellaneous / part-time
    lecturer titles.
  * Health sciences: titles with is_health = 'Y' are dropped.  That leaves only
    a couple of dozen faculty at San Francisco, so UCSF has no campus row (it
    still counts in the "All UC" row).
  * UC Law San Francisco ("UC SF Law" in the payroll data) is a separate
    institution, not a UC campus, and is left out entirely - no row, and not
    in the "All UC" totals.
  * "Other pay as % of regular pay" is total other pay / total regular pay over
    everyone in the cell, including people with no other pay.  A mean of
    individual ratios is avoided because part-time lecturers with very small
    regular pay distort it.  The CSV also has the median individual ratio among
    people who do have other pay.
"""

import argparse
import gzip
import json
import os
import textwrap

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402

import uc_titles as T  # noqa: E402

RECORD_COLUMNS = ["id", "year", "location", "first", "last", "title", "gross", "regular", "overtime", "other"]

SENATE_SERIES = [
    "Ladder Rank (Professor series)",
    "Professor In Residence (Senate; health sciences)",
    "Professor of Clinical X (Senate; health sciences)",
    "Teaching Professor (SOE/PSOE; formerly LSOE)",
    "Agronomist / Astronomer (AES & observatories)",
    "Acting Professor",
]
LECTURER_JR = ["Lecturer (Pre-Six)"]
LECTURER_SR = ["Lecturer (Continuing)", "Senior Lecturer (Continuing)"]
SENATE_ALWAYS_SR = {"UNIV PROF"}   # level 1 in title_categories.csv, but a senior rank

ALL = "All"
ALL_UC = "All UC"
GROUPS = ["Senate Jr", "Senate Sr", "Lecturer Jr", "Lecturer Sr"]
GROUP_HEADINGS = {
    "Senate Jr": "Senate Jr\nassistant rank",
    "Senate Sr": "Senate Sr\nassociate and above",
    "Lecturer Jr": "Lecturer Jr\npre-six",
    "Lecturer Sr": "Lecturer Sr\ncontinuing",
    ALL: "All faculty",
}
EXCLUDED_LOCATIONS = {"UC SF Law"}  # UC Law San Francisco: affiliated, but not a UC campus
NO_CAMPUS_ROW = {"San Francisco"}  # almost nobody left once health sciences is excluded
MIN_CELL_N = 10                    # cells with fewer people are left blank on the charts
SMALL_CELL_N = 50                  # bars covering fewer people than this are labelled with their n

MEASURES = [
    # column, PDF page title, value format
    ("pct_any", "Share of faculty who received any other pay", "{:.1f}%"),
    ("other_pct_regular", "Other pay as a share of regular (academic-year) pay", "{:.1f}%"),
]

# Chart inks (same surface / text tokens as growth-chart.py); one hue per faculty type.
SURF, TXT, TXT2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e3e2de"
GROUP_COLORS = {"Senate Jr": "#2a78d6", "Senate Sr": "#2a78d6",
                "Lecturer Jr": "#eb6834", "Lecturer Sr": "#eb6834", ALL: "#52514e"}


def load_faculty(year, include_health=False):
    """One row per faculty payroll record in scope, with `group` assigned."""
    path = f"data/json/all-records-{year}.json.gz"
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found")
    with gzip.open(path) as f:
        df = pd.DataFrame([r["cell"] for r in json.load(f)], columns=RECORD_COLUMNS)
    for c in ("regular", "other"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    cats = pd.read_csv(T.TITLE_CATEGORIES_CSV,
                       usecols=["title", "category", "secondary_category", "is_health", "level"])
    df = df.merge(cats, on="title", how="left", validate="many_to_one")

    senate = (df.category == T.SEN) & df.secondary_category.isin(SENATE_SERIES)
    senate_jr = senate & (df.level == 1) & ~df.title.isin(SENATE_ALWAYS_SR)
    lect = df.category == T.LECT
    df["group"] = None
    df.loc[senate, "group"] = "Senate Sr"
    df.loc[senate_jr, "group"] = "Senate Jr"
    df.loc[lect & df.secondary_category.isin(LECTURER_JR), "group"] = "Lecturer Jr"
    df.loc[lect & df.secondary_category.isin(LECTURER_SR), "group"] = "Lecturer Sr"
    df = df[df.group.notna() & ~df.location.isin(EXCLUDED_LOCATIONS)]

    n_health = int((df.is_health == "Y").sum())
    if not include_health:
        df = df[df.is_health != "Y"]
    no_regular = ~(df.regular > 0)
    print(f"{year}: {len(df):,} faculty rows"
          + (f" ({n_health:,} health sciences rows excluded)" if not include_health else " (health sciences included)")
          + f"; dropping {int(no_regular.sum()):,} with regular pay <= 0")
    df = df[~no_regular].copy()
    df["other"] = df.other.fillna(0)
    return df


def summarize(df):
    """Long table: one row per location x group, with All / All UC margins."""
    def cells(d, location=None, group=None):
        keys = [k for k, fixed in (("location", location), ("group", group)) if fixed is None]
        rows = []
        for key, g in (d.groupby(keys) if keys else [((), d)]):
            key = dict(zip(keys, key if isinstance(key, tuple) else (key,)))
            supp = g[g.other > 0]
            rows.append({
                "location": location or key["location"],
                "group": group or key["group"],
                "n": len(g),
                "n_with_other": len(supp),
                "regular_pay": round(g.regular.sum()),
                "other_pay": round(g.other.sum()),
                "pct_any": 100 * len(supp) / len(g),
                "other_pct_regular": 100 * g.other.sum() / g.regular.sum(),
                "median_pct_among_with_other": 100 * (supp.other / supp.regular).median() if len(supp) else None,
            })
        return rows

    out = pd.DataFrame(cells(df) + cells(df, group=ALL) + cells(df, location=ALL_UC)
                       + cells(df, location=ALL_UC, group=ALL))
    locations = sorted(set(out.location) - {ALL_UC}) + [ALL_UC]
    out["location"] = pd.Categorical(out.location, locations, ordered=True)
    out["group"] = pd.Categorical(out.group, GROUPS + [ALL], ordered=True)
    return out.sort_values(["location", "group"]).reset_index(drop=True)


def draw_page(pdf, table, column, title, fmt, year, include_health):
    """One page: a panel of horizontal bars per group, campuses as shared rows."""
    cols = GROUPS + [ALL]
    cell = {(r.location, r.group): r for r in table.itertuples()}

    def value(loc, grp):
        c = cell.get((loc, grp))
        return getattr(c, column) if c is not None and c.n >= MIN_CELL_N else None

    campuses = [loc for loc in table.location.cat.categories
                if loc != ALL_UC and (loc not in NO_CAMPUS_ROW or include_health)]
    campuses.sort(key=lambda loc: -(value(loc, ALL) or 0))        # highest overall first
    rows = campuses + [ALL_UC]
    ys = [j + (0.45 if r == ALL_UC else 0) for j, r in enumerate(rows)]   # All UC set apart
    vmax = max(v for r in rows for g in cols if (v := value(r, g)) is not None)
    step = next(s for s in (5, 10, 20, 25, 50) if vmax / s <= 4)
    ticks = list(range(0, int(vmax) + 1, step))

    fig = plt.figure(figsize=(11, 8.5), facecolor=SURF)
    left, right, bottom, height, wgap = 0.135, 0.975, 0.215, 0.575, 0.014
    width = (right - left - wgap * len(cols)) / len(cols)        # one extra gap goes before "All"
    for i, grp in enumerate(cols):
        x0 = left + i * (width + wgap) + (wgap if grp == ALL else 0)
        ax = fig.add_axes([x0, bottom, width, height], facecolor=SURF)
        for y, loc in zip(ys, rows):
            v, n = value(loc, grp), getattr(cell.get((loc, grp)), "n", 0)
            if v is None:
                ax.text(0, y, " none" if n == 0 else f" n = {n:,} (too few)", va="center", fontsize=8.5, color=TXT2)
                continue
            ax.barh(y, v, height=0.62, color=GROUP_COLORS[grp], lw=0)
            label = ax.text(v + vmax * 0.02, y, fmt.format(v), va="center", fontsize=10.5, color=TXT, zorder=4,
                            fontweight="bold" if loc == ALL_UC else "normal",
                            bbox=dict(facecolor=SURF, edgecolor="none", pad=1.2))   # masks grid / guide line
            if n < SMALL_CELL_N:
                ax.annotate(f"n={n}", (1, 0.5), xycoords=label, xytext=(2, 0), textcoords="offset points",
                            va="center", fontsize=7.5, color=TXT2, zorder=4,
                            bbox=dict(facecolor=SURF, edgecolor="none", pad=1.2))
        ref = value(ALL_UC, grp)                                  # the group's systemwide value, as a guide
        if ref is not None:
            ax.plot([ref, ref], [ys[0] - 0.5, ys[-2] + 0.5], color=TXT, lw=0.9, ls=(0, (2, 2)), zorder=3)
        ax.set_xlim(0, vmax * 1.8)
        ax.set_ylim(ys[-1] + 0.6, ys[0] - 0.6)
        ax.set_xticks(ticks, [f"{t}%" for t in ticks], fontsize=7.5, color=TXT2)
        ax.set_yticks(ys if i == 0 else [], rows if i == 0 else [],
                      fontsize=11, color=TXT)
        if i == 0:
            ax.get_yticklabels()[-1].set_fontweight("bold")
        ax.tick_params(length=0, pad=6)
        ax.grid(axis="x", color=GRID, lw=0.6)
        ax.set_axisbelow(True)
        for side in ("top", "right", "bottom"):
            ax.spines[side].set_visible(False)
        ax.spines["left"].set_color(TXT2)
        ax.spines["left"].set_linewidth(0.8)
        head, _, sub = GROUP_HEADINGS[grp].partition("\n")
        ax.text(0, 1.075, head, transform=ax.transAxes, fontsize=11.5, fontweight="bold", color=TXT, va="bottom")
        ax.text(0, 1.04, sub, transform=ax.transAxes, fontsize=8.5, color=TXT2, va="bottom")

    fig.text(0.04, 0.93, title, fontsize=17, fontweight="bold", color=TXT, va="bottom")
    scope = "health sciences titles included" if include_health else "health sciences excluded"
    fig.text(0.04, 0.895, f"UC Senate faculty and Unit 18 lecturers by campus, {year} payroll, {scope}.",
             fontsize=10.5, color=TXT2, va="bottom")
    how = ("Bars show the % of people whose other pay is greater than $0." if column == "pct_any" else
           "Bars show total other pay / total regular pay over everyone in the group, including people with no other pay.")
    notes = [
        how + " All panels share one scale. Campuses are ordered by the All faculty value; the dashed line "
        f"in each panel marks that group's {ALL_UC} value. n is shown where a bar covers fewer than "
        f"{SMALL_CELL_N} people (all counts are in the CSV).",
        "Senate = ladder-rank and equivalent series incl. teaching professors (Jr = assistant rank). "
        "Lecturer = Unit 18 (Jr = pre-six, Sr = continuing). Excludes adjunct, HS clinical, visiting, "
        "recall, emeritus, summer-only and misc. part-time lecturer titles, and anyone with no regular pay.",
    ]
    if not include_health:
        notes.append(f"{ALL_UC} includes the few non-health-sciences faculty at San Francisco, "
                     "which is too small for its own row. UC Law San Francisco is not included.")
    notes.append(f"Source: UC annual wage data ({year}); titles classified in data/title_categories.csv.")
    fig.text(0.04, 0.165, "\n".join(textwrap.fill(n, 150) for n in notes), fontsize=8, color=TXT2,
             va="top", linespacing=1.45)
    pdf.savefig(fig, facecolor=SURF)
    plt.close(fig)


def print_tables(table):
    wide = {m: table.pivot(index="location", columns="group", values=m) for m in ("n", "pct_any", "other_pct_regular")}
    print("\nN");                                    print(wide["n"].fillna(0).astype(int).to_string())
    print("\n% with any other pay");                 print(wide["pct_any"].round(1).to_string())
    print("\nOther pay as % of regular pay");        print(wide["other_pct_regular"].round(1).to_string())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--year", type=int, default=2025)
    ap.add_argument("--include-health", action="store_true",
                    help="keep health sciences titles (is_health = 'Y'); output files get an _incl_health suffix")
    ap.add_argument("--out-dir", default="output")
    args = ap.parse_args()

    table = summarize(load_faculty(args.year, args.include_health))
    print_tables(table)

    os.makedirs(args.out_dir, exist_ok=True)
    stem = os.path.join(args.out_dir, f"supplemental_pay_{args.year}" + ("_incl_health" if args.include_health else ""))
    table.round({"pct_any": 2, "other_pct_regular": 2, "median_pct_among_with_other": 2}).to_csv(stem + ".csv", index=False)
    print("\nwrote", stem + ".csv")
    with PdfPages(stem + ".pdf") as pdf:
        for column, title, fmt in MEASURES:
            draw_page(pdf, table, column, title, fmt, args.year, args.include_health)
    print("wrote", stem + ".pdf")


if __name__ == "__main__":
    main()
