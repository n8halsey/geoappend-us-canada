#!/usr/bin/env python
"""Build the Canada boundary layers geoappend loads, from Statistics Canada.

Consumes the PUBLIC Statistics Canada 2021 Census cartographic boundary
shapefiles (Statistics Canada Open Licence) from --source-dir, an s3:// URI or
a local directory (the files sit directly under it, or one level down, for
example the unzipped download folders), read in place through
boundary_store.py. It writes the files geo_enricher.py reads from its boundary
location, alongside the US files, to --output-dir, a local directory the
caller names:

  <output-dir>/lpr_000b21a_e/lpr_000b21a_e.shp   provinces and territories
                                                 (PRUID, PRENAME, PRFNAME)
  <output-dir>/lcd_000b21a_e/lcd_000b21a_e.shp   census divisions
                                                 (CDUID, CDNAME, CDTYPE, PRUID)
  <output-dir>/lcsd000b21a_e/lcsd000b21a_e.shp   census subdivisions
                                                 (CSDUID, CSDNAME, CSDTYPE, PRUID)
  <output-dir>/lfsa000b21a_e/lfsa000b21a_e.shp   forward sortation areas
                                                 (CFSAUID, PRUID)
  <output-dir>/lcma000b21a_e/lcma000b21a_e.shp   census metropolitan areas and
                                                 census agglomerations (CMAUID,
                                                 CMAPUID, CMANAME, CMATYPE, PRUID)
  <output-dir>/ca_provinces.geojson              simplified provinces for the
                                                 pure-Python fallback (code,
                                                 uid, name), under 3 MB

Source files expected (the 2021 cartographic boundary file names):
  lcd_000b21a_e.shp, lcsd000b21a_e.shp, lfsa000b21a_e.shp, lcma000b21a_e.shp,
  and optionally lpr_000b21a_e.shp. When the province file is absent, the
  province layer is the census divisions dissolved by PRUID (census divisions
  tile every province and territory exactly), and the names come from the
  fixed table geolib.CA_PROVINCES.

Every invalid source geometry (the 2021 files carry a few self intersecting
rings) is repaired as it is read, with geolib.repair_geometries (shapely
make_valid, polygonal parts kept), and the build fails if any layer still has
an invalid geometry afterwards; valid features are left unchanged.

Geometry stays in the source CRS (Statistics Canada Lambert, EPSG:3347) at
full resolution unless --simplify-m is given.

Usage:
  python build_canada_boundaries.py \
      --source-dir <statcan-download-dir or s3://bucket/prefix> \
      --output-dir <local output dir> [--simplify-m 0] [--tolerance 0.01]
"""

from __future__ import annotations

import argparse
import os
import sys

import boundary_store as store
import geolib

SOURCE_NAMES = list(geolib.CA_LAYERS)


def find_source(source_dir: str, name: str) -> str | None:
    """<source_dir>/<name>.shp, or <source_dir>/<any>/<name>.shp. source_dir
    is an s3:// URI or a local directory."""
    direct = store.join(source_dir, name + ".shp")
    if store.exists(direct):
        return direct
    for sub in store.listdir(source_dir):
        p = store.join(source_dir, sub, name + ".shp")
        if store.exists(p):
            return p
    return None


def _read_layer(path: str, name: str):
    fields, _uid = geolib.CA_LAYERS[name]
    # A one off read of a large source layer: streamed, not kept in memory.
    gdf = store.read_file(path, cache=False)
    missing = [f for f in fields if f not in gdf.columns]
    if missing:
        raise ValueError(f"{path} lacks the Statistics Canada fields {missing}; "
                         f"it carries {list(gdf.columns)}")
    if len(gdf) == 0:
        raise ValueError(f"{path} has no features")
    gdf = gdf[list(fields) + ["geometry"]].copy()
    gdf["geometry"], repaired = geolib.repair_geometries(gdf.geometry)
    still = int((~gdf.geometry.is_valid).sum())
    if still:
        raise ValueError(f"{path}: {still} geometries still invalid after repair")
    print(f"  {name}: {repaired} invalid geometries repaired (make_valid)")
    return gdf


def _provinces_from_cds(cd):
    """Province layer made of the census division polygons themselves, each
    carrying its PRUID and the province names. Census divisions tile every
    province and territory exactly, so a point's province match against this
    layer is identical to a match against dissolved provinces (several rows
    per PRUID; the enricher keeps one match per point), and no full
    resolution dissolve of the whole coastline is needed."""
    prov = cd[["PRUID", "geometry"]].copy()
    prov["PRENAME"] = prov["PRUID"].map(lambda u: geolib.CA_PROVINCES[u][1])
    prov["PRFNAME"] = prov["PRUID"].map(lambda u: geolib.CA_PROVINCES[u][2])
    return prov[["PRUID", "PRENAME", "PRFNAME", "geometry"]]


def _fallback_provinces(prov, pre_simplify_m: float = 1000.0):
    """One simplified polygon per PRUID for ca_provinces.geojson: simplified
    in the native metre CRS first, then dissolved, so the dissolve is cheap."""
    g = prov[["PRUID", "geometry"]].copy()
    # preserve_topology=False: the topology preserving simplifier takes many
    # minutes on full resolution coastlines; buffer(0) repairs the result.
    g["geometry"] = g.geometry.simplify(pre_simplify_m, preserve_topology=False)
    g["geometry"] = g.geometry.buffer(0)
    g = g[~g.geometry.is_empty]
    return g.dissolve(by="PRUID").reset_index()


def _write_layer(gdf, output_dir: str, name: str, simplify_m: float) -> str:
    out = gdf.copy()
    if simplify_m:
        # preserve_topology=False (see _fallback_provinces); repair_geometries
        # repairs what the simplifier breaks, keeping polygons only.
        out["geometry"], _n = geolib.repair_geometries(out.geometry.simplify(
            simplify_m, preserve_topology=False))
    d = os.path.join(output_dir, name)
    os.makedirs(d, exist_ok=True)
    path = geolib.canada_layer_path(output_dir, name)
    out.to_file(path, driver="ESRI Shapefile", encoding="UTF-8")
    print(f"  {name}: {len(out)} features -> {path}")
    return path


def build(source_dir: str, output_dir: str, simplify_m: float = 0.0,
          tolerance: float = 0.01) -> None:
    from build_boundaries import write_simplified

    if store.is_s3(output_dir):
        raise ValueError("output_dir must be a local directory; outputs are "
                         "never written to S3")
    os.makedirs(output_dir, exist_ok=True)
    paths = {n: find_source(source_dir, n) for n in SOURCE_NAMES}
    required = [n for n in SOURCE_NAMES if n != "lpr_000b21a_e"]
    absent = [n for n in required if not paths[n]]
    if absent:
        raise FileNotFoundError(
            f"Statistics Canada source layers not found under {source_dir}: "
            f"{[n + '.shp' for n in absent]}")

    layers = {n: _read_layer(paths[n], n) for n in required}

    cd = layers["lcd_000b21a_e"]
    found = set(cd["PRUID"].astype(str))
    if found != set(geolib.CA_PROVINCES):
        raise ValueError(
            f"census divisions cover PRUID {sorted(found)}, expected all 13 "
            f"{sorted(geolib.CA_PROVINCES)}: the source is incomplete")

    if paths["lpr_000b21a_e"]:
        prov = _read_layer(paths["lpr_000b21a_e"], "lpr_000b21a_e")
    else:
        print("  lpr_000b21a_e.shp not in the source: the province layer is "
              "built from the census divisions (PRUID)")
        prov = _provinces_from_cds(cd)
    if set(prov["PRUID"].astype(str)) != set(geolib.CA_PROVINCES):
        raise ValueError(f"province layer has PRUID {sorted(prov['PRUID'])}, "
                         f"expected all 13")
    layers["lpr_000b21a_e"] = prov

    for name in SOURCE_NAMES:
        _write_layer(layers[name], output_dir, name, simplify_m)

    fallback = _fallback_provinces(prov)
    fallback["uid"] = fallback["PRUID"].astype(str)
    fallback["code"] = fallback["uid"].map(lambda u: geolib.CA_PROVINCES[u][0])
    fallback["name"] = fallback["uid"].map(lambda u: geolib.CA_PROVINCES[u][1])
    write_simplified(fallback[["code", "uid", "name", "geometry"]],
                     os.path.join(output_dir, geolib.CA_PROVINCES_FILE),
                     tolerance)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-dir", required=True,
                    help="s3:// URI or local directory holding the Statistics "
                         "Canada 2021 cartographic boundary shapefiles")
    ap.add_argument("--output-dir", required=True,
                    help="local directory the built layers are written to")
    ap.add_argument("--simplify-m", type=float, default=0.0,
                    help="optional simplify tolerance in metres for the five "
                         "layers (default 0, full resolution)")
    ap.add_argument("--tolerance", type=float, default=0.01,
                    help="initial simplify tolerance in degrees for "
                         "ca_provinces.geojson (doubled until under 3 MB)")
    args = ap.parse_args(argv)
    build(args.source_dir, args.output_dir, args.simplify_m, args.tolerance)
    return 0


if __name__ == "__main__":
    sys.exit(main())
