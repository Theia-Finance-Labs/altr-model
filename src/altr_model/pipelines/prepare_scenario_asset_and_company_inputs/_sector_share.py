"""Sector-share build-out for increasing technologies that start near zero.

The technology-share rule grows a company's capacity in a technology by the
scenario's growth RATE in that technology:

    company(t) = company(t0) x scenario(t) / scenario(t0)

Where the scenario starts the technology at zero the rate is infinite, and
where it starts at a sliver of the sector it is a multiple no company builds.
The sector market-share approach of the PACTA methodology hands the company
its share of the WHOLE sector times the capacity the scenario adds instead:

    company(t) = company(t0)
                 + company_sector(t0) / scenario_sector(t0)
                   x (scenario(t) - scenario(t0))

`sector_share_start_threshold` (null = off) switches an increasing technology
to that rule where the scenario starts it at or below the given share of the
sector's capacity in the region.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

SECTOR_KEYS = ["scenario", "sector", "scenario_geography"]
TECHNOLOGY_KEYS = ["sector", "scenario_geography", "technology"]
COMPANY_SECTOR_KEYS = ["company_id", "scenario_geography", "sector"]


def scenario_sector_terms(scenario_pathways: pd.DataFrame) -> pd.DataFrame:
    """Per scenario row: `start_share` and `smsp`, both as shares of the sector.

    `start_share` is the technology's start capacity over the sector's start
    capacity; `smsp` is the capacity the technology has added since the start
    over the same denominator. The start is each technology's first year, as
    in `calculate_tmsr`. The sector total counts LEAF technologies only: the
    extract also carries aggregate parents (``CoalCap`` = ``CoalCap - w/o CCS``
    + ``CoalCap - w/ CCS``), which would count the same capacity twice.
    """
    keys = [*SECTOR_KEYS, "technology"]
    ordered = scenario_pathways.sort_values("year")
    start = ordered.groupby(keys)["scenario_pathway"].transform("first")

    technologies = set(ordered["technology"].unique())
    parents = {
        t for t in technologies if any(o.startswith(t + " - ") for o in technologies)
    }
    per_technology = ordered.assign(_start=start).drop_duplicates(keys)
    sector_start = (
        per_technology[~per_technology["technology"].isin(parents)]
        .groupby(SECTOR_KEYS)["_start"]
        .sum()
        .rename("_sector_start")
    )
    sector = ordered.join(sector_start, on=SECTOR_KEYS)["_sector_start"]
    sector = sector.where(sector > 0)  # an empty sector has no shares

    return ordered[[*keys, "year"]].assign(
        start_share=start / sector,
        smsp=(ordered["scenario_pathway"] - start) / sector,
    )


def apply_sector_share_rule(
    company_scenarios: pd.DataFrame,
    scenario_pathways: pd.DataFrame,
    threshold: float | None,
) -> pd.DataFrame:
    """Put `scenario_activity` on the sector-share rule where it applies.

    `company_scenarios` is the scenario pair merged onto each company's start
    capacity, already carrying the technology-share `scenario_activity`. With
    `threshold=None` it is returned untouched. Otherwise an increasing
    technology-geography switches in BOTH scenarios when EITHER starts it at or
    below `threshold`, so one rule builds both pathways; everything else keeps
    the value it came with.
    """
    if threshold is None:
        return company_scenarios

    terms = scenario_sector_terms(scenario_pathways)
    near_zero = (
        terms.groupby(TECHNOLOGY_KEYS)["start_share"]
        .min()
        .le(threshold)
        .rename("_near_zero")
    )
    company_sector = (
        company_scenarios.drop_duplicates([*COMPANY_SECTOR_KEYS, "technology"])
        .groupby(COMPANY_SECTOR_KEYS)["initial_company_activity"]
        .sum()
        .rename("_company_sector")
    )
    merged = (
        company_scenarios.merge(
            terms.drop(columns="start_share"),
            on=[*SECTOR_KEYS, "technology", "year"],
            how="left",
            validate="many_to_one",
        )
        .join(near_zero, on=TECHNOLOGY_KEYS)
        .join(company_sector, on=COMPANY_SECTOR_KEYS)
    )
    switched = merged["increasing"].eq(True) & merged["_near_zero"].eq(True)
    sector_share_activity = (
        merged["initial_company_activity"] + merged["_company_sector"] * merged["smsp"]
    )

    pairs = merged.loc[switched, ["technology", "scenario_geography"]].drop_duplicates()
    logger.info(
        "Sector-share build-out (start share <= %s): %d technology-geography "
        "pair(s) switched. First 20: %s",
        threshold,
        len(pairs),
        sorted(map(tuple, pairs.to_numpy()))[:20],
    )
    return merged.assign(
        scenario_activity=merged["scenario_activity"].where(
            ~switched, sector_share_activity
        )
    ).drop(columns=["smsp", "_near_zero", "_company_sector"])
