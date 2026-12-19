"""Sector-share build-out for increasing technologies that start near zero.

`sector_share_start_threshold` (default null) switches an increasing technology
from the technology-share rule to the sector-share rule when the scenario
starts it at or below that share of the sector's capacity in the region.

Technology-share rule (the default, and the only rule for decreasing
technologies): a company's capacity follows the scenario's growth RATE in the
technology,

    company(t) = company(t0) x scenario(t) / scenario(t0)

which is undefined where the scenario starts at zero, and a multiple no company
builds where it starts at a sliver.

Sector-share rule (the sector market-share approach of the PACTA methodology):
the company takes its share of the whole sector times the capacity the scenario
ADDS in the technology,

    company(t) = company(t0)
                 + company_sector(t0) / scenario_sector(t0)
                   x (scenario(t) - scenario(t0))

Every number below is invented and round, so each expected value can be
checked by hand.
"""

import numpy as np
import pandas as pd
import pytest
from altr_model.pipelines.calculate_company_trajectories._baseline_nodes import (
    calculate_tmsr,
)
from altr_model.pipelines.calculate_company_trajectories.nodes import (
    compute_baseline_and_target_trajectories,
)
from altr_model.pipelines.prepare_scenario_asset_and_company_inputs._input_nodes import (
    determine_increasing_or_decreasing_techs,
)
from altr_model.pipelines.prepare_scenario_asset_and_company_inputs.nodes import (
    FINANCIAL_SURFACE_COLUMNS,
    prepare_company_projection_inputs,
)

YEARS = [2025, 2026, 2027]
COAL = "CoalCap - w/o CCS"
WIND = "WindCap - Onshore"
GEOTHERMAL = "GeothermalCap"  # the scenario starts it at ZERO
CSP = "SolarCap - CSP"  # the scenario starts it at 0.1% of the sector

#: Scenario capacity, MW. The sector starts at 799 + 200 + 0 + 1 = 1000 MW in
#: both scenarios.
PATHWAYS = {
    "target": {
        COAL: [799.0, 700.0, 600.0],
        WIND: [200.0, 300.0, 400.0],
        GEOTHERMAL: [0.0, 10.0, 20.0],
        CSP: [1.0, 51.0, 101.0],
    },
    "baseline": {
        COAL: [799.0, 799.0, 799.0],
        WIND: [200.0, 220.0, 240.0],
        GEOTHERMAL: [0.0, 2.0, 4.0],
        CSP: [1.0, 3.0, 5.0],
    },
}

#: Company start capacity, MW. C1 holds 80 + 10 + 5 + 5 = 100 MW: 10% of the
#: sector. C2 holds coal only.
HOLDINGS = {
    "C1": {COAL: 80.0, WIND: 10.0, GEOTHERMAL: 5.0, CSP: 5.0},
    "C2": {COAL: 50.0},
}


def _scenario_pathways(
    pathways: dict | None = None, include_parent: bool = True
) -> pd.DataFrame:
    """The scenario pair as `prepare_scenario_pathways` hands it on."""
    pathways = pathways or PATHWAYS
    rows = [
        {
            "scenario": f"{scenario_type}_scenario",
            "scenario_type": scenario_type,
            "scenario_geography": "World",
            "sector": "Power",
            "technology": technology,
            "year": year,
            "scenario_pathway": value,
        }
        for scenario_type, technologies in pathways.items()
        for technology, values in technologies.items()
        for year, value in zip(YEARS, values)
    ]
    if include_parent:
        # The extract also carries the family total next to its variants.
        rows += [
            {**row, "technology": "CoalCap"}
            for row in rows
            if row["technology"] == COAL
        ]
    frame = calculate_tmsr(pd.DataFrame(rows))
    frame = frame.merge(
        determine_increasing_or_decreasing_techs(frame),
        on=["technology", "scenario_geography"],
        validate="many_to_one",
    )
    for column in FINANCIAL_SURFACE_COLUMNS:
        if column != "scenario":
            frame[column] = 1.0
    return frame


def _asset_panel() -> pd.DataFrame:
    """One asset per company-technology, flat over the panel years."""
    return pd.DataFrame(
        [
            {
                "company_id": company,
                "company_name": f"Company {company}",
                "scenario_geography": "World",
                "sector": "Power",
                "technology": technology,
                "year": year,
                "asset_activity": capacity,
            }
            for company, holdings in HOLDINGS.items()
            for technology, capacity in holdings.items()
            for year in YEARS
        ]
    )


def _activity(
    projection: pd.DataFrame,
    technology: str,
    scenario_type: str = "target",
    company: str = "C1",
) -> list[float]:
    rows = projection[
        projection["company_id"].eq(company) & projection["technology"].eq(technology)
    ].sort_values("year")
    return rows[f"scenario_activity_{scenario_type}"].tolist()


def _projection(threshold: float | None, **pathway_kwargs) -> pd.DataFrame:
    return prepare_company_projection_inputs(
        _asset_panel(),
        _scenario_pathways(**pathway_kwargs),
        sector_share_start_threshold=threshold,
    )


# ── default: nothing changes ──────────────────────────────────────────────────


def test_the_default_keeps_the_technology_share_rule():
    panel, pathways = _asset_panel(), _scenario_pathways()

    default = prepare_company_projection_inputs(panel, pathways)

    pd.testing.assert_frame_equal(default, _projection(None))
    # The behaviour the option exists to replace, pinned so it stays the default:
    # a zero start gives an infinite rate, a 1 MW start a 51x and a 101x one.
    assert not np.isfinite(_activity(default, GEOTHERMAL)[1:]).any()
    assert _activity(default, CSP) == pytest.approx([5.0, 255.0, 505.0])


# ── the two cases the option is for ───────────────────────────────────────────


def test_a_zero_start_takes_the_company_sector_share_of_added_capacity():
    projection = _projection(0.01)

    # C1 holds 10% of the sector, so it builds 10% of each MW the scenario adds.
    assert _activity(projection, GEOTHERMAL) == pytest.approx([5.0, 6.0, 7.0])
    assert _activity(projection, GEOTHERMAL, "baseline") == pytest.approx(
        [5.0, 5.2, 5.4]
    )


def test_a_tiny_start_takes_the_company_sector_share_of_added_capacity():
    projection = _projection(0.01)

    # 5 + 10% x (51 - 1) and 5 + 10% x (101 - 1): not 255 and 505 MW, which is
    # more than the scenario gives the whole region.
    assert _activity(projection, CSP) == pytest.approx([5.0, 10.0, 15.0])
    assert _activity(projection, CSP, "baseline") == pytest.approx([5.0, 5.2, 5.4])


def test_the_sector_rule_gives_a_finite_company_trajectory():
    """Carried one stage on, to the capacity path the company is held to."""

    def target_path(threshold: float | None) -> np.ndarray:
        trajectories = compute_baseline_and_target_trajectories(_projection(threshold))
        rows = trajectories[
            trajectories["company_id"].eq("C1")
            & trajectories["technology"].eq(GEOTHERMAL)
        ].sort_values("year")
        return rows["company_trajectory_target"].to_numpy()

    assert not np.isfinite(target_path(None)).all()
    assert target_path(0.01) == pytest.approx([5.0, 6.0, 7.0])


# ── what the threshold leaves alone, and what it reaches ──────────────────────


def test_technologies_above_the_threshold_keep_the_technology_share_rule():
    default, opted = _projection(None), _projection(0.01)

    for technology in (WIND, COAL):  # 20% of the sector at the start; decreasing
        for scenario_type in ("target", "baseline"):
            assert _activity(opted, technology, scenario_type) == pytest.approx(
                _activity(default, technology, scenario_type)
            )


def test_threshold_zero_switches_exact_zero_starts_only():
    projection = _projection(0.0)

    assert _activity(projection, GEOTHERMAL) == pytest.approx([5.0, 6.0, 7.0])
    assert _activity(projection, CSP) == pytest.approx([5.0, 255.0, 505.0])


def test_threshold_one_switches_every_increasing_technology():
    default, projection = _projection(None), _projection(1.0)

    # Wind: 10 + 10% x (300 - 200) and 10 + 10% x (400 - 200).
    assert _activity(projection, WIND) == pytest.approx([10.0, 20.0, 30.0])
    # A decreasing technology never takes the sector rule.
    assert _activity(projection, COAL) == pytest.approx(_activity(default, COAL))


def test_a_technology_near_zero_in_one_scenario_switches_in_both():
    """Both pathways must be built by one rule, or the rule itself shows up in
    the shock-minus-baseline difference."""
    lopsided = {
        "target": PATHWAYS["target"],
        # CSP starts at 50 of 1049 MW here (4.8%): above the threshold alone.
        "baseline": {**PATHWAYS["baseline"], CSP: [50.0, 60.0, 70.0]},
    }

    projection = _projection(0.01, pathways=lopsided)

    assert _activity(projection, CSP) == pytest.approx([5.0, 10.0, 15.0])
    assert _activity(projection, CSP, "baseline") == pytest.approx(
        [5.0, 5.0 + 100.0 * 10.0 / 1049.0, 5.0 + 100.0 * 20.0 / 1049.0]
    )


# ── edges ─────────────────────────────────────────────────────────────────────


def test_aggregate_parent_technologies_are_not_counted_twice_in_the_sector():
    pd.testing.assert_frame_equal(
        _projection(0.01, include_parent=True),
        _projection(0.01, include_parent=False),
    )


def test_a_company_without_the_technology_still_gets_no_build_out():
    projection = _projection(1.0)

    assert set(projection.loc[projection["company_id"].eq("C2"), "technology"]) == {
        COAL
    }


def test_the_inputs_are_not_modified():
    panel, pathways = _asset_panel(), _scenario_pathways()
    panel_before, pathways_before = panel.copy(), pathways.copy()

    prepare_company_projection_inputs(
        panel, pathways, sector_share_start_threshold=0.01
    )

    pd.testing.assert_frame_equal(panel, panel_before)
    pd.testing.assert_frame_equal(pathways, pathways_before)


def test_the_switch_is_wired_to_conf():
    from altr_model.pipelines.prepare_scenario_asset_and_company_inputs.pipeline import (
        PIPELINE_PARAMETERS,
    )

    assert "sector_share_start_threshold" in PIPELINE_PARAMETERS
