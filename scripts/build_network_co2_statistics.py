# -*- coding: utf-8 -*-
# SPDX-FileCopyrightText: PyPSA-Earth and PyPSA-Eur Authors
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Calculate annual direct CO2 emissions from solved PyPSA networks."""

import argparse
import logging
from pathlib import Path

import numpy as np
import pandas as pd
import pypsa

logger = logging.getLogger(__name__)

ELECTRICITY_SECTOR = "power_and_heat_generation"
ATMOSPHERE_BUS = "co2 atmosphere"
TONNES_TO_MEGATONNES = 1e-6

DETAIL_COLUMNS = [
    "region",
    "sector",
    "subsector",
    "carrier",
    "component",
    "asset",
    "model_year",
    "generation_mwh",
    "input_mwh",
    "network_emissions",
    "emissions_source",
]

GROUP_COLUMNS = [
    "region",
    "sector",
    "subsector",
    "carrier",
    "component",
    "model_year",
    "emissions_source",
]

SUMMARY_COLUMNS = GROUP_COLUMNS + [
    "generation_mwh",
    "input_mwh",
    "network_emissions",
]


def snapshot_weights(n, kind="generators"):
    """Return finite nonnegative weights for the selected accounting basis."""
    weights = n.snapshot_weightings[kind].reindex(n.snapshots)

    if not np.isfinite(weights).all() or (weights < 0).any():
        raise ValueError(f"Invalid {kind} snapshot weights.")

    return weights


def solved_dispatch(n, component, attribute, names):
    """Read solved dispatch, rejecting incomplete or nonfinite results."""
    time_series = getattr(n, f"{component.lower()}s_t")
    table = time_series[attribute].reindex(index=n.snapshots, columns=names)
    if not np.isfinite(table).all().all():
        raise ValueError(f"Missing or invalid {component} {attribute} dispatch.")
    return table


def link_bus_columns(links):
    """Return all Link ports, including the input port."""
    return sorted(
        (
            column
            for column in links.columns
            if column.startswith("bus") and column[3:].isdigit()
        ),
        key=lambda column: int(column[3:]),
    )


def network_country(n):
    """Return the unique network country, or an empty string."""
    if "country" not in n.buses.columns:
        return ""

    countries = n.buses.country.fillna("").astype(str).str.strip().str.upper()

    countries = countries[countries.ne("")].unique()

    return countries[0] if len(countries) == 1 else ""


def component_regions(n, components, component_type):
    """Assign countries using component metadata and physical buses."""
    regions = pd.Series("", index=components.index, dtype=str)

    if "country" in components.columns:
        regions = components.country.fillna("").astype(str).str.strip().str.upper()

    if "country" in n.buses.columns:
        if component_type == "Link":
            columns = link_bus_columns(components)
        else:
            columns = ["bus"] if "bus" in components.columns else []

        for name in regions.index[regions.eq("")]:
            countries = set()
            for column in columns:
                bus = components.at[name, column]
                if bus == ATMOSPHERE_BUS or bus not in n.buses.index:
                    continue
                country = n.buses.at[bus, "country"]
                if pd.notna(country) and str(country).strip():
                    countries.add(str(country).strip().upper())
            if len(countries) == 1:
                regions.at[name] = countries.pop()

    fallback = network_country(n)

    if fallback:
        regions = regions.replace("", fallback)

    return regions


def metadata_column(components, column):
    """Return a normalized metadata column without inferring missing sectors."""
    if column not in components.columns:
        return pd.Series("", index=components.index, dtype=str)

    return components[column].fillna("").astype(str).str.strip()


def create_detail(
    n,
    components,
    component_type,
    emissions,
    model_year,
    generation=None,
    input_energy=None,
    emissions_source="",
):
    """Convert component emissions into a common asset-level table."""
    index = components.index

    detail = pd.DataFrame(index=index)

    detail["region"] = component_regions(n, components, component_type)

    if component_type == "Generator" and ATMOSPHERE_BUS not in n.buses.index:
        detail["sector"] = ELECTRICITY_SECTOR
    else:
        detail["sector"] = metadata_column(components, "sector")

    detail["subsector"] = metadata_column(components, "subsector")
    detail["carrier"] = components.carrier.fillna("")
    detail["component"] = component_type
    detail["asset"] = index
    detail["model_year"] = int(model_year)

    detail["generation_mwh"] = (
        generation.reindex(index) if generation is not None else float("nan")
    )

    detail["input_mwh"] = (
        input_energy.reindex(index) if input_energy is not None else float("nan")
    )

    detail["network_emissions"] = emissions.reindex(index) * TONNES_TO_MEGATONNES

    detail["emissions_source"] = emissions_source

    return detail[DETAIL_COLUMNS].reset_index(drop=True)


def generator_emissions(n, model_year, weights):
    """Calculate fuel emissions using solved dispatch and dynamic efficiency."""
    generators = n.generators.loc[n.generators.bus.ne(ATMOSPHERE_BUS)]
    if generators.empty:
        return pd.DataFrame(columns=DETAIL_COLUMNS)

    if "co2_emissions" not in n.carriers.columns:
        logger.warning("Generator CO2 emission factors are unavailable.")
        return pd.DataFrame(columns=DETAIL_COLUMNS)

    factors = generators.carrier.map(n.carriers.co2_emissions)
    if factors.isna().all():
        logger.warning("Generator CO2 emission factors are unavailable.")
        return pd.DataFrame(columns=DETAIL_COLUMNS)
    if not np.isfinite(factors).all():
        missing = sorted(generators.loc[~np.isfinite(factors), "carrier"].unique())
        raise ValueError(
            f"Missing or invalid generator CO2 emission factors: {missing}"
        )

    dispatch = solved_dispatch(n, "Generator", "p", generators.index)
    generation = dispatch.mul(weights, axis=0).sum(axis=0)
    emissions = pd.Series(0.0, index=generators.index)
    emitting = factors.index[factors.ne(0)]

    if len(emitting):
        efficiency = n.get_switchable_as_dense("Generator", "efficiency", inds=emitting)
        if not np.isfinite(efficiency).all().all() or efficiency.le(0).any().any():
            raise ValueError("Invalid efficiencies for emitting generators.")
        emissions.loc[emitting] = (
            dispatch.loc[:, emitting]
            .div(efficiency)
            .mul(weights, axis=0)
            .sum(axis=0)
            .mul(factors.loc[emitting])
        )

    return create_detail(
        n,
        generators,
        "Generator",
        emissions,
        model_year,
        generation=generation,
        emissions_source="generator_carrier_factor",
    )


def link_emissions(n, model_year, weights):
    """Integrate signed solved atmospheric flows across every Link port."""
    emissions = pd.Series(dtype=float)

    for column in link_bus_columns(n.links):
        names = n.links.index[n.links[column].eq(ATMOSPHERE_BUS)]
        if names.empty:
            continue
        dispatch = solved_dispatch(n, "Link", f"p{column[3:]}", names)
        emissions = emissions.add(
            -dispatch.mul(weights, axis=0).sum(axis=0), fill_value=0.0
        )

    if emissions.empty:
        return pd.DataFrame(columns=DETAIL_COLUMNS)

    links = n.links.loc[emissions.index]
    # Port zero is not an energy input when it is an atmospheric CO2 port.
    energy_inputs = links.index[links.bus0.ne(ATMOSPHERE_BUS)]
    input_energy = (
        solved_dispatch(n, "Link", "p0", energy_inputs).mul(weights, axis=0).sum(axis=0)
    )

    return create_detail(
        n,
        links,
        "Link",
        emissions,
        model_year,
        input_energy=input_energy,
        emissions_source="link_atmosphere",
    )


def atmospheric_one_port_emissions(n, model_year, weights, component):
    """Integrate actual atmospheric injections, including component signs."""
    components = getattr(n, f"{component.lower()}s")
    selected = components.loc[components.bus.eq(ATMOSPHERE_BUS)]
    if selected.empty:
        return pd.DataFrame(columns=DETAIL_COLUMNS)

    dispatch = solved_dispatch(n, component, "p", selected.index)
    signs = selected.sign
    if not np.isfinite(signs).all():
        raise ValueError(f"Invalid atmospheric {component} signs.")
    emissions = dispatch.mul(signs).mul(weights, axis=0).sum(axis=0)

    return create_detail(
        n,
        selected,
        component,
        emissions,
        model_year,
        emissions_source=f"{component.lower()}_atmosphere",
    )


def load_emissions(n, model_year, weights):
    """Calculate atmospheric Load emissions from solved dispatch and signs."""
    return atmospheric_one_port_emissions(n, model_year, weights, "Load")


def build_statistics(n, model_year):
    """Build asset-level and aggregated CO2 statistics."""
    weights = snapshot_weights(n, "generators")
    frames = [generator_emissions(n, model_year, weights)]

    if ATMOSPHERE_BUS in n.buses.index:
        atmospheric_weights = snapshot_weights(n, "stores")
        frames.extend(
            [
                link_emissions(n, model_year, atmospheric_weights),
                load_emissions(n, model_year, atmospheric_weights),
                atmospheric_one_port_emissions(
                    n, model_year, atmospheric_weights, "Generator"
                ),
            ]
        )

    detail = pd.concat(frames, ignore_index=True)

    summary = (
        detail.groupby(GROUP_COLUMNS, dropna=False)[
            ["generation_mwh", "input_mwh", "network_emissions"]
        ]
        .sum(min_count=1)
        .reset_index()
    )

    missing_region = detail.region.eq("") & detail.network_emissions.abs().gt(1e-9)

    if missing_region.any():
        logger.warning(
            "%s emitting components have no country assignment.",
            missing_region.sum(),
        )

    missing_sector = detail.sector.eq("") & detail.network_emissions.abs().gt(1e-9)

    if missing_sector.any():
        logger.warning(
            "%s emitting components have no sector assignment. "
            "Sectoral validation is not complete.",
            missing_sector.sum(),
        )

    return detail[DETAIL_COLUMNS], summary[SUMMARY_COLUMNS]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--network", required=True)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--detail-output")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    n = pypsa.Network(args.network)
    detail, summary = build_statistics(n, args.year)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    summary.to_csv(output, index=False)

    if args.detail_output:
        detail_output = Path(args.detail_output)
        detail_output.parent.mkdir(parents=True, exist_ok=True)
        detail.to_csv(detail_output, index=False)

    totals = summary.groupby("region")["network_emissions"].sum()

    logger.info(
        "Annual CO2 emissions by region [MtCO2]:\n%s",
        totals.to_string(),
    )


if __name__ == "__main__":
    main()
