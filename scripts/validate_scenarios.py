"""Validate a scenarios extract before it becomes a model input.

Run this on every new export from cloud-1in1000.bertrand2_marts.scenarios
BEFORE pointing the catalog at it:

    python scripts/validate_scenarios.py data/05_model_input/<new>.csv

Checks, in the order they matter:

  C1 schema          the column contract the catalog and nodes require
  C2 keys            no duplicate (provider, scenario, geography, sector,
                     technology, year) rows -- duplicates silently multiply
                     rows in every downstream merge
  C3 group identity  the grouping key used by interpolate_scenarios_annually
                     (inputs_processing/nodes.py:876) omits scenario_provider,
                     so it is only safe while `scenario` carries the
                     AR6_<provider>_ prefix. Bare AR6 protocol names are shared
                     by up to five providers and would be interpolated together.
  C4 carbon price    the 2026-08 mart defect: the price must vary across years
                     and must NEVER differ by technology (it is per tonne CO2)
  C5 fuel price      DEFECT 2 (docs/presentations/altr_ar6-fuel-price-trace_
                     Brief-for-Max_v1.html): target fuel_price embeds the carbon
                     tax while the model also charges carbon_cost_net on top.
                     Detected as target-minus-baseline fuel price being a
                     constant multiple of the carbon price.
  C6 coverage        NaN share per numeric column, and the year grid, which is
                     what the annual interpolation has to work from.

Exit code 0 = every hard check passed. Non-zero = do not ship this extract.
Informational sections never fail the run.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent

REQUIRED = [
    "scenario_provider", "scenario", "scenario_type", "scenario_geography",
    "sector", "technology", "technology_type", "scenario_price",
    "scenario_pathway", "scenario_capacity_factor", "scenario_year",
    "country_iso2_list",
]
# Present in the 23-column extract; absent in the legacy 15-column download.
OPTIONAL = [
    "fuel_price", "carbon_price_usd_per_tco2", "lifetime_years",
    "efficiency_decimal", "capacity_additions_mw_per_yr",
    "om_cost_usd_per_mw_per_yr", "capital_cost_usd_per_mw",
    "annual_revenue_per_mw", "scrap_usd_per_mw", "price_unit", "pathway_unit",
]
KEY = ["scenario_provider", "scenario", "scenario_geography", "sector",
       "technology", "scenario_year"]
# The grouping key inside interpolate_scenarios_annually -- deliberately
# mirrored here, provider omitted, so C3 tests the real thing.
INTERP_GROUP = ["scenario", "scenario_type", "scenario_geography", "sector",
                "technology"]

# An implied emission factor above this (tCO2 per MWh of fuel) means the fuel
# price is carrying the carbon tax. Ex-carbon data sits at ~0.
EF_TOLERANCE = 0.02


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, name: str, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
        if not ok:
            self.failures.append(name)

    def info(self, line: str) -> None:
        print(f"  [info] {line}")


def normalise_year(df: pd.DataFrame) -> pd.DataFrame:
    """Accept either the mart's `year` or the model contract's `scenario_year`."""
    if "scenario_year" not in df.columns and "year" in df.columns:
        return df.rename(columns={"year": "scenario_year"})
    return df


def c1_schema(df: pd.DataFrame, r: Report) -> None:
    print("\nC1 schema")
    missing = [c for c in REQUIRED if c not in df.columns]
    r.check(not missing, "required columns present", f"missing {missing}" if missing else
            f"{len(df):,} rows x {len(df.columns)} columns")
    absent_optional = [c for c in OPTIONAL if c not in df.columns]
    if absent_optional:
        r.info(f"optional columns absent: {absent_optional}")


def c2_keys(df: pd.DataFrame, r: Report) -> None:
    print("\nC2 key uniqueness")
    key = [c for c in KEY if c in df.columns]
    dupes = int(df.duplicated(subset=key).sum())
    r.check(dupes == 0, "no duplicate scenario/geography/technology/year rows",
            f"{dupes:,} duplicate rows" if dupes else f"key = {key}")


def c3_group_identity(df: pd.DataFrame, r: Report) -> None:
    """A raw extract legitimately ships bare AR6 protocol names; the sweep script
    slices it per provider and re-adds the AR6_<provider>_ prefix
    (run_all_scenarios_comparison.py:408) before the catalog ever sees it. So the
    hard check applies to a file that is already a pipeline input -- one whose
    names are prefixed. For a raw extract the same conflation count is only a
    reminder that it must be sliced first.
    """
    print("\nC3 interpolation group identity")
    cols = [c for c in INTERP_GROUP if c in df.columns]
    if "scenario_provider" not in df.columns or len(cols) < len(INTERP_GROUP):
        r.info("skipped: provider or group columns absent")
        return

    conflated = int((df.groupby(cols, dropna=False)["scenario_provider"].nunique() > 1).sum())
    prefixed = 100 * float(df["scenario"].astype(str).str.startswith("AR6_").mean())

    if prefixed > 50:
        r.check(conflated == 0,
                "interpolation groups map to exactly one provider",
                f"{conflated:,} groups span multiple providers -- "
                "interpolate_scenarios_annually would merge unrelated series"
                if conflated else "names are prefixed, groups are provider-unique")
    else:
        r.info(f"raw extract: {prefixed:.0f}% of names carry an AR6_ prefix, and "
               f"{conflated:,} groups would span providers. Expected for an extract -- "
               "but it must be sliced per provider before the catalog points at it, "
               "never consumed whole.")


def c4_carbon_price(df: pd.DataFrame, r: Report) -> None:
    print("\nC4 carbon price")
    if "carbon_price_usd_per_tco2" not in df.columns:
        r.info("skipped: column absent")
        return
    cp = "carbon_price_usd_per_tco2"

    gt = df.groupby(["scenario_provider", "scenario", "scenario_geography", "technology"]).agg(
        ny=("scenario_year", "nunique"), nu=(cp, "nunique"), mx=(cp, "max"))
    gt = gt[(gt.ny > 1) & (gt.mx > 0)]
    varies = 100 * float((gt.nu > 1).mean()) if len(gt) else float("nan")

    gy = df.groupby(["scenario_provider", "scenario", "scenario_geography", "scenario_year"]).agg(
        nt=("technology", "nunique"), ncp=(cp, "nunique"), mx=(cp, "max"))
    gy = gy[(gy.nt > 1) & (gy.mx > 0)]
    by_tech = 100 * float((gy.ncp > 1).mean()) if len(gy) else 0.0

    r.check(varies > 95, "carbon price varies across years",
            f"{varies:.1f}% of series (want ~100; the 2026-08 mart defect froze it at 0%)")
    r.check(by_tech < 0.01, "carbon price does not differ by technology",
            f"{by_tech:.1f}% of scenario-years differ (want 0; a carbon price is per tonne)")
    # Negatives are not automatically wrong: TIAM-ECN reports a negative carbon
    # price in AR6 itself. What would be wrong is a negative this file invented.
    neg = df[df[cp] < 0]
    if len(neg):
        ref_path = REPO / "data" / "01_raw" / "ar6_carbon_prices.csv"
        ref_neg_providers = set()
        if ref_path.exists():
            ref = pd.read_csv(ref_path)
            ref_neg_providers = set(
                ref.loc[ref["carbon_price_usd_per_tco2"] < 0, "scenario_provider"].astype(str))
        # Sub-microdollar negatives are interpolation float noise, not data.
        material = neg[neg[cp] < -1e-6]
        invented = sorted(set(material["scenario_provider"].astype(str)) - ref_neg_providers)
        r.check(not invented, "negative carbon prices all trace to raw AR6",
                f"providers with negatives absent from the AR6 reference: {invented}"
                if invented else
                f"{len(material):,} material negatives, all from "
                f"{sorted(set(material['scenario_provider'].astype(str)))}")
        noise = len(neg) - len(material)
        if noise:
            r.info(f"{noise:,} negatives above -1e-6 -- interpolation float noise, harmless")
    else:
        r.check(True, "no negative carbon prices")
    r.info(f"rows with a positive carbon price: {100 * float((df[cp] > 0).mean()):.1f}%; "
           f"max {df[cp].max():,.0f} USD/t")


def load_pairs(df: pd.DataFrame, manifest: Path | None) -> list[tuple[str, str, str]]:
    """(provider, baseline, target) with scenario names as they appear in df."""
    if manifest is None or not manifest.exists():
        return []
    entries = json.load(open(manifest))["scenario_pairs"]
    present = set(df["scenario"].astype(str))
    pairs = []
    for e in entries:
        pfx = f"AR6_{e['provider']}_"
        for b, t in [(e["baseline_scenario"], e["target_scenario"]),
                     (e["baseline_scenario"].removeprefix(pfx),
                      e["target_scenario"].removeprefix(pfx))]:
            if b in present and t in present:
                pairs.append((e["provider"], b, t))
                break
    return pairs


def c5_fuel_price(df: pd.DataFrame, pairs: list[tuple[str, str, str]], r: Report) -> None:
    print("\nC5 fuel price ex-carbon")
    if "fuel_price" not in df.columns or "carbon_price_usd_per_tco2" not in df.columns:
        r.info("skipped: fuel_price or carbon_price_usd_per_tco2 absent")
        return
    if not pairs:
        r.info("skipped: no baseline/target pairs resolvable (pass --manifest)")
        return

    join = ["scenario_geography", "sector", "technology", "scenario_year"]
    worst: list[tuple[float, str, str, int]] = []
    for provider, base, targ in pairs:
        sub = df[df["scenario_provider"] == provider]
        b = sub[sub["scenario"] == base][join + ["fuel_price", "carbon_price_usd_per_tco2"]]
        t = sub[sub["scenario"] == targ][join + ["fuel_price", "carbon_price_usd_per_tco2"]]
        m = b.merge(t, on=join, suffixes=("_b", "_t"))
        # Implied emission factor: how much fuel price moved per dollar of carbon.
        dc = m["carbon_price_usd_per_tco2_t"] - m["carbon_price_usd_per_tco2_b"]
        m = m[dc > 1.0]
        if m.empty:
            continue
        implied = (m["fuel_price_t"] - m["fuel_price_b"]) / (
            m["carbon_price_usd_per_tco2_t"] - m["carbon_price_usd_per_tco2_b"])
        for tech, grp in implied.groupby(m["technology"]):
            if len(grp) < 50:
                continue
            worst.append((float(grp.median()), provider, str(tech), len(grp)))

    if not worst:
        r.info("no comparable baseline/target rows with a carbon differential")
        return

    worst.sort(reverse=True)
    for med, provider, tech, n in worst[:8]:
        r.info(f"implied EF {med:+.4f} tCO2/MWh_fuel -- {provider} / {tech} (n={n:,})")

    offenders = [w for w in worst if w[0] > EF_TOLERANCE]
    r.check(not offenders,
            "target fuel_price carries no carbon component",
            f"{len(offenders)} of {len(worst)} provider/technology blocks move with the "
            f"carbon price (worst {offenders[0][0]:.4f} tCO2/MWh, {offenders[0][1]} / "
            f"{offenders[0][2]}) -- the model charges carbon again on top"
            if offenders else f"{len(worst)} blocks checked, all within {EF_TOLERANCE}")


def c6_coverage(df: pd.DataFrame, r: Report) -> None:
    print("\nC6 coverage and year grid")
    years = df["scenario_year"].astype(int)
    step = np.diff(np.sort(years.unique()))
    r.info(f"years {years.min()}-{years.max()}, {years.nunique()} distinct, "
           f"modal step {int(np.bincount(step).argmax()) if len(step) else 0}")

    numeric = [c for c in ["scenario_price", "fuel_price", "scenario_pathway",
                           "scenario_capacity_factor", "carbon_price_usd_per_tco2",
                           "lifetime_years"] if c in df.columns]
    for c in numeric:
        nan = 100 * float(df[c].isna().mean())
        r.info(f"{c}: {nan:.1f}% NaN")
    all_nan = [c for c in numeric if df[c].isna().all()]
    r.check(not all_nan, "no wholly empty numeric column", f"empty: {all_nan}" if all_nan else "")

    pathway_nan = 100 * float(df["scenario_pathway"].isna().mean())
    r.check(pathway_nan < 50, "scenario_pathway is populated", f"{pathway_nan:.1f}% NaN")

    if "pathway_unit" in df.columns:
        units = df["pathway_unit"].dropna().unique()[:5]
        r.info(f"pathway_unit values: {list(units)} -- power rows carry capacity (MW) "
               "since ar6_scenario_workflow a93e2e1, whatever the label says")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", type=Path, help="scenarios CSV to validate")
    ap.add_argument("--manifest", type=Path,
                    default=REPO / "workspace" / "scenario_manifest.json",
                    help="scenario_manifest.json, for baseline/target pairing in C5")
    args = ap.parse_args()

    if not args.path.exists():
        print(f"not found: {args.path}", file=sys.stderr)
        return 2

    print(f"validating {args.path} ({args.path.stat().st_size / 1e6:.0f} MB)")
    df = normalise_year(pd.read_csv(args.path, low_memory=False))

    r = Report()
    c1_schema(df, r)
    if r.failures:
        print("\nschema failed -- later checks would be meaningless")
        return 1
    c2_keys(df, r)
    c3_group_identity(df, r)
    c4_carbon_price(df, r)
    c5_fuel_price(df, load_pairs(df, args.manifest), r)
    c6_coverage(df, r)

    print()
    if r.failures:
        print(f"FAILED {len(r.failures)} check(s): {', '.join(r.failures)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
