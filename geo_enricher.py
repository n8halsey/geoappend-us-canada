#!/usr/bin/env python
"""Standalone coordinate geo-attributes enricher.

Reads a coordinate bearing file (CSV or JSON), assigns full US geographic
attributes to every record by point in polygon, and writes the ORIGINAL
records back out with the geographic columns appended at the end, in the same
format as the input.

TRUST PRINCIPLE: any geographic columns present in the input (city, state, zip,
market, county, address, and similar) are IGNORED for assignment. Geography is
derived only from a trusted id, an optional name, and lat/lon, against verified
public boundaries. The enricher reports which input geographic columns it
ignored.

Assignment fields appended to every record of a file with no Canadian point:
  country, state, state_fips, market_code, market_name,
  county_fips, county_name, zip, city, _geo_source

Canada columns, appended after those (null unless country is CA):
  ca_province_code, ca_province_uid, ca_province_name, ca_cd_uid, ca_cd_name,
  ca_cd_type, ca_csd_uid, ca_csd_name, ca_csd_type, ca_fsa, ca_cma_code,
  ca_cma_name, ca_cma_type, ca_cma_provinces, ca_cma_primary_province

Which columns a file carries depends on the countries its points fall in
(output_fields): shared columns (country, market_code, market_name, _geo_source)
are always written; the six US only columns (state, state_fips, county_fips,
county_name, zip, city) are written unless every resolved point is Canadian;
the fifteen ca_ columns are written only when at least one point is Canadian.
So a file of US points (or points in neither country) gets exactly the ten
columns it always did, a Canada only file gets the four shared columns and
the fifteen ca_ columns, and a mixed file gets all twenty five, each row
holding its own country's values and blanks in the other country's columns.

The US is tested first and unchanged, so every US row is byte identical to
the output before Canada support. A point the US does not claim is tested
against the Statistics Canada 2021 boundaries: inside Canada it gets
country="CA", its province, census division, census subdivision, forward
sortation area and, inside a census metropolitan area (CMA) or census
agglomeration (CA), that CMA or CA as its Market (market_code = CMAUID, market_name =
the Market name from reference/canada_market_reference.csv, one name per
Market with no province part suffix; null outside every CMA and CA). The same
reference fills ca_cma_provinces (every province the Market covers, "ON, QC",
primary first) and ca_cma_primary_province. A Canadian Market code can equal a
US Market code (602 is Winnipeg in Canada), so a Market is keyed by country and
code together. Points in neither country (including open water, since both
agencies' cartographic files are clipped to the shoreline) get
country="OUTSIDE_US" and the remaining geographic fields null. Rows with
missing or invalid lat/lon are passed through unchanged with null geography
and a warning, never a crash.

US Market columns come from a county to Market crosswalk that you supply
(county_market_crosswalk.csv at the boundary location, or the
--market-crosswalk option; see docs/county-to-market-crosswalk.md). With no
crosswalk, US rows get every other column, market_code and market_name stay
blank, and one warning says so.

Canada needs geopandas for its full detail. Without it (or without the five
Statistics Canada layers) a Canadian point still gets country CA and its
province from the simplified ca_provinces.geojson, the finer Canada columns
stay blank, and one warning states how many rows that affected.

Two assignment backends, selected automatically:
  * geopandas vectorized spatial join when geopandas / shapely are installed
    and the boundary location holds the Census shapefiles. This is the full
    fidelity path and scales to 100k+ rows.
  * a pure-Python ray cast fallback against the simplified GeoJSONs
    (states.geojson, counties.geojson) plus the county to Market crosswalk the
    user supplies when geopandas is absent. The fallback resolves country, state,
    state_fips, county, and Market. zip and city require the zcta and place
    geometries that only the shapefile path loads, so they stay null in the
    fallback.

The boundary location is base_uri in geoappend.ini (a local folder or an
s3:// URI, read through boundary_store.py), overridden by
GEOAPPEND_BOUNDARIES_URI and by --boundaries-dir, which takes a local folder
or an s3:// URI.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys

import boundary_store as store
import geolib

# The geographic columns appended to every record, in order.
GEO_FIELDS = [
    "country", "state", "state_fips", "market_code", "market_name",
    "county_fips", "county_name", "zip", "city", "_geo_source",
]

# The Canada columns, appended after GEO_FIELDS on every record from every
# backend so the schema is stable; null on every row whose country is not CA.
CA_FIELDS = [
    "ca_province_code", "ca_province_uid", "ca_province_name",
    "ca_cd_uid", "ca_cd_name", "ca_cd_type",
    "ca_csd_uid", "ca_csd_name", "ca_csd_type",
    "ca_fsa",
    "ca_cma_code", "ca_cma_name", "ca_cma_type",
    # From reference/canada_market_reference.csv: every province the Market
    # covers ("ON, QC", primary first) and its primary province.
    "ca_cma_provinces", "ca_cma_primary_province",
]

ALL_FIELDS = GEO_FIELDS + CA_FIELDS

# The country conditional output rule: of the ten GEO_FIELDS, the
# four SHARED_FIELDS are meaningful for a point in either country (the Market
# is a US Market or a Canadian Market, and country and _geo_source describe
# every row); the six US_ONLY_FIELDS are Census attributes with no Canadian
# counterpart. CA_FIELDS are Canada only.
SHARED_FIELDS = ["country", "market_code", "market_name", "_geo_source"]
US_ONLY_FIELDS = ["state", "state_fips", "county_fips", "county_name",
                  "zip", "city"]


def output_fields(countries) -> list[str]:
    """The geographic columns a file's output carries, from the set of
    countries its rows resolved to ("US", "CA", "OUTSIDE_US").

    * No CA row (US only, OUTSIDE_US only, or no resolvable row at all): the
      ten GEO_FIELDS, exactly the pre-Canada schema, no ca_ column.
    * CA rows and no US row: the four shared columns, then the fifteen
      CA_FIELDS; none of the six US only columns.
    * Both US and CA rows: GEO_FIELDS then CA_FIELDS (ALL_FIELDS); each row
      carries its own country's values and blanks in the other's columns.
    """
    has_ca = "CA" in countries
    has_us = "US" in countries
    if not has_ca:
        return list(GEO_FIELDS)
    if has_us:
        return list(ALL_FIELDS)
    return [k for k in GEO_FIELDS if k in SHARED_FIELDS] + list(CA_FIELDS)


def _has_geopandas() -> bool:
    try:
        import geopandas  # noqa: F401
        import shapely  # noqa: F401
        return True
    except Exception:
        return False


def _has_shapefiles(boundaries_dir: str) -> bool:
    p = store.join(boundaries_dir, "cb_2024_us_county_500k",
                   "cb_2024_us_county_500k.shp")
    return store.exists(p)


# ---------------------------------------------------------------------------
# I/O: CSV and JSON round trip.
# ---------------------------------------------------------------------------


def read_records(path: str) -> tuple[list[dict], list[str], str]:
    """Return (records, original_field_order, fmt) where fmt is 'csv' or 'json'.

    JSON inputs may be a top-level list of objects, or an object with a 'records'
    or 'data' list.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path) as f:
            doc = json.load(f)
        if isinstance(doc, dict):
            for key in ("records", "data", "rows"):
                if isinstance(doc.get(key), list):
                    doc = doc[key]
                    break
        if not isinstance(doc, list):
            raise ValueError("JSON input must be a list of objects, or an object "
                             "wrapping a 'records'/'data'/'rows' list")
        records = [dict(r) for r in doc]
        fields: list[str] = []
        for r in records:
            for k in r:
                if k not in fields:
                    fields.append(k)
        return records, fields, "json"
    # default to CSV
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        records = [dict(r) for r in reader]
    return records, fields, "csv"


def write_records(path: str, records: list[dict], field_order: list[str],
                  fmt: str) -> None:
    if fmt == "json":
        with open(path, "w") as f:
            json.dump(records, f, indent=2, default=str)
            f.write("\n")
        return
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=field_order, extrasaction="ignore")
        writer.writeheader()
        for r in records:
            writer.writerow({k: ("" if r.get(k) is None else r.get(k))
                             for k in field_order})


# ---------------------------------------------------------------------------
# Coordinate parsing.
# ---------------------------------------------------------------------------


def _parse_coord(value) -> float | None:
    if value is None:
        return None
    try:
        f = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def _empty_geo() -> dict:
    return {k: None for k in ALL_FIELDS}


# ---------------------------------------------------------------------------
# Canada.
# ---------------------------------------------------------------------------


def canada_status(boundaries_dir: str, use_geopandas: bool) -> str:
    """'present' when the geopandas backend runs and all five Statistics
    Canada layers are in boundaries_dir; 'province-only' when only the
    simplified ca_provinces.geojson can be used (pure-Python backend, or a
    missing layer); 'absent' when neither is available."""
    if use_geopandas and not geolib.missing_canada_layers(boundaries_dir):
        return "present"
    if store.exists(store.join(boundaries_dir, geolib.CA_PROVINCES_FILE)):
        return "province-only"
    return "absent"


def _clean(v):
    if v is None:
        return None
    try:
        if v != v:  # NaN
            return None
    except Exception:
        pass
    return str(v)


def _set_ca_province(geo: dict, code, uid, name) -> None:
    geo.update({k: None for k in GEO_FIELDS})
    geo["country"] = "CA"
    geo["_geo_source"] = "pip"
    geo["ca_province_code"] = code
    geo["ca_province_uid"] = uid
    geo["ca_province_name"] = name


def _assign_canada_provinces(out: dict, lonlat: dict, boundaries_dir: str) -> None:
    """Pure-Python Canada fallback: country CA and province only, for the
    points the US did not claim. No-op when ca_provinces.geojson is absent."""
    feats = geolib.load_ca_province_features(boundaries_dir)
    if not feats:
        return
    for idx, geo in out.items():
        if geo.get("country") != "OUTSIDE_US":
            continue
        hit = geolib.ca_province_for_point(lonlat[idx][0], lonlat[idx][1], feats)
        if hit:
            _set_ca_province(geo, *hit)


def _assign_canada_geopandas(out: dict, lonlat: dict, boundaries_dir: str) -> None:
    """Full Canada assignment (geopandas) for the points the US did not claim,
    against the five Statistics Canada 2021 layers. Each layer's duplicate
    matches on a shared edge collapse to the lowest unique id (_dedup_sjoin),
    the same rule the US layers use."""
    import geopandas as gpd
    from shapely.geometry import Point

    idxs = sorted(i for i, g in out.items() if g.get("country") == "OUTSIDE_US")
    # Only a point inside the extent of a Canada layer can match a Canada
    # feature, so the layers are not read at all when no point is (an ocean
    # point, a point in Mexico), and the rest never widen the bounding box.
    near = geolib.could_be_in_canada(boundaries_dir, [lonlat[i] for i in idxs])
    idxs = [i for i, keep in zip(idxs, near) if keep]
    if not idxs:
        return
    layers = geolib.load_canada_layers(boundaries_dir, [lonlat[i] for i in idxs])
    base = gpd.GeoDataFrame(
        {"idx": idxs}, geometry=[Point(*lonlat[i]) for i in idxs],
        crs="EPSG:4326")

    def join(name: str) -> dict:
        fields, uid = geolib.CA_LAYERS[name]
        layer = layers[name]
        if len(layer) == 0:
            return {}
        pts = base.to_crs(layer.crs) if layer.crs is not None else base
        j = gpd.sjoin(pts, layer, how="left", predicate="intersects")
        j = _dedup_sjoin(j, uid)
        res = {}
        for _, row in j.iterrows():
            if _clean(row[uid]) is None:
                continue
            res[int(row["idx"])] = {f: _clean(row[f]) for f in fields}
        return res

    prov = join("lpr_000b21a_e")
    if not prov:
        return
    cd, csd, fsa, cma = (join(n) for n in (
        "lcd_000b21a_e", "lcsd000b21a_e", "lfsa000b21a_e", "lcma000b21a_e"))
    markets = geolib.load_canada_market_reference(boundaries_dir)
    for idx, p in prov.items():
        geo = out[idx]
        uid = p["PRUID"]
        known = geolib.CA_PROVINCES.get(uid, (None, None, None))
        _set_ca_province(geo, known[0], uid, p.get("PRENAME") or known[1])
        c = cd.get(idx) or {}
        s = csd.get(idx) or {}
        f = fsa.get(idx) or {}
        m = cma.get(idx) or {}
        code = m.get("CMAUID")
        ref = markets.get(code.zfill(3)) if code else None
        # The Market name comes from the Canadian Market reference (one name
        # per Market, no part suffix); the layer name with its suffix removed
        # is only the fallback for a code the reference does not list.
        cma_name = (ref["name"] if ref
                    else geolib.ca_cma_display_name(m.get("CMANAME")))
        geo.update({
            "ca_cma_provinces": ref["provinces"] if ref else None,
            "ca_cma_primary_province": ref["primary"] if ref else None,
            "ca_cd_uid": c.get("CDUID"), "ca_cd_name": c.get("CDNAME"),
            "ca_cd_type": c.get("CDTYPE"),
            "ca_csd_uid": s.get("CSDUID"), "ca_csd_name": s.get("CSDNAME"),
            "ca_csd_type": s.get("CSDTYPE"),
            "ca_fsa": f.get("CFSAUID"),
            "ca_cma_code": m.get("CMAUID"), "ca_cma_name": cma_name,
            "ca_cma_type": m.get("CMATYPE"),
            # The Canadian Market is the CMA or CA; null outside every one.
            "market_code": m.get("CMAUID"), "market_name": cma_name,
        })


def _assign_canada(out: dict, points: list[dict], boundaries_dir: str,
                   use_geopandas: bool) -> None:
    lonlat = {p["idx"]: (p["lon"], p["lat"]) for p in points}
    status = canada_status(boundaries_dir, use_geopandas)
    if status == "present":
        _assign_canada_geopandas(out, lonlat, boundaries_dir)
    elif status == "province-only":
        _assign_canada_provinces(out, lonlat, boundaries_dir)


# ---------------------------------------------------------------------------
# geopandas vectorized backend.
# ---------------------------------------------------------------------------


def _dedup_sjoin(j, tiebreak_col: str):
    """Collapse a left gpd.sjoin's duplicate matches to exactly one row per
    point, deterministically.

    A point that lands exactly on a shared boundary edge (or, more rarely,
    in a sliver of overlap between two source polygons) intersects more than
    one polygon, so sjoin(..., how="left", predicate="intersects") returns
    more than one row for that point's index. The row order sjoin returns
    those matches in depends on the R-tree query plan, which is not
    guaranteed stable across geopandas/shapely versions, machines, or
    processes, so a bare `~j.index.duplicated(keep="first")` (the prior
    behavior here) picks a plan-order-dependent winner: non-deterministic in
    principle even though it usually reads as stable in one environment.

    This sorts by (point index, tiebreak_col) ascending, via two stable
    sorts applied in reverse key order, then keeps the first row per point
    index. The surviving match for a boundary point is therefore always the
    LOWEST tiebreak_col value among the candidates, deterministic and
    reproducible regardless of spatial-index internals. This is a documented
    design choice, not an attempt to pick the "true" polygon for an
    ambiguous boundary point.
    """
    j = j.sort_values(tiebreak_col, kind="stable")
    j = j.sort_index(kind="stable")
    return j[~j.index.duplicated(keep="first")]


def assign_geopandas(points: list[dict], boundaries_dir: str,
                     market_crosswalk: str | None = None) -> dict[int, dict]:
    """Vectorized spatial join. points is a list of {idx, lat, lon}. Returns
    {idx: geo_dict} for every point. Full fidelity (country, state, county,
    Market, zip, city)."""
    import geopandas as gpd
    import pandas as pd
    from shapely.geometry import Point

    boundaries = geolib.load_boundaries(boundaries_dir, include_places=True)
    crosswalk, subdivisions, _cw_path = geolib.load_market_data(
        boundaries_dir, market_crosswalk)
    lonlat = {p["idx"]: (p["lon"], p["lat"]) for p in points}

    gdf = gpd.GeoDataFrame(
        {"idx": [p["idx"] for p in points]},
        geometry=[Point(p["lon"], p["lat"]) for p in points],
        crs="EPSG:4326",
    ).to_crs(boundaries["counties"].crs)

    state_codes = dict(zip(boundaries["states"]["STATEFP"],
                           boundaries["states"]["STUSPS"]))
    state_names = dict(zip(boundaries["states"]["STATEFP"],
                           boundaries["states"]["NAME"]))

    j = gpd.sjoin(gdf, boundaries["counties"], how="left", predicate="intersects")
    j = _dedup_sjoin(j, "GEOID")
    j = j.rename(columns={"GEOID": "county_fips", "NAME": "county_name"})
    j = j.drop(columns=["index_right"])

    zj = gpd.sjoin(gdf, boundaries["zctas"], how="left", predicate="intersects")
    zj = _dedup_sjoin(zj, "ZCTA5CE20")
    j["zip"] = zj["ZCTA5CE20"]

    if "places" in boundaries:
        pj = gpd.sjoin(gdf, boundaries["places"], how="left", predicate="intersects")
        pj = _dedup_sjoin(pj, "NAME")
        j["city"] = pj["NAME"]
    else:
        j["city"] = None

    out: dict[int, dict] = {}
    for _, row in j.iterrows():
        idx = int(row["idx"])
        geo = _empty_geo()
        if pd.isna(row["county_fips"]):
            geo["country"] = "OUTSIDE_US"
            geo["_geo_source"] = "pip"
            out[idx] = geo
            continue
        fips = row["county_fips"]
        statefp = row["STATEFP"]
        market_code, market_name = geolib.resolve_market(
            fips, lonlat[idx][0], lonlat[idx][1], crosswalk, subdivisions)
        geo.update({
            "country": "US",
            "state": state_codes.get(statefp),
            "state_fips": statefp,
            "market_code": market_code,
            "market_name": market_name,
            "county_fips": fips,
            "county_name": row["county_name"],
            "zip": None if pd.isna(row["zip"]) else row["zip"],
            "city": None if pd.isna(row["city"]) else row["city"],
            "_geo_source": "pip",
        })
        out[idx] = geo
    # Canada only ever touches the points the US left OUTSIDE_US.
    _assign_canada(out, points, boundaries_dir, use_geopandas=True)
    return out


# ---------------------------------------------------------------------------
# Pure-Python ray cast backend (no geopandas).
# ---------------------------------------------------------------------------


def _load_geojson_features(path: str) -> list[tuple[str, str, dict]]:
    """[(code, name, geometry), ...] from a simplified boundary GeoJSON."""
    doc = store.load_json(path)
    feats = []
    for feat in doc.get("features", []):
        props = feat.get("properties") or {}
        feats.append((str(props.get("code", "")), props.get("name"),
                      feat.get("geometry") or {}))
    return feats


def assign_pure_python(points: list[dict], boundaries_dir: str,
                       market_crosswalk: str | None = None) -> dict[int, dict]:
    """Ray cast point in polygon against the simplified GeoJSONs plus the user
    supplied county to Market crosswalk. Resolves country, state, state_fips, county, and
    Market. zip and city stay null (their geometries are not in the simplified
    set). points is a list of {idx, lat, lon}."""
    states = _load_geojson_features(store.join(boundaries_dir, "states.geojson"))
    counties = _load_geojson_features(
        store.join(boundaries_dir, "counties.geojson"))
    crosswalk, subdivisions, _cw_path = geolib.load_market_data(
        boundaries_dir, market_crosswalk)

    out: dict[int, dict] = {}
    for p in points:
        lon, lat = p["lon"], p["lat"]
        geo = _empty_geo()
        geo["_geo_source"] = "pip"

        state_code = None
        for code, _name, geom in states:
            if geolib._point_in_geometry(lon, lat, geom):
                state_code = code
                break
        if not state_code:
            geo["country"] = "OUTSIDE_US"
            out[p["idx"]] = geo
            continue

        geo["country"] = "US"
        geo["state"] = state_code

        for code, name, geom in counties:
            # county codes are 5-digit GEOIDs (state FIPS + county FIPS)
            if geolib._point_in_geometry(lon, lat, geom):
                geo["county_fips"] = code
                geo["county_name"] = name
                geo["state_fips"] = code[:2] if len(code) >= 2 else None
                geo["market_code"], geo["market_name"] = geolib.resolve_market(
                    code, lon, lat, crosswalk, subdivisions)
                break
        out[p["idx"]] = geo
    # Canada fallback (country and province only) for points the US left
    # OUTSIDE_US.
    _assign_canada(out, points, boundaries_dir, use_geopandas=False)
    return out


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------


def enrich(input_path: str, boundaries_dir: str | None, output_path: str,
           force_pure_python: bool = False,
           market_crosswalk: str | None = None) -> dict:
    """Enrich input_path into output_path. boundaries_dir is the boundary
    location (a local directory or an s3:// URI); None means the configured
    default (boundary_store.default_base)."""
    boundaries_dir = store.require(store.resolve_base(boundaries_dir))
    records, field_order, fmt = read_records(input_path)
    if not records:
        raise ValueError(f"No records found in {input_path}")

    mapping = geolib.detect_columns(field_order, require_id=False)
    lat_col, lon_col = mapping["lat"], mapping["lon"]

    # Collect valid coordinate points; warn and pass through the rest.
    points = []
    skipped = 0
    for i, r in enumerate(records):
        lat = _parse_coord(r.get(lat_col))
        lon = _parse_coord(r.get(lon_col))
        if lat is None or lon is None:
            skipped += 1
            continue
        points.append({"idx": i, "lat": lat, "lon": lon})

    if skipped:
        print(f"  WARNING: {skipped} of {len(records)} rows have missing or "
              f"invalid lat/lon and were passed through with null geography.")

    use_gp = (not force_pure_python and _has_geopandas()
              and _has_shapefiles(boundaries_dir))
    backend = "geopandas" if use_gp else "pure-python"
    geo_by_idx = {}
    if points:
        if use_gp:
            geo_by_idx = assign_geopandas(points, boundaries_dir, market_crosswalk)
        else:
            geo_by_idx = assign_pure_python(points, boundaries_dir, market_crosswalk)

    # Which geographic columns this file carries depends on which countries its
    # points fell in (output_fields). A column the rule leaves out is never
    # written, and an input column that happens to share its name is left as
    # the input had it.
    countries = {g.get("country") for g in geo_by_idx.values()}
    geo_fields = output_fields(countries)
    if "CA" not in countries:
        column_set = "us"
    elif "US" in countries:
        column_set = "us+ca"
    else:
        column_set = "ca"

    # Append geo fields to every original record (order preserved).
    for i, r in enumerate(records):
        geo = geo_by_idx.get(i, _empty_geo())
        for k in geo_fields:
            r[k] = geo.get(k)

    out_fields = list(field_order) + [k for k in geo_fields if k not in field_order]
    write_records(output_path, records, out_fields, fmt)

    # Summary stats.
    per_state: dict[str, int] = {}
    per_province: dict[str, int] = {}
    per_market: dict[str, int] = {}
    for r in records:
        st = r.get("state")
        if st:
            per_state[st] = per_state.get(st, 0) + 1
        pr = r.get("ca_province_code")
        if r.get("country") == "CA" and pr:
            per_province[pr] = per_province.get(pr, 0) + 1
        if r.get("market_code"):
            # Keyed by country and code together: CA 602 (Winnipeg) is not
            # a US Market with the same code.
            key = ":".join(geolib.market_key(r.get("country"), r.get("market_code")))
            per_market[key] = per_market.get(key, 0) + 1
    resolved = sum(1 for r in records if r.get("country") == "US")
    outside = sum(1 for r in records if r.get("country") == "OUTSIDE_US")
    ca_rows = [r for r in records if r.get("country") == "CA"]
    canada_layer = canada_status(boundaries_dir, use_gp)
    ca_outside_cma = sum(1 for r in ca_rows if not r.get("ca_cma_code"))
    ca_partial = sum(1 for r in ca_rows if not (
        r.get("ca_cd_uid") and r.get("ca_csd_uid") and r.get("ca_fsa")))

    canada_warning = None
    if canada_layer == "province-only" and ca_rows:
        canada_warning = (
            f"WARNING: {len(ca_rows)} of {len(records)} rows are in Canada and "
            f"got only country and province; their census division, census "
            f"subdivision, forward sortation area and Market columns are blank "
            f"because they need geopandas (see requirements.txt) and the "
            f"Statistics Canada layers from build_canada_boundaries.py.")
    elif canada_layer == "absent" and outside:
        canada_warning = (
            f"WARNING: Canada boundaries not loaded (no "
            f"{geolib.CA_PROVINCES_FILE} and no Statistics Canada layers in "
            f"{boundaries_dir}); {outside} points outside the US are reported "
            f"OUTSIDE_US without a Canada test.")
    if canada_warning:
        print(f"  {canada_warning}")

    # A US row only gets a Market from the crosswalk the user supplies.
    crosswalk_used = geolib.find_crosswalk(boundaries_dir, market_crosswalk)
    market_warning = None
    if crosswalk_used is None and resolved:
        market_warning = (
            f"WARNING: no county to Market crosswalk was supplied, so "
            f"market_code and market_name are blank for the {resolved} US rows. "
            f"Put {geolib.CROSSWALK_FILE} at {boundaries_dir} or pass "
            f"--market-crosswalk <path> (see docs/county-to-market-crosswalk.md).")
        print(f"  {market_warning}")

    return {
        "input": input_path,
        "output": output_path,
        "format": fmt,
        "backend": backend,
        "total_rows": len(records),
        "valid_coords": len(points),
        "skipped_missing_coords": skipped,
        "resolved_us": resolved,
        "outside_us": outside,
        "mapping": mapping,
        "per_state": dict(sorted(per_state.items(), key=lambda kv: -kv[1])),
        "appended_columns": [k for k in geo_fields if k not in field_order],
        "column_set": column_set,
        "resolved_ca": len(ca_rows),
        "per_province": dict(sorted(per_province.items(), key=lambda kv: -kv[1])),
        "per_market": dict(sorted(per_market.items())),
        "canada_layer": canada_layer,
        "ca_outside_cma": ca_outside_cma,
        "ca_partial": ca_partial,
        "canada_warning": canada_warning,
        "market_crosswalk": crosswalk_used,
        "market_warning": market_warning,
    }


def print_summary(summary: dict) -> None:
    m = summary["mapping"]
    print("\nGeo enrichment summary")
    print(f"  input         : {summary['input']}")
    print(f"  output        : {summary['output']}")
    print(f"  format        : {summary['format']}")
    print(f"  backend       : {summary['backend']}")
    print(f"  total rows    : {summary['total_rows']}")
    print(f"  valid coords  : {summary['valid_coords']}")
    print(f"  skipped rows  : {summary['skipped_missing_coords']}")
    print(f"  resolved (US) : {summary['resolved_us']}")
    print(f"  resolved (CA) : {summary['resolved_ca']}")
    print(f"  outside US and CA : {summary['outside_us']}")
    print(f"  column set    : {summary['column_set']}")
    print(f"  canada layer  : {summary['canada_layer']}")
    print(f"  US Market crosswalk: {summary['market_crosswalk'] or 'none supplied'}")
    print(f"  CA outside CMA: {summary['ca_outside_cma']}")
    print(f"  CA partial    : {summary['ca_partial']}")
    print("  detected columns:")
    print(f"    id   -> {m['id']}")
    print(f"    name -> {m['name']}")
    print(f"    lat  -> {m['lat']}")
    print(f"    lon  -> {m['lon']}")
    ignored = m["ignored_geo_columns"]
    if ignored:
        print(f"  ignored input geo columns (trust principle): {ignored}")
    else:
        print("  ignored input geo columns (trust principle): none")
    print(f"  appended columns: {summary['appended_columns']}")
    if summary["per_state"]:
        print("  resolved per state:")
        for st, n in summary["per_state"].items():
            print(f"    {st}: {n}")
    if summary["per_province"]:
        print("  resolved per province:")
        for pr, n in summary["per_province"].items():
            print(f"    {pr}: {n}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True, help="input CSV or JSON path")
    ap.add_argument("--boundaries-dir", default=None,
                    help="boundary location, a local directory built by "
                         "build_boundaries.py or an s3:// URI (default: "
                         "GEOAPPEND_BOUNDARIES_URI, else base_uri in "
                         "geoappend.ini)")
    ap.add_argument("--output", default=None,
                    help="output path (default: input name + _geo_enriched)")
    ap.add_argument("--market-crosswalk", default=None, metavar="PATH",
                    help="county to Market crosswalk CSV (columns fips, "
                         "market_code, market_name); default: "
                         "county_market_crosswalk.csv at the boundary "
                         "location. Without one, US market_code and "
                         "market_name stay blank")
    ap.add_argument("--pure-python", action="store_true",
                    help="force the pure-Python ray cast backend even if "
                         "geopandas is available")
    args = ap.parse_args(argv)

    output = args.output
    if output is None:
        base, ext = os.path.splitext(args.input)
        output = f"{base}_geo_enriched{ext}"

    if args.market_crosswalk and not store.isfile(args.market_crosswalk):
        ap.error(f"--market-crosswalk file not found: {args.market_crosswalk}")
    try:
        boundaries = store.require(store.resolve_base(args.boundaries_dir))
    except (ValueError, FileNotFoundError) as err:
        ap.error(str(err))
    summary = enrich(args.input, boundaries, output,
                     force_pure_python=args.pure_python,
                     market_crosswalk=args.market_crosswalk)
    print_summary(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
