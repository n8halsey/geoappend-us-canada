#!/usr/bin/env python
"""Build the simplified boundary GeoJSONs used for geo assignment.

This script downloads nothing private. It consumes PUBLIC US Census
cartographic boundary shapefiles at --boundaries-dir and, optionally, a
county FIPS to Market crosswalk that you supply, and emits simplified GeoJSONs
to --output-dir, a local directory. --boundaries-dir is a local directory or
an s3:// URI read in place through boundary_store.py; without it the
configured boundary location is used (base_uri in geoappend.ini, overridden by
GEOAPPEND_BOUNDARIES_URI). No client data and no proprietary data are
involved.

Public source files expected at --boundaries-dir:
  cb_2024_us_state_500k/      US states (Census cartographic boundary)
  cb_2024_us_county_500k/     US counties (Census cartographic boundary)
  cb_2020_us_zcta520_500k/    US zip code tabulation areas (zip)
  cb_2024_us_place_500k/      US places (city; optional, without it city is blank)
  cb_2021_us_county_500k/     US counties, 2021 vintage, used only for the
                              Market dissolve (see the note below)
  county_market_crosswalk.csv your county FIPS to Market crosswalk (optional;
                              or pass --market-crosswalk <path>). Without one,
                              markets.geojson is not written.

Each of those folders holds the unzipped Census download of the same name
(for example cb_2024_us_state_500k/cb_2024_us_state_500k.shp). When
--boundaries-dir is a local directory, the state, county, zip and place
folders are also copied into --output-dir, because the geopandas backend of
geo_enricher.py reads those shapefiles from the boundary location. When it is
an s3:// URI nothing is copied: the outputs belong beside the shapefiles at
that location.

Outputs (each under ~3 MB, properties: code, name):
  states.geojson    US states (cb_2024_us_state_500k)
  counties.geojson  US counties (cb_2024_us_county_500k)
  markets.geojson   Markets = county polygons dissolved by Market code
                    (county FIPS to Market crosswalk; Markets are whole
                    counties). Written only when a crosswalk is supplied. The
                    dissolve uses --market-county-shp (default the 2021
                    vintage, whose Connecticut county FIPS are the historic
                    counties; the 2024 file replaced them with planning
                    regions, which a crosswalk keyed on the historic counties
                    does not list).

With --canada-source-dir (a local directory or an s3:// URI) it also writes
the Canada layers and ca_provinces.geojson (build_canada_boundaries.py) into
the same output directory, so the US and Canada files load from one boundary
location.

Usage:
  python build_boundaries.py --output-dir .../datasets/boundaries \
      [--boundaries-dir .../raw/boundaries or s3://bucket/prefix] \
      [--tolerance 0.01] [--canada-source-dir .../raw/statcan_2021]
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys

import boundary_store as store
from geolib import load_boundaries, load_crosswalk

MAX_BYTES = 3 * 1024 * 1024

# Census shapefile folders the geopandas backend reads from the boundaries
# directory (geolib.load_boundaries). The place folder is optional.
SHAPEFILE_DIRS = ("cb_2024_us_state_500k", "cb_2024_us_county_500k",
                  "cb_2020_us_zcta520_500k", "cb_2024_us_place_500k")


def copy_shapefiles(src_dir: str, out_dir: str) -> None:
    """Copy the Census shapefile folders into out_dir so that one boundaries
    directory holds everything the enricher reads. Does nothing when the two
    directories are the same or when src_dir is an s3:// URI (the outputs
    are then meant to be published beside the shapefiles there)."""
    if store.is_s3(src_dir):
        print("  NOTE: the source is an s3:// location, so its shapefile "
              "folders were not copied into --output-dir.")
        return
    if os.path.realpath(src_dir) == os.path.realpath(out_dir):
        return
    for name in SHAPEFILE_DIRS:
        src = os.path.join(src_dir, name)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(out_dir, name), dirs_exist_ok=True)
            print(f"  {name}/: copied")


def write_simplified(gdf, path: str, tolerance: float) -> None:
    gdf = gdf.to_crs("EPSG:4326")
    tol = tolerance
    for _ in range(6):
        out = gdf.copy()
        out["geometry"] = out.geometry.simplify(tol, preserve_topology=True)
        out.to_file(path, driver="GeoJSON", COORDINATE_PRECISION=4)
        size = os.path.getsize(path)
        if size <= MAX_BYTES:
            print(f"  {os.path.basename(path)}: {size / 1e6:.2f} MB (tol={tol})")
            return
        tol *= 2
    raise RuntimeError(f"{path} still over {MAX_BYTES} bytes at tol={tol}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--boundaries-dir", default=None,
                    help="source boundary location, a local directory or an "
                         "s3:// URI (default: GEOAPPEND_BOUNDARIES_URI, else "
                         "base_uri in geoappend.ini)")
    ap.add_argument("--output-dir", required=True,
                    help="local directory the GeoJSONs are written to")
    ap.add_argument("--tolerance", type=float, default=0.01,
                    help="initial simplify tolerance in degrees")
    ap.add_argument("--market-crosswalk", default=None, metavar="PATH",
                    help="county to Market crosswalk CSV (columns fips, "
                         "market_code, market_name); default "
                         "county_market_crosswalk.csv at --boundaries-dir")
    ap.add_argument("--market-county-shp", default="cb_2021_us_county_500k",
                    help="county shapefile (dir name under boundaries-dir) "
                         "used ONLY for the Market dissolve")
    ap.add_argument("--canada-source-dir", default=None,
                    help="optional local directory or s3:// URI of Statistics "
                         "Canada 2021 cartographic boundary shapefiles; when "
                         "given, the "
                         "Canada layers and ca_provinces.geojson are written "
                         "to --output-dir as well (see build_canada_boundaries.py)")
    args = ap.parse_args(argv)
    if store.is_s3(args.output_dir):
        ap.error("--output-dir must be a local directory; outputs are never "
                 "written to S3")
    try:
        args.boundaries_dir = store.require(store.resolve_base(args.boundaries_dir))
    except (ValueError, FileNotFoundError) as err:
        ap.error(str(err))
    os.makedirs(args.output_dir, exist_ok=True)

    b = load_boundaries(args.boundaries_dir, include_places=False)
    crosswalk = load_crosswalk(args.boundaries_dir,
                               crosswalk_path=args.market_crosswalk)

    states = b["states"].rename(columns={"STUSPS": "code", "NAME": "name"})
    write_simplified(states[["code", "name", "geometry"]],
                     os.path.join(args.output_dir, "states.geojson"), args.tolerance)

    counties = b["counties"].copy()
    state_abbr = dict(zip(b["states"]["STATEFP"], b["states"]["STUSPS"]))
    counties["code"] = counties["GEOID"]
    counties["name"] = counties.apply(
        lambda r: f"{r['NAME']}, {state_abbr.get(r['STATEFP'], r['STATEFP'])}", axis=1)
    write_simplified(counties[["code", "name", "geometry"]],
                     os.path.join(args.output_dir, "counties.geojson"), args.tolerance)

    if not crosswalk:
        print("  NOTE: no county to Market crosswalk was supplied, so "
              "markets.geojson was not written. Put county_market_crosswalk.csv "
              "at --boundaries-dir or pass --market-crosswalk <path>.")
    else:
        market_counties_path = store.join(
            args.boundaries_dir, args.market_county_shp,
            args.market_county_shp + ".shp")
        market_counties = store.read_file(market_counties_path)
        cw = market_counties[["GEOID", "geometry"]].copy()
        cw["code"] = cw["GEOID"].map(lambda f: crosswalk.get(f, {}).get("market_code"))
        cw["name"] = cw["GEOID"].map(lambda f: crosswalk.get(f, {}).get("market_name"))
        unmapped = cw[cw["code"].isna()]
        if len(unmapped):
            print(f"  NOTE: {len(unmapped)} counties have no Market in crosswalk "
                  f"(excluded from markets.geojson): {sorted(unmapped['GEOID'])[:20]} ...")
        markets = (cw.dropna(subset=["code"])[["code", "name", "geometry"]]
                   .dissolve(by="code", aggfunc={"name": "first"}).reset_index())
        write_simplified(markets[["code", "name", "geometry"]],
                         os.path.join(args.output_dir, "markets.geojson"),
                         args.tolerance)

    copy_shapefiles(args.boundaries_dir, args.output_dir)

    if args.canada_source_dir:
        import build_canada_boundaries
        build_canada_boundaries.build(args.canada_source_dir, args.output_dir,
                                      tolerance=args.tolerance)
    return 0


if __name__ == "__main__":
    sys.exit(main())
