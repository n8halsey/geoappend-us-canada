#!/usr/bin/env python
"""Close the gap between the Census cb_2024 county polygons and a
county FIPS to Market crosswalk that you supply (county_market_crosswalk.csv).

Why: a crosswalk is often keyed on pre-2022 county FIPS. The cb_2024 county
polygons that counties.geojson is built from carry county-equivalents such a
crosswalk has never seen: Connecticut's nine 2022 planning regions (09110 to
09190, which replaced the eight historic counties 09001 to 09015), Alaska's
renamed and split census areas (2007, 2008, 2015, 2019), and Oglala Lakota,
SD (46102, renamed from Shannon 46113 in 2015). A point in one of them got a
county but no Market. US territories (state FIPS 60, 66, 69, 72, 78) have no
Market in the crosswalk at all and are reported, never invented.

Method (no single guesses; every Market comes from the crosswalk's own zip
rows):

1. Each missing GEOID is paired with its predecessor county codes that the
   crosswalk does know (Connecticut: the eight historic counties; Alaska and
   South Dakota: the Census Bureau's documented predecessor of each change).
2. Every predecessor zip row is placed in exactly one successor by the Census
   2020 ZCTA to county subdivision relationship file (the subdivision with the
   largest land area share of that ZCTA). For Connecticut the subdivision
   (town) is then mapped to its 2022 planning region through the cb_2024 town
   layer (COUSUBFP is unchanged by the 2022 change). Each placed zip row is
   copied, with its own Market, under the successor GEOID.
3. Connecticut planning regions are also resolved town by town: every cb_2024
   town gets the Market of its historic county (cb_2021 town layer), which is
   the Market the crosswalk's zip rows give that county. A planning region
   whose towns span more than one Market is a split region; its towns are
   written to county_market_subdivisions.geojson so geoappend resolves a point
   there by point in polygon on the town, never by one region-wide guess.
4. A successor that receives no zip row (PO box only areas) inherits its
   predecessors' Market only when every predecessor zip row agrees on one
   Market, and that row is written with an empty zipcode.

Inputs: your current crosswalk, at zip grain, with the columns fips, county,
st, market_code, market_name and zipcode (see docs/county-to-market-crosswalk.md),
and the public Census files: the cb_2024 counties.geojson
built by build_boundaries.py, cb_2024_09_cousub_500k and cb_2021_09_cousub_500k
(Census cartographic boundary towns for Connecticut), and
tab20_zcta520_cousub20_natl.txt (Census 2020 ZCTA to county subdivision
relationship file). Each input is an s3:// URI or a local path, read through
boundary_store.py (S3 objects are read into memory, never copied to disk).

Outputs under --output-dir, a local directory the caller names:
  county_market_crosswalk.csv        the corrected crosswalk (original rows
                                     unchanged, successor rows appended)
  county_market_subdivisions.geojson towns of every split county-equivalent,
                                     properties county_code, code, name,
                                     market_code, market_name
  county_equivalents_report.csv      one line per missing GEOID: Market(s),
                                     method, zip rows added
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import struct
import sys
from collections import Counter, defaultdict

import boundary_store as store

# Census-documented predecessors of every non-Connecticut county-equivalent
# the crosswalk lacks (successor GEOID -> predecessor GEOIDs).
PREDECESSORS = {
    "02063": ["02261"],  # Chugach (2019) from Valdez-Cordova
    "02066": ["02261"],  # Copper River (2019) from Valdez-Cordova
    "02105": ["02232"],  # Hoonah-Angoon (2007) from Skagway-Hoonah-Angoon
    "02230": ["02232"],  # Skagway (2007) from Skagway-Hoonah-Angoon
    "02158": ["02270"],  # Kusilvak (2015) renamed from Wade Hampton
    "02195": ["02280", "02232"],  # Petersburg (2008, 2013) from Wrangell-Petersburg and Hoonah-Angoon area
    "02275": ["02280"],  # Wrangell (2008) from Wrangell-Petersburg
    "02198": ["02201"],  # Prince of Wales-Hyder (2008) from Prince of Wales-Outer Ketchikan
    "46102": ["46113"],  # Oglala Lakota (2015) renamed from Shannon
}
CT_HISTORIC = ["09001", "09003", "09005", "09007", "09009", "09011", "09013", "09015"]
TERRITORY_STATEFP = {"60", "66", "69", "72", "78"}
FIELDS = ["fips", "county", "st", "market_code", "market_name", "zipcode"]


def read_dbf(path: str) -> list[dict]:
    """Rows of a dBase file (local path or s3:// URI, read into memory)."""
    data = store.read_bytes(path)
    nrec = struct.unpack("<I", data[4:8])[0]
    hlen, rlen = struct.unpack("<HH", data[8:12])
    fields, pos = [], 32
    while data[pos] != 0x0D:
        name = data[pos:pos + 11].split(b"\x00")[0].decode()
        fields.append((name, data[pos + 16]))
        pos += 32
    rows = []
    for i in range(nrec):
        rec = data[hlen + i * rlen: hlen + (i + 1) * rlen]
        off, row = 1, {}
        for name, length in fields:
            row[name] = rec[off:off + length].decode("utf-8", "replace").strip()
            off += length
        rows.append(row)
    return rows


def _signed_area(ring: list) -> float:
    return 0.5 * sum(ring[i][0] * ring[(i + 1) % len(ring)][1]
                     - ring[(i + 1) % len(ring)][0] * ring[i][1]
                     for i in range(len(ring)))


def read_shp_polygons(path: str) -> list[dict]:
    """GeoJSON MultiPolygon geometry per record of a polygon shapefile
    (outer rings clockwise, holes counter-clockwise, per the ESRI spec).
    path is a local path or an s3:// URI, read into memory."""
    data = store.read_bytes(path)
    pos, geoms = 100, []
    while pos < len(data):
        clen = struct.unpack(">i", data[pos + 4:pos + 8])[0] * 2
        rec = data[pos + 8:pos + 8 + clen]
        pos += 8 + clen
        stype = struct.unpack("<i", rec[0:4])[0]
        if stype == 0:
            geoms.append({"type": "MultiPolygon", "coordinates": []})
            continue
        nparts, npts = struct.unpack("<ii", rec[36:44])
        parts = list(struct.unpack(f"<{nparts}i", rec[44:44 + 4 * nparts]))
        base = 44 + 4 * nparts
        pts = [list(struct.unpack("<dd", rec[base + 16 * k: base + 16 * k + 16]))
               for k in range(npts)]
        polys: list[list] = []
        for k, start in enumerate(parts):
            end = parts[k + 1] if k + 1 < nparts else npts
            ring = [[round(x, 5), round(y, 5)] for x, y in pts[start:end]]
            if _signed_area(ring) <= 0 or not polys:  # clockwise: outer ring
                polys.append([ring])
            else:
                polys[-1].append(ring)
        geoms.append({"type": "MultiPolygon", "coordinates": polys})
    return geoms


def load_towns(shp_base: str) -> list[dict]:
    rows = read_dbf(shp_base + ".dbf")
    geoms = read_shp_polygons(shp_base + ".shp")
    for row, geom in zip(rows, geoms):
        row["geometry"] = geom
    return rows


def zcta_to_cousub(rel_path: str) -> dict[str, str]:
    """ZCTA -> 2020 county subdivision GEOID with the largest land share."""
    best: dict[str, tuple[int, str]] = {}
    with store.open_text(rel_path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f, delimiter="|"):
            z, cs = row["GEOID_ZCTA5_20"], row["GEOID_COUSUB_20"]
            if not z or not cs:
                continue
            land = int(row["AREALAND_PART"] or 0)
            if z not in best or (land, cs) > best[z]:
                best[z] = (land, cs)
    return {z: v[1] for z, v in best.items()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--crosswalk", required=True)
    ap.add_argument("--counties-geojson", required=True)
    ap.add_argument("--cousub-2024", required=True, help="path without extension")
    ap.add_argument("--cousub-2021", required=True, help="path without extension")
    ap.add_argument("--zcta-cousub-rel", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--copy-geometry", action="store_true",
                    help="also copy counties.geojson and the states.geojson beside "
                         "it into --output-dir, making it a complete pure-Python "
                         "boundaries directory")
    args = ap.parse_args(argv)
    if store.is_s3(args.output_dir):
        ap.error("--output-dir must be a local directory; outputs are never "
                 "written to S3")
    os.makedirs(args.output_dir, exist_ok=True)

    with store.open_text(args.crosswalk, newline="") as f:
        cw_rows = list(csv.DictReader(f))
    by_county: dict[str, list[dict]] = defaultdict(list)
    for r in cw_rows:
        by_county[r["fips"].strip().zfill(5)].append(r)

    polys = {ft["properties"]["code"]: ft["properties"]["name"]
             for ft in store.load_json(args.counties_geojson)["features"]}
    missing = sorted(c for c in polys if c not in by_county)
    territories = [c for c in missing if c[:2] in TERRITORY_STATEFP]
    targets = [c for c in missing if c[:2] not in TERRITORY_STATEFP]

    towns24 = load_towns(args.cousub_2024)
    towns21 = {t["COUSUBFP"]: t for t in load_towns(args.cousub_2021)}
    region_of_cousubfp = {t["COUSUBFP"]: "09" + t["COUNTYFP"] for t in towns24}
    z2cs = zcta_to_cousub(args.zcta_cousub_rel)

    def county_market(fips: str) -> tuple[str, str]:
        markets = {(r["market_code"].strip(), r["market_name"].strip()) for r in by_county[fips]}
        if len(markets) != 1:
            raise SystemExit(f"predecessor {fips} has {len(markets)} Markets: {markets}")
        return next(iter(markets))

    def successor_of(zipcode: str) -> str | None:
        cs = z2cs.get(zipcode.zfill(5))
        if not cs:
            return None
        if cs.startswith("09"):
            return region_of_cousubfp.get(cs[5:])
        return cs[:5]

    added: list[dict] = []
    report: list[dict] = []
    preds_of = {t: (CT_HISTORIC if t.startswith("09") else PREDECESSORS.get(t, []))
                for t in targets}
    for t in targets:
        preds = preds_of[t]
        if not preds or any(p not in by_county for p in preds):
            raise SystemExit(f"no crosswalk predecessor for {t} {polys[t]}: {preds}")
        name, st = polys[t].rsplit(", ", 1)
        rows = []
        for p in preds:
            for r in by_county[p]:
                if successor_of(r["zipcode"]) == t:
                    rows.append({"fips": str(int(t)), "county": name, "st": st,
                                 "market_code": r["market_code"], "market_name": r["market_name"],
                                 "zipcode": r["zipcode"]})
        method = "zip rows placed by ZCTA to county subdivision relationship"
        if not rows:
            markets = {county_market(p) for p in preds}
            if len(markets) != 1:
                raise SystemExit(f"{t}: no zip rows and predecessors disagree {markets}")
            code, mname = markets.pop()
            rows = [{"fips": str(int(t)), "county": name, "st": st,
                     "market_code": code, "market_name": mname, "zipcode": ""}]
            method = "no zip placed; inherits the single Market of its predecessors"
        added.extend(rows)
        report.append({"geoid": t, "name": polys[t], "predecessors": " ".join(preds),
                       "zip_markets": Counter(r["market_code"] for r in rows),
                       "zip_rows": sum(1 for r in rows if r["zipcode"]), "method": method})

    # Connecticut town level Markets and split regions.
    town_market: dict[str, dict] = {}
    for t in towns24:
        if t["COUSUBFP"] == "00000":
            continue
        legacy = towns21.get(t["COUSUBFP"])
        if legacy is None:
            raise SystemExit(f"town {t['NAME']} {t['COUSUBFP']} absent from cb_2021")
        code, mname = county_market("09" + legacy["COUNTYFP"])
        town_market[t["GEOID"]] = {"region": "09" + t["COUNTYFP"], "name": t["NAME"],
                                   "legacy": "09" + legacy["COUNTYFP"],
                                   "market_code": code, "market_name": mname,
                                   "geometry": t["geometry"]}
    region_markets: dict[str, set] = defaultdict(set)
    for tm in town_market.values():
        region_markets[tm["region"]].add(tm["market_code"])
    split = sorted(r for r, m in region_markets.items() if len(m) > 1)

    for rep in report:
        g = rep["geoid"]
        if g.startswith("09"):
            town_codes = region_markets[g]
            zip_codes = set(rep["zip_markets"])
            if not zip_codes <= town_codes:
                raise SystemExit(f"{g}: zip Markets {zip_codes} not within town Markets {town_codes}")
            rep["town_markets"] = " ".join(sorted(town_codes))
            if g in split:
                rep["method"] += "; split region resolved per town by point in polygon"
        else:
            rep["town_markets"] = ""
        rep["zip_markets"] = " ".join(f"{k}:{v}" for k, v in sorted(rep["zip_markets"].items()))
        rep["split"] = "yes" if g in split else "no"
    for t in territories:
        report.append({"geoid": t, "name": polys[t], "predecessors": "", "zip_markets": "",
                       "zip_rows": 0, "town_markets": "", "split": "no",
                       "method": "US territory: the crosswalk defines no Market; left without one"})

    out_cw = os.path.join(args.output_dir, "county_market_crosswalk.csv")
    with open(out_cw, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, quoting=csv.QUOTE_ALL, lineterminator="\n")
        w.writeheader()
        w.writerows({k: r[k] for k in FIELDS} for r in cw_rows)
        w.writerows(added)

    feats = [{"type": "Feature",
              "properties": {"county_code": tm["region"], "code": geoid, "name": tm["name"],
                             "historic_county": tm["legacy"], "market_code": tm["market_code"],
                             "market_name": tm["market_name"]},
              "geometry": tm["geometry"]}
             for geoid, tm in sorted(town_market.items()) if tm["region"] in split]
    with open(os.path.join(args.output_dir, "county_market_subdivisions.geojson"), "w") as f:
        json.dump({"type": "FeatureCollection", "features": feats}, f, separators=(",", ":"))

    cols = ["geoid", "name", "predecessors", "zip_markets", "zip_rows", "town_markets",
            "split", "method"]
    with open(os.path.join(args.output_dir, "county_equivalents_report.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows({k: r.get(k, "") for k in cols} for r in report)

    if args.copy_geometry:
        src_dir = store.dirname(args.counties_geojson)
        for name, src in (("counties.geojson", args.counties_geojson),
                          ("states.geojson", store.join(src_dir, "states.geojson"))):
            dst = os.path.join(args.output_dir, name)
            if store.is_s3(src) or os.path.abspath(src) != os.path.abspath(dst):
                data = store.read_bytes(src)
                with open(dst, "wb") as f:
                    f.write(data)

    print(f"missing GEOIDs: {len(missing)} ({len(targets)} assigned, "
          f"{len(territories)} territories without a Market)")
    print(f"zip rows appended: {len(added)}; split regions: {split}; "
          f"subdivision features: {len(feats)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
