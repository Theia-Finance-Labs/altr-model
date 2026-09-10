"""The scenario validator must catch the defects it exists to catch.

Each test builds a minimal two-scenario frame, injects one defect, and asserts
the corresponding check fails -- and that the clean frame passes everything.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "validate_scenarios", REPO / "scripts" / "validate_scenarios.py")
assert _spec is not None and _spec.loader is not None
vs = importlib.util.module_from_spec(_spec)
sys.modules["validate_scenarios"] = vs
_spec.loader.exec_module(vs)

PROVIDER = "WITCH 5.0"
BASE, TARGET = "EN_NoPolicy", "EN_NPi2020_500"
YEARS = list(range(2025, 2051))
# Three geographies keep every provider/technology block above the 50-row
# minimum C5 needs before it trusts a median.
GEOGRAPHIES = {"CHN": "CN", "USA": "US", "IND": "IN"}


def frame() -> pd.DataFrame:
    """Clean two-scenario extract: carbon rises in the target, fuel price does not."""
    rows = []
    for scenario in (BASE, TARGET):
        for tech in ("CoalCap - w/o CCS", "GasCap - w/o CCS"):
            for geography, iso2 in GEOGRAPHIES.items():
                for year in YEARS:
                    carbon = 0.0 if scenario == BASE else 10.0 * (year - 2024)
                    rows.append({
                        "scenario_provider": PROVIDER,
                        "scenario": scenario,
                        "scenario_type": "baseline" if scenario == BASE else "target",
                        "scenario_geography": geography,
                        "sector": "Power",
                        "technology": tech,
                        "technology_type": "carbontech",
                        "scenario_price": 25.0,
                        "fuel_price": 20.0 if tech.startswith("Coal") else 40.0,
                        "scenario_pathway": 1000.0,
                        "scenario_capacity_factor": 0.6,
                        "scenario_year": year,
                        "country_iso2_list": iso2,
                        "carbon_price_usd_per_tco2": carbon,
                        "pathway_unit": "MWh/yr",
                    })
    return pd.DataFrame(rows)


@pytest.fixture
def manifest(tmp_path: Path) -> Path:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"scenario_pairs": [{
        "provider": PROVIDER,
        "baseline_scenario": f"AR6_{PROVIDER}_{BASE}",
        "target_scenario": f"AR6_{PROVIDER}_{TARGET}",
    }]}))
    return path


def run(df: pd.DataFrame, tmp_path: Path, manifest: Path) -> list[str]:
    """Run the validator over df and return the list of failed check names."""
    path = tmp_path / "scenarios.csv"
    df.to_csv(path, index=False)
    report = vs.Report()
    loaded = vs.normalise_year(pd.read_csv(path, low_memory=False))
    vs.c1_schema(loaded, report)
    vs.c2_keys(loaded, report)
    vs.c3_group_identity(loaded, report)
    vs.c4_carbon_price(loaded, report)
    vs.c5_fuel_price(loaded, vs.load_pairs(loaded, manifest), report)
    vs.c6_coverage(loaded, report)
    return report.failures


def test_clean_extract_passes(tmp_path, manifest):
    assert run(frame(), tmp_path, manifest) == []


def test_carbon_in_fuel_price_is_caught(tmp_path, manifest):
    """DEFECT 2: target fuel_price = baseline + carbon x EF."""
    df = frame()
    target = df["scenario"] == TARGET
    df.loc[target, "fuel_price"] += df.loc[target, "carbon_price_usd_per_tco2"] * 0.35
    assert "target fuel_price carries no carbon component" in run(df, tmp_path, manifest)


def test_frozen_carbon_price_is_caught(tmp_path, manifest):
    """The 2026-08 mart defect: the price does not move with the year."""
    df = frame()
    df["carbon_price_usd_per_tco2"] = 50.0
    assert "carbon price varies across years" in run(df, tmp_path, manifest)


def test_per_technology_carbon_price_is_caught(tmp_path, manifest):
    """A carbon price is per tonne of CO2 -- it can never differ by technology."""
    df = frame()
    coal = df["technology"].str.startswith("Coal")
    df.loc[coal, "carbon_price_usd_per_tco2"] *= 1.5
    assert "carbon price does not differ by technology" in run(df, tmp_path, manifest)


def test_duplicate_keys_are_caught(tmp_path, manifest):
    df = pd.concat([frame(), frame().head(10)], ignore_index=True)
    assert "no duplicate scenario/geography/technology/year rows" in run(df, tmp_path, manifest)


def test_missing_column_is_caught(tmp_path, manifest):
    df = frame().drop(columns=["scenario_capacity_factor"])
    assert "required columns present" in run(df, tmp_path, manifest)


def test_prefixed_names_spanning_providers_are_caught(tmp_path, manifest):
    """Prefixed names are a pipeline input; groups must then be provider-unique."""
    a = frame()
    a["scenario"] = f"AR6_{PROVIDER}_" + a["scenario"]
    b = frame()
    b["scenario_provider"] = "REMIND-MAgPIE 2.1-4.2"
    b["scenario"] = f"AR6_{PROVIDER}_" + b["scenario"]  # same name, other provider
    df = pd.concat([a, b], ignore_index=True)
    assert "interpolation groups map to exactly one provider" in run(df, tmp_path, manifest)


def test_invented_negative_carbon_price_is_caught(tmp_path, manifest):
    """Negatives are fine if raw AR6 reports them; WITCH is not one of those."""
    df = frame()
    df.loc[df["scenario"] == TARGET, "carbon_price_usd_per_tco2"] = -30.0
    assert "negative carbon prices all trace to raw AR6" in run(df, tmp_path, manifest)
