"""Tests for Canada geography assignment (country CA and the ca_ columns).

* Synthetic tests build a small SYNTHETIC fixture in a temp directory: the two
  square US fixture from test_geo_enricher (ZZ lon[-10,0], YY lon[0,10], both
  lat[0,10]) plus Statistics Canada shaped layers north of it. They cover
  every rule: country CA, each ca_ column, CMA versus CA versus outside, the
  602 Market collision, the pure-Python fallback warning and its row count,
  water to OUTSIDE_US, US precedence, and mixed US and Canada input order.
* Real-data tests resolve real Canadian and border points against the US
  Census shapefiles and the five Statistics Canada 2021 layers built by
  build_canada_boundaries.py, all read in place from the configured boundary
  location (boundary_store.default_base(): base_uri in geoappend.ini unless
  GEOAPPEND_BOUNDARIES_URI overrides it). They fail with the reason when
  geopandas is absent or the location lacks a layer or cannot be reached, and
  skip only when no boundary location is configured (real_data.py).
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import boundary_store as store
import geolib
import geo_enricher
import real_data
import test_geo_enricher as tge

HERE = os.path.dirname(os.path.abspath(__file__))
HAS_GP = tge.HAS_GEOPANDAS
CA = geo_enricher.CA_FIELDS

# The country conditional output schema, spelled out so the tests
# do not depend on how geo_enricher builds it.
US_FILE_FIELDS = ["country", "state", "state_fips", "market_code", "market_name",
                  "county_fips", "county_name", "zip", "city", "_geo_source"]
US_ONLY_COLS = ["state", "state_fips", "county_fips", "county_name", "zip",
                "city"]
CA_ONLY_FILE_FIELDS = ["country", "market_code", "market_name", "_geo_source"] + CA

USPS = (
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
    "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI "
    "WY AS GU MP PR VI UM AA AE AP FM MH PW").split()

# name: (lat, lon)
SYN = {
    "us": (5.0, -5.0),             # inside ZZ, US Market 602
    "cma": (17.0, -7.0),           # ON, CD 3501, CMA 602 (B)
    "agglom": (11.5, -3.5),        # ON, CD 3502, census agglomeration 150 (D)
    "no_cma": (12.0, -8.0),        # ON, outside every CMA and CA
    "twin_on": (17.0, -1.0),       # CMA 505, Ontario part
    "twin_qc": (17.0, 1.0),        # CMA 505, Quebec part
    "csd_edge": (15.0, -2.5),      # shared edge of CSD 3502001 and 3502002
    "overlap": (9.995, -5.0),      # in both ZZ and ON: US wins
    "gap": (10.005, 5.0),          # between YY and QC: neither
    "offshore": (15.0, 30.0),      # open water, no polygon
    "lake": (12.25, -8.75),        # inside a lake hole of ON
}


def _write_ca_layers(d: str, swap: bool = False) -> None:
    import geopandas as gpd
    from shapely.geometry import Polygon, box

    on = Polygon(box(-10, 9.99, 0, 20).exterior.coords,
                 [box(-9, 12, -8.5, 12.5).exterior.coords])
    qc = box(0, 10.01, 10, 20)

    def write(name, rows, cols):
        if swap:
            rows = list(reversed(rows))
        gdf = gpd.GeoDataFrame({c: [r[i] for r in rows] for i, c in enumerate(cols)},
                               geometry=[r[-1] for r in rows], crs="EPSG:4326")
        os.makedirs(os.path.join(d, name), exist_ok=True)
        gdf.to_file(geolib.canada_layer_path(d, name), driver="ESRI Shapefile",
                    encoding="UTF-8")

    write("lpr_000b21a_e", [("35", "Ontario", "Ontario", on),
                            ("24", "Quebec", "Québec", qc)],
          ["PRUID", "PRENAME", "PRFNAME"])
    write("lcd_000b21a_e", [("3501", "West", "CTY", "35", box(-10, 9.99, -5, 20)),
                            ("3502", "East", "DIS", "35", box(-5, 9.99, 0, 20)),
                            ("2401", "Est", "MRC", "24", qc)],
          ["CDUID", "CDNAME", "CDTYPE", "PRUID"])
    write("lcsd000b21a_e", [("3501001", "Westville", "CY", "35", box(-10, 9.99, -5, 20)),
                            ("3502001", "Lower East", "T", "35", box(-5, 9.99, 0, 15)),
                            ("3502002", "Upper East", "TP", "35", box(-5, 15, 0, 20)),
                            ("2401001", "Estville", "V", "24", qc)],
          ["CSDUID", "CSDNAME", "CSDTYPE", "PRUID"])
    write("lfsa000b21a_e", [("K0A", "35", box(-10, 9.99, 0, 20)),
                            ("J0A", "24", qc)],
          ["CFSAUID", "PRUID"])
    write("lcma000b21a_e", [
        ("602", "35602", "Winnipeg", "B", "35", box(-10, 15, -5, 20)),
        ("150", "35150", "Smalltown", "D", "35", box(-4, 11, -3, 12)),
        ("505", "35505", "Twin City (Ontario part / partie de l'Ontario)", "B",
         "35", box(-2, 16, 0, 18)),
        ("505", "24505", "Twin City (partie du Québec / Quebec part)", "B",
         "24", box(0, 16, 2, 18)),
    ], ["CMAUID", "CMAPUID", "CMANAME", "CMATYPE", "PRUID"])


def _write_ca_provinces_geojson(d: str) -> None:
    doc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"code": "ON", "uid": "35", "name": "Ontario"},
         "geometry": tge._square(-10, 9.99, 0, 20)},
        {"type": "Feature", "properties": {"code": "QC", "uid": "24", "name": "Quebec"},
         "geometry": tge._square(0, 10.01, 10, 20)},
    ]}
    with open(os.path.join(d, geolib.CA_PROVINCES_FILE), "w") as f:
        json.dump(doc, f)


SYN_MARKETS = [
    # cmaCode, cmaName, cmaType, cmaTypeCode, provinceReference,
    # cmaProvincesCoverage, cmaLandAreaSqKm
    ("150", "Smalltown", "CA", "D", "ON", "ON", "1.0"),
    ("505", "Twin City", "CMA", "B", "ON", "ON, QC", "2.0"),
    ("602", "Winnipeg", "CMA", "B", "ON", "ON", "3.0"),
]


def _write_market_reference(d: str, rows=SYN_MARKETS) -> None:
    with open(os.path.join(d, geolib.CA_MARKET_REFERENCE_FILE), "w",
              newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["cmaCode", "cmaName", "cmaType", "cmaTypeCode",
                    "provinceReference", "cmaProvincesCoverage",
                    "cmaLandAreaSqKm"])
        w.writerows(rows)


def _build(d: str, gp: bool, layers: bool = True, provinces: bool = True,
           swap: bool = False, markets: bool = True) -> None:
    tge.build_fixture(d)
    # US Market 602 on county 90001, so it collides with the Canadian CMA 602.
    with open(os.path.join(d, "county_market_crosswalk.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["fips", "market_code", "market_name", "zip"])
        w.writerow(["90001", "602", "ZED METRO", "00001"])
        w.writerow(["91001", "501", "YON METRO", "00002"])
    if gp:
        tge.build_gp_fixture(d)
        if layers:
            _write_ca_layers(d, swap=swap)
        if markets:
            _write_market_reference(d)
    if provinces:
        _write_ca_provinces_geojson(d)


def _points(names):
    return [{"idx": i, "lat": SYN[n][0], "lon": SYN[n][1]} for i, n in enumerate(names)]


def _write_csv(path, names):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "name", "latitude", "longitude", "province"])
        for n in names:
            w.writerow([n, n.title(), SYN[n][0], SYN[n][1], "XX"])


def _enrich_quiet(src, d, out, pure=False, market_crosswalk=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        summary = geo_enricher.enrich(src, d, out, force_pure_python=pure,
                                      market_crosswalk=market_crosswalk)
    return summary, buf.getvalue()


class CodeCollisionTest(unittest.TestCase):
    def test_province_codes_disjoint_from_usps(self):
        codes = {v[0] for v in geolib.CA_PROVINCES.values()}
        self.assertEqual(len(codes), 13)
        self.assertEqual(codes & set(USPS), set())

    def test_market_key_is_country_and_code(self):
        self.assertNotEqual(geolib.market_key("US", "602"),
                            geolib.market_key("CA", "602"))

    def test_cma_display_name_drops_part_suffix(self):
        self.assertEqual(geolib.ca_cma_display_name(
            "Ottawa - Gatineau (Ontario part / partie de l'Ontario)"),
            "Ottawa - Gatineau")
        self.assertEqual(geolib.ca_cma_display_name(
            "Ottawa - Gatineau (partie du Québec / Quebec part)"),
            "Ottawa - Gatineau")
        self.assertEqual(geolib.ca_cma_display_name("Toronto"), "Toronto")

    def test_schema_order(self):
        self.assertEqual(len(CA), 15)
        self.assertEqual(CA[-2:], ["ca_cma_provinces", "ca_cma_primary_province"])
        self.assertTrue(all(k.startswith("ca_") for k in CA))
        self.assertEqual(geo_enricher.ALL_FIELDS, geo_enricher.GEO_FIELDS + CA)


@unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
class SyntheticGeopandasCanadaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        _build(self.d, gp=True)
        names = list(SYN)
        self.names = names
        raw = geo_enricher.assign_geopandas(_points(names), self.d)
        self.out = {n: raw[i] for i, n in enumerate(names)}

    def tearDown(self):
        self.tmp.cleanup()

    def test_us_point_unchanged_and_ca_null(self):
        g = self.out["us"]
        self.assertEqual((g["country"], g["state"], g["county_fips"], g["market_code"]),
                         ("US", "ZZ", "90001", "602"))
        self.assertTrue(all(g[k] is None for k in CA))

    def test_cma_point_every_ca_column(self):
        g = self.out["cma"]
        self.assertEqual(g["country"], "CA")
        self.assertEqual({k: g[k] for k in CA}, {
            "ca_province_code": "ON", "ca_province_uid": "35",
            "ca_province_name": "Ontario",
            "ca_cd_uid": "3501", "ca_cd_name": "West", "ca_cd_type": "CTY",
            "ca_csd_uid": "3501001", "ca_csd_name": "Westville", "ca_csd_type": "CY",
            "ca_fsa": "K0A",
            "ca_cma_code": "602", "ca_cma_name": "Winnipeg", "ca_cma_type": "B",
            "ca_cma_provinces": "ON", "ca_cma_primary_province": "ON",
        })
        self.assertEqual((g["market_code"], g["market_name"]), ("602", "Winnipeg"))
        for k in ("state", "state_fips", "county_fips", "county_name", "zip", "city"):
            self.assertIsNone(g[k], k)
        self.assertEqual(g["_geo_source"], "pip")

    def test_census_agglomeration_is_market(self):
        g = self.out["agglom"]
        self.assertEqual((g["country"], g["ca_cma_code"], g["ca_cma_type"],
                          g["market_code"], g["market_name"]),
                         ("CA", "150", "D", "150", "Smalltown"))
        self.assertEqual((g["ca_cd_uid"], g["ca_cd_type"], g["ca_csd_uid"]),
                         ("3502", "DIS", "3502001"))

    def test_outside_cma_market_null(self):
        g = self.out["no_cma"]
        self.assertEqual((g["country"], g["ca_province_code"], g["ca_cd_uid"],
                          g["ca_fsa"]), ("CA", "ON", "3501", "K0A"))
        for k in ("ca_cma_code", "ca_cma_name", "ca_cma_type", "market_code", "market_name"):
            self.assertIsNone(g[k], k)

    def test_cma_spanning_two_provinces_one_market(self):
        on, qc = self.out["twin_on"], self.out["twin_qc"]
        self.assertEqual((on["ca_province_code"], qc["ca_province_code"]), ("ON", "QC"))
        self.assertEqual((on["market_code"], on["market_name"]), ("505", "Twin City"))
        self.assertEqual((qc["market_code"], qc["market_name"]), ("505", "Twin City"))
        self.assertEqual((qc["ca_cd_uid"], qc["ca_csd_name"], qc["ca_fsa"]),
                         ("2401", "Estville", "J0A"))
        for g in (on, qc):
            self.assertEqual((g["ca_cma_provinces"], g["ca_cma_primary_province"]),
                             ("ON, QC", "ON"))

    def test_outside_cma_province_columns_null(self):
        g = self.out["no_cma"]
        self.assertIsNone(g["ca_cma_provinces"])
        self.assertIsNone(g["ca_cma_primary_province"])

    def test_market_name_comes_from_the_reference(self):
        with tempfile.TemporaryDirectory() as d2:
            _build(d2, gp=True, markets=False)
            _write_market_reference(d2, [
                ("505", "Reference Twin", "CMA", "B", "QC", "QC, ON", "2.0")])
            raw = geo_enricher.assign_geopandas(_points(["twin_on", "agglom"]), d2)
        self.assertEqual((raw[0]["market_name"], raw[0]["ca_cma_name"],
                          raw[0]["ca_cma_provinces"],
                          raw[0]["ca_cma_primary_province"]),
                         ("Reference Twin", "Reference Twin", "QC, ON", "QC"))
        # 150 is not in this reference: the layer name is the fallback and
        # the two province columns stay null.
        self.assertEqual((raw[1]["market_code"], raw[1]["market_name"]),
                         ("150", "Smalltown"))
        self.assertIsNone(raw[1]["ca_cma_provinces"])
        self.assertIsNone(raw[1]["ca_cma_primary_province"])

    def test_shipped_reference_used_when_boundaries_dir_has_none(self):
        with tempfile.TemporaryDirectory() as d2:
            _build(d2, gp=True, markets=False)
            raw = geo_enricher.assign_geopandas(_points(["cma"]), d2)
        # CMAUID 602 in the shipped reference/ copy is Winnipeg, Manitoba.
        self.assertEqual((raw[0]["market_name"], raw[0]["ca_cma_provinces"],
                          raw[0]["ca_cma_primary_province"]),
                         ("Winnipeg", "MB", "MB"))

    def test_shared_csd_edge_lowest_uid(self):
        self.assertEqual(self.out["csd_edge"]["ca_csd_uid"], "3502001")

    def test_us_precedence_on_overlap(self):
        g = self.out["overlap"]
        self.assertEqual((g["country"], g["county_fips"]), ("US", "90001"))
        self.assertTrue(all(g[k] is None for k in CA))

    def test_gap_offshore_and_lake_are_outside_us(self):
        for n in ("gap", "offshore", "lake"):
            g = self.out[n]
            with self.subTest(point=n):
                self.assertEqual(g["country"], "OUTSIDE_US")
                self.assertEqual(g["_geo_source"], "pip")
                self.assertTrue(all(g[k] is None for k in geo_enricher.ALL_FIELDS
                                    if k not in ("country", "_geo_source")))

    def test_tie_break_independent_of_row_order(self):
        with tempfile.TemporaryDirectory() as d2:
            _build(d2, gp=True, swap=True)
            raw = geo_enricher.assign_geopandas(_points(self.names), d2)
        self.assertEqual({n: raw[i] for i, n in enumerate(self.names)}, self.out)


@unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
class SyntheticEnrichCanadaTest(unittest.TestCase):
    ORDER = ["us", "cma", "overlap", "twin_qc", "gap", "no_cma", "offshore",
             "agglom", "lake"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = os.path.join(self.tmp.name, "b")
        os.makedirs(self.d)
        _build(self.d, gp=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_mixed_order_summary_and_602_collision(self):
        src = os.path.join(self.tmp.name, "mixed.csv")
        out = os.path.join(self.tmp.name, "mixed_out.csv")
        _write_csv(src, self.ORDER)
        summary, printed = _enrich_quiet(src, self.d, out)
        with open(out, newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            header = reader.fieldnames
        self.assertEqual([r["id"] for r in rows], self.ORDER)
        self.assertEqual(header, ["id", "name", "latitude", "longitude", "province"]
                         + geo_enricher.ALL_FIELDS)
        self.assertEqual([r["country"] for r in rows],
                         ["US", "CA", "US", "CA", "OUTSIDE_US", "CA", "OUTSIDE_US",
                          "CA", "OUTSIDE_US"])
        self.assertEqual(summary["resolved_us"], 2)
        self.assertEqual(summary["resolved_ca"], 4)
        self.assertEqual(summary["outside_us"], 3)
        self.assertEqual(summary["canada_layer"], "present")
        self.assertEqual(summary["ca_outside_cma"], 1)
        self.assertEqual(summary["ca_partial"], 0)
        self.assertEqual(summary["per_province"], {"ON": 3, "QC": 1})
        self.assertEqual(summary["per_market"]["US:602"], 2)
        self.assertEqual(summary["per_market"]["CA:602"], 1)
        self.assertIsNone(summary["canada_warning"])
        self.assertIn("province", summary["mapping"]["ignored_geo_columns"])
        self.assertNotIn("WARNING: Canada", printed)

    def test_us_rows_identical_to_us_only_run(self):
        mixed = os.path.join(self.tmp.name, "mixed.csv")
        alone = os.path.join(self.tmp.name, "alone.csv")
        _write_csv(mixed, self.ORDER)
        _write_csv(alone, ["us", "overlap"])
        _enrich_quiet(mixed, self.d, mixed + ".out.csv")
        _enrich_quiet(alone, self.d, alone + ".out.csv")
        with open(mixed + ".out.csv", newline="") as f:
            m = {r["id"]: r for r in csv.DictReader(f)}
        with open(alone + ".out.csv", newline="") as f:
            a = {r["id"]: r for r in csv.DictReader(f)}
        for n in ("us", "overlap"):
            # The US only file carries no Canada column; the mixed file's US
            # rows carry the same values in every column the US only file has,
            # and blanks in the Canada columns.
            self.assertFalse(set(CA) & set(a[n]))
            self.assertEqual({k: m[n][k] for k in a[n]}, a[n])
            self.assertTrue(all(m[n][k] == "" for k in CA))

    def test_json_round_trip(self):
        src = os.path.join(self.tmp.name, "mixed.json")
        out = os.path.join(self.tmp.name, "mixed_out.json")
        with open(src, "w") as f:
            json.dump([{"id": n, "lat": SYN[n][0], "lon": SYN[n][1], "extra": i}
                       for i, n in enumerate(self.ORDER)], f)
        _enrich_quiet(src, self.d, out)
        with open(out) as f:
            rows = json.load(f)
        self.assertEqual([r["id"] for r in rows], self.ORDER)
        self.assertEqual([r["extra"] for r in rows], list(range(len(self.ORDER))))
        cma = rows[1]
        self.assertEqual((cma["country"], cma["ca_fsa"], cma["market_code"]),
                         ("CA", "K0A", "602"))
        self.assertIsNone(rows[0]["ca_province_code"])

    def test_missing_layer_falls_back_to_province_with_warning(self):
        os.remove(geolib.canada_layer_path(self.d, "lcma000b21a_e"))
        src = os.path.join(self.tmp.name, "mixed.csv")
        _write_csv(src, self.ORDER)
        summary, printed = _enrich_quiet(src, self.d, src + ".out.csv")
        self.assertEqual(summary["canada_layer"], "province-only")
        self.assertEqual(summary["resolved_ca"], 5)  # lake is CA without holes
        self.assertIn("WARNING: 5 of 9 rows are in Canada", printed)
        self.assertIn("geopandas", summary["canada_warning"])


class PurePythonFallbackTest(unittest.TestCase):
    ORDER = ["us", "cma", "overlap", "twin_qc", "gap", "no_cma", "offshore"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = os.path.join(self.tmp.name, "b")
        os.makedirs(self.d)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self):
        src = os.path.join(self.tmp.name, "in.csv")
        out = os.path.join(self.tmp.name, "out.csv")
        _write_csv(src, self.ORDER)
        summary, printed = _enrich_quiet(src, self.d, out, pure=True)
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
        return summary, printed, rows

    def test_canada_point_gets_country_and_province_and_warning(self):
        _build(self.d, gp=False)
        summary, printed, rows = self._run()
        self.assertEqual([r["id"] for r in rows], self.ORDER)
        self.assertEqual([r["country"] for r in rows],
                         ["US", "CA", "US", "CA", "OUTSIDE_US", "CA", "OUTSIDE_US"])
        cma = rows[1]
        self.assertEqual((cma["ca_province_code"], cma["ca_province_uid"],
                          cma["ca_province_name"]), ("ON", "35", "Ontario"))
        for k in CA[3:] + ["market_code", "market_name", "state", "county_fips"]:
            self.assertEqual(cma[k], "", k)
        self.assertEqual(rows[3]["ca_province_code"], "QC")
        self.assertEqual(summary["backend"], "pure-python")
        self.assertEqual(summary["canada_layer"], "province-only")
        self.assertEqual(summary["resolved_ca"], 3)
        self.assertEqual(printed.count("WARNING: 3 of 7 rows are in Canada"), 1)
        self.assertIn("need geopandas", summary["canada_warning"])
        # US rows keep their US values (US precedence on the overlap strip).
        self.assertEqual((rows[2]["country"], rows[2]["county_fips"]), ("US", "90001"))

    def test_no_province_file_warns_outside_us_untested(self):
        _build(self.d, gp=False, provinces=False)
        summary, printed, rows = self._run()
        self.assertEqual(summary["canada_layer"], "absent")
        self.assertEqual(summary["resolved_ca"], 0)
        self.assertEqual(rows[1]["country"], "OUTSIDE_US")
        self.assertIn("5 points outside the US are reported OUTSIDE_US without a "
                      "Canada test", printed)

    def test_no_warning_without_canadian_rows(self):
        _build(self.d, gp=False)
        src = os.path.join(self.tmp.name, "us.csv")
        _write_csv(src, ["us", "overlap"])
        summary, printed = _enrich_quiet(src, self.d, src + ".out.csv", pure=True)
        self.assertIsNone(summary["canada_warning"])
        self.assertNotIn("Canada", printed)


class OutputFieldsRuleTest(unittest.TestCase):
    def test_rule_by_country_mix(self):
        f = geo_enricher.output_fields
        self.assertEqual(f({"US"}), US_FILE_FIELDS)
        self.assertEqual(f({"US", "OUTSIDE_US"}), US_FILE_FIELDS)
        self.assertEqual(f({"OUTSIDE_US"}), US_FILE_FIELDS)
        self.assertEqual(f(set()), US_FILE_FIELDS)
        self.assertEqual(f({None}), US_FILE_FIELDS)
        self.assertEqual(f({"CA"}), CA_ONLY_FILE_FIELDS)
        self.assertEqual(f({"CA", "OUTSIDE_US"}), CA_ONLY_FILE_FIELDS)
        self.assertEqual(f({"CA", "US"}), US_FILE_FIELDS + CA)
        self.assertEqual(f({"CA", "US", "OUTSIDE_US"}), US_FILE_FIELDS + CA)

    def test_us_set_is_the_pre_canada_ten_columns(self):
        self.assertEqual(geo_enricher.GEO_FIELDS, US_FILE_FIELDS)
        self.assertEqual(geo_enricher.US_ONLY_FIELDS, US_ONLY_COLS)
        self.assertEqual(len(CA_ONLY_FILE_FIELDS), 19)


MODES = (False, True) if HAS_GP else (True,)


class CountryConditionalColumnsTest(unittest.TestCase):
    """A US only (or OUTSIDE_US only) file gets only the US columns, a Canada
    only file the shared and Canada columns, a mixed file both, in CSV and JSON
    and on both backends."""

    US = ["us", "overlap"]
    CAN = ["cma", "no_cma", "twin_qc"]
    OUT = ["gap", "offshore"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.gp_dir = os.path.join(self.tmp.name, "gp")
        self.py_dir = os.path.join(self.tmp.name, "py")
        os.makedirs(self.gp_dir)
        os.makedirs(self.py_dir)
        if HAS_GP:
            _build(self.gp_dir, gp=True)
        _build(self.py_dir, gp=False)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, names, pure, fmt="csv"):
        d = self.py_dir if pure else self.gp_dir
        src = os.path.join(self.tmp.name, f"in.{fmt}")
        out = os.path.join(self.tmp.name, f"out.{fmt}")
        if fmt == "csv":
            _write_csv(src, names)
        else:
            with open(src, "w") as f:
                json.dump([{"id": n, "lat": SYN[n][0], "lon": SYN[n][1]}
                           for n in names], f)
        summary, _printed = _enrich_quiet(src, d, out, pure=pure)
        if fmt == "csv":
            with open(out, newline="") as f:
                reader = csv.DictReader(f)
                rows = list(reader)
                header = reader.fieldnames
        else:
            with open(out) as f:
                rows = json.load(f)
            header = list(rows[0])
        return summary, header, rows

    def test_us_only_file_has_only_us_columns(self):
        for pure in MODES:
            for fmt in ("csv", "json"):
                with self.subTest(pure=pure, fmt=fmt):
                    summary, header, rows = self._run(self.US, pure, fmt)
                    self.assertEqual(summary["column_set"], "us")
                    self.assertEqual(header[-10:], US_FILE_FIELDS)
                    self.assertFalse(set(header) & set(CA))
                    self.assertEqual({r["country"] for r in rows}, {"US"})
                    self.assertFalse(any(k in r for r in rows for k in CA))

    def test_all_outside_file_follows_the_us_shape(self):
        for pure in MODES:
            for fmt in ("csv", "json"):
                with self.subTest(pure=pure, fmt=fmt):
                    summary, header, rows = self._run(self.OUT, pure, fmt)
                    self.assertEqual(summary["column_set"], "us")
                    self.assertEqual(summary["outside_us"], len(self.OUT))
                    self.assertEqual(header[-10:], US_FILE_FIELDS)
                    self.assertFalse(set(header) & set(CA))
                    self.assertEqual({r["country"] for r in rows}, {"OUTSIDE_US"})

    def test_us_and_outside_file_follows_the_us_shape(self):
        for pure in MODES:
            with self.subTest(pure=pure):
                summary, header, rows = self._run(self.US + self.OUT, pure)
                self.assertEqual(summary["column_set"], "us")
                self.assertFalse(set(header) & set(CA))

    @unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
    def test_canada_only_file_geopandas(self):
        for fmt in ("csv", "json"):
            with self.subTest(fmt=fmt):
                summary, header, rows = self._run(self.CAN, False, fmt)
                self.assertEqual(summary["column_set"], "ca")
                self.assertEqual(summary["resolved_ca"], len(self.CAN))
                self.assertEqual(header[-19:], CA_ONLY_FILE_FIELDS)
                self.assertFalse(set(header) & set(US_ONLY_COLS))
                self.assertEqual({r["country"] for r in rows}, {"CA"})
                by_id = {r["id"]: r for r in rows}
                self.assertEqual(by_id["cma"]["ca_province_code"], "ON")
                self.assertEqual(by_id["cma"]["market_code"], "602")
                self.assertEqual(by_id["twin_qc"]["ca_province_code"], "QC")

    def test_canada_only_file_pure_python_province_only(self):
        for fmt in ("csv", "json"):
            with self.subTest(fmt=fmt):
                summary, header, rows = self._run(self.CAN, True, fmt)
                self.assertEqual(summary["column_set"], "ca")
                self.assertEqual(summary["canada_layer"], "province-only")
                self.assertEqual(header[-19:], CA_ONLY_FILE_FIELDS)
                self.assertFalse(set(header) & set(US_ONLY_COLS))
                self.assertEqual({r["country"] for r in rows}, {"CA"})
                self.assertEqual([r["ca_province_code"] for r in rows],
                                 ["ON", "ON", "QC"])

    def test_canada_and_outside_file_is_canada_shape(self):
        for pure in MODES:
            with self.subTest(pure=pure):
                summary, header, rows = self._run(self.CAN + self.OUT, pure)
                self.assertEqual(summary["column_set"], "ca")
                self.assertFalse(set(header) & set(US_ONLY_COLS))
                self.assertEqual(header[-19:], CA_ONLY_FILE_FIELDS)

    def test_mixed_file_has_both_sets_with_per_row_values(self):
        names = ["cma", "us", "gap", "twin_qc", "overlap"]
        for pure in MODES:
            for fmt in ("csv", "json"):
                with self.subTest(pure=pure, fmt=fmt):
                    summary, header, rows = self._run(names, pure, fmt)
                    self.assertEqual(summary["column_set"], "us+ca")
                    self.assertEqual(header[-25:], US_FILE_FIELDS + CA)
                    by_id = {r["id"]: r for r in rows}
                    blank = ("", None)
                    for n in ("us", "overlap"):
                        self.assertEqual(by_id[n]["country"], "US")
                        self.assertEqual(by_id[n]["state"], "ZZ")
                        self.assertTrue(all(by_id[n][k] in blank for k in CA))
                    for n in ("cma", "twin_qc"):
                        self.assertEqual(by_id[n]["country"], "CA")
                        self.assertNotIn(by_id[n]["ca_province_code"], blank)
                        self.assertTrue(all(by_id[n][k] in blank
                                            for k in US_ONLY_COLS))
                    self.assertEqual(by_id["gap"]["country"], "OUTSIDE_US")

    def test_unresolvable_rows_alone_follow_the_us_shape(self):
        src = os.path.join(self.tmp.name, "bad.csv")
        with open(src, "w", newline="") as f:
            f.write("id,latitude,longitude\na,,\nb,x,y\n")
        out = os.path.join(self.tmp.name, "bad_out.csv")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            summary = geo_enricher.enrich(src, self.py_dir, out,
                                          force_pure_python=True)
        self.assertEqual(summary["column_set"], "us")
        with open(out, newline="") as f:
            self.assertEqual(csv.DictReader(f).fieldnames,
                             ["id", "latitude", "longitude"] + US_FILE_FIELDS)

    @unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
    def test_input_column_named_like_an_omitted_column_is_left_alone(self):
        src = os.path.join(self.tmp.name, "coll.csv")
        with open(src, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "latitude", "longitude", "state"])
            w.writerow(["cma", SYN["cma"][0], SYN["cma"][1], "KEEP"])
        out = os.path.join(self.tmp.name, "coll_out.csv")
        _enrich_quiet(src, self.gp_dir, out)
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["state"], "KEEP")
        self.assertEqual(rows[0]["country"], "CA")


# ---------------------------------------------------------------------------
# Real data.
# ---------------------------------------------------------------------------

class RealCanadaDataTestCase(real_data.RealDataTestCase):
    """Needs geopandas, the US county shapefile and all five Canada layers
    built by build_canada_boundaries.py at the boundary location."""

    REQUIRES = (real_data.US_COUNTY_SHP,) + real_data.canada_layers()
    REQUIRES_GEOPANDAS = True


# name: (lat, lon, country, province, cma code or None, fsa first letter or None)
REAL_CA = [
    ("Toronto CN Tower", 43.6426, -79.3871, "ON", "535", "M"),
    ("Montreal Place Ville Marie", 45.5017, -73.5693, "QC", "462", "H"),
    ("Vancouver Canada Place", 49.2888, -123.1111, "BC", "933", "V"),
    ("Calgary City Hall", 51.0453, -114.0581, "AB", "825", "T"),
    ("Halifax City Hall", 44.6488, -63.5752, "NS", "205", "B"),
    ("Winnipeg The Forks", 49.8875, -97.1310, "MB", "602", "R"),
    ("St. John's City Hall", 47.5615, -52.7126, "NL", "001", "A"),
    ("Whitehorse", 60.7212, -135.0568, "YT", "990", "Y"),
    ("Yellowknife", 62.4540, -114.3718, "NT", "995", "X"),
    ("Iqaluit", 63.7467, -68.5170, "NU", None, "X"),
    # FSA letter pinned from the 2021 file at the first verified run (P, not K).
    ("Algonquin Park interior (rural)", 45.5800, -78.4000, "ON", None, "P"),
    ("Windsor Ouellette Ave", 42.3149, -83.0364, "ON", "559", "N"),
    ("Niagara Falls ON Clifton Hill", 43.0913, -79.0752, "ON", "539", "L"),
    ("Stanstead QC", 45.0110, -72.0950, "QC", None, "J"),
    ("Sault Ste. Marie ON", 46.5110, -84.3340, "ON", "590", "P"),
    ("Gatineau Museum of History", 45.4300, -75.7090, "QC", "505", "J"),
    ("Ottawa Parliament Hill", 45.4236, -75.7009, "ON", "505", "K"),
]
# The US border points and the SYNTHETIC Market each one's county is given. The
# county FIPS are real public Census codes; the Market codes and names are
# invented for these tests (602 on purpose, the code of Winnipeg, to exercise
# the country keyed collision handling).
REAL_US = [
    ("Detroit Renaissance Center", 42.3293, -83.0398, "MI", "9005"),
    ("Chicago Willis Tower", 41.8789, -87.6359, "IL", "602"),
    ("Niagara Falls NY", 43.0950, -79.0550, "NY", "9006"),
    ("Point Roberts WA", 48.9850, -123.0650, "WA", "9007"),
    ("Northwest Angle MN", 49.3450, -95.0600, "MN", "9008"),
    ("Derby Line VT", 45.0050, -72.0990, "VT", "9009"),
    ("Sault Ste. Marie MI", 46.4953, -84.3453, "MI", "9010"),
]
REAL_US_COUNTY_MARKET = {
    "26163": "9005", "17031": "602", "36063": "9006", "53073": "9007",
    "27077": "9008", "50019": "9009", "26033": "9010",
}


def _write_real_us_crosswalk(d: str) -> str:
    """Write the synthetic crosswalk for REAL_US into d, return its path."""
    path = os.path.join(d, "us_test_crosswalk.csv")
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["fips", "market_code", "market_name"])
        for fips, code in sorted(REAL_US_COUNTY_MARKET.items()):
            w.writerow([fips, code, f"EXAMPLE MARKET {code}"])
    return path


def _real_us_crosswalk(cls) -> str:
    """The synthetic crosswalk for REAL_US, written into a temporary directory
    removed when the test class ends."""
    tmp = tempfile.TemporaryDirectory()
    cls.addClassCleanup(tmp.cleanup)
    return _write_real_us_crosswalk(tmp.name)


REAL_WATER = [
    ("Lake Erie open water", 42.2000, -81.2000),
    ("Lake Ontario open water", 43.6000, -77.8000),
    ("Strait of Juan de Fuca", 48.2700, -123.8000),
]


class RealCanadaTest(RealCanadaDataTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        pts = ([(n, la, lo) for n, la, lo, *_ in REAL_CA]
               + [(n, la, lo) for n, la, lo, *_ in REAL_US]
               + list(REAL_WATER))
        raw = geo_enricher.assign_geopandas(
            [{"idx": i, "lat": la, "lon": lo} for i, (_n, la, lo) in enumerate(pts)],
            cls.real_dir, _real_us_crosswalk(cls))
        cls.out = {n: raw[i] for i, (n, _la, _lo) in enumerate(pts)}

    def test_canadian_points(self):
        for name, _la, _lo, prov, cma, fsa in REAL_CA:
            g = self.out[name]
            with self.subTest(point=name):
                self.assertEqual(g["country"], "CA")
                self.assertEqual(g["ca_province_code"], prov)
                self.assertEqual(g["ca_province_uid"][:2],
                                 {v[0]: k for k, v in geolib.CA_PROVINCES.items()}[prov])
                self.assertEqual(g["ca_cd_uid"][:2], g["ca_province_uid"])
                self.assertEqual(g["ca_csd_uid"][:4], g["ca_cd_uid"])
                self.assertEqual(g["ca_fsa"][0], fsa)
                self.assertEqual(g["ca_cma_code"], cma)
                self.assertEqual(g["market_code"], cma)
                self.assertEqual(g["market_name"], g["ca_cma_name"])
                self.assertIsNone(g["state"])
                self.assertIsNone(g["county_fips"])

    def test_known_names(self):
        self.assertEqual(self.out["Toronto CN Tower"]["ca_csd_name"], "Toronto")
        self.assertEqual(self.out["Winnipeg The Forks"]["ca_cma_name"], "Winnipeg")
        self.assertEqual(self.out["Ottawa Parliament Hill"]["market_name"],
                         "Ottawa - Gatineau")
        self.assertEqual(self.out["Gatineau Museum of History"]["market_name"],
                         "Ottawa - Gatineau")

    def test_us_border_points_stay_us(self):
        for name, _la, _lo, state, market in REAL_US:
            g = self.out[name]
            with self.subTest(point=name):
                self.assertEqual((g["country"], g["state"], g["market_code"]),
                                 ("US", state, market))
                self.assertTrue(all(g[k] is None for k in CA))

    def test_602_collision_kept_apart_by_country(self):
        chi, wpg = self.out["Chicago Willis Tower"], self.out["Winnipeg The Forks"]
        self.assertEqual(chi["market_code"], wpg["market_code"])
        self.assertNotEqual(geolib.market_key(chi["country"], chi["market_code"]),
                            geolib.market_key(wpg["country"], wpg["market_code"]))

    def test_water_is_outside_us(self):
        for name, _la, _lo in REAL_WATER:
            g = self.out[name]
            with self.subTest(point=name):
                self.assertEqual(g["country"], "OUTSIDE_US")
                self.assertTrue(all(g[k] is None for k in CA))

    def test_market_province_columns_from_the_reference(self):
        ref = geolib.load_canada_market_reference(self.real_dir)
        for name, _la, _lo, _prov, cma, _fsa in REAL_CA:
            g = self.out[name]
            with self.subTest(point=name):
                if cma is None:
                    self.assertIsNone(g["ca_cma_provinces"])
                    self.assertIsNone(g["ca_cma_primary_province"])
                    continue
                self.assertEqual(g["market_name"], ref[cma]["name"])
                self.assertNotIn(" part", g["market_name"])
                self.assertEqual(g["ca_cma_provinces"], ref[cma]["provinces"])
                self.assertEqual(g["ca_cma_primary_province"], ref[cma]["primary"])
        for name in ("Ottawa Parliament Hill", "Gatineau Museum of History"):
            g = self.out[name]
            self.assertEqual((g["ca_cma_provinces"], g["ca_cma_primary_province"]),
                             ("ON, QC", "ON"))
        g = self.out["Toronto CN Tower"]
        self.assertEqual((g["ca_cma_provinces"], g["ca_cma_primary_province"]),
                         ("ON", "ON"))


def _real_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "name", "latitude", "longitude", "region_hint", "market"])
        for i, (name, la, lo) in enumerate(rows):
            w.writerow([f"p{i:02d}", name, la, lo, "XX", "999"])


class RealFileCountryMixTest(RealCanadaDataTestCase):
    """A US only, a Canada only and a mixed US and Canada file, end to end
    through enrich() on the real layers."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.crosswalk = _real_us_crosswalk(cls)

    CA_ROWS = [(n, la, lo) for n, la, lo, *_ in REAL_CA]
    US_ROWS = [(n, la, lo) for n, la, lo, *_ in REAL_US]

    def _run(self, rows):
        with tempfile.TemporaryDirectory() as t:
            src, out = os.path.join(t, "in.csv"), os.path.join(t, "out.csv")
            _real_csv(src, rows)
            summary, printed = _enrich_quiet(src, self.real_dir, out,
                                              market_crosswalk=self.crosswalk)
            with open(out, newline="") as f:
                reader = csv.DictReader(f)
                got = list(reader)
                header = reader.fieldnames
        want = {"us": geo_enricher.GEO_FIELDS,
                "ca": CA_ONLY_FILE_FIELDS,
                "us+ca": geo_enricher.ALL_FIELDS}[summary["column_set"]]
        self.assertEqual(header, ["id", "name", "latitude", "longitude",
                                  "region_hint", "market"] + want)
        return {r["name"]: r for r in got}, summary, printed

    def test_us_only_file(self):
        rows, summary, printed = self._run(self.US_ROWS)
        self.assertEqual(summary["column_set"], "us")
        self.assertEqual(summary["resolved_us"], len(self.US_ROWS))
        self.assertEqual(summary["resolved_ca"], 0)
        self.assertIsNone(summary["canada_warning"])
        for name, *_ in self.US_ROWS:
            self.assertEqual(rows[name]["country"], "US")
            self.assertFalse(set(CA) & set(rows[name]))

    def test_canada_only_file(self):
        rows, summary, printed = self._run(self.CA_ROWS)
        self.assertEqual(summary["column_set"], "ca")
        for name, *_ in self.CA_ROWS:
            self.assertFalse(set(geo_enricher.US_ONLY_FIELDS) & set(rows[name]))
        self.assertEqual(summary["resolved_ca"], len(self.CA_ROWS))
        self.assertEqual(summary["resolved_us"], 0)
        self.assertEqual(summary["canada_layer"], "present")
        self.assertEqual(summary["ca_partial"], 0)
        self.assertNotIn("WARNING: Canada", printed)
        for name, _la, _lo, prov, cma, _fsa in REAL_CA:
            r = rows[name]
            self.assertEqual((r["country"], r["ca_province_code"], r["market_code"]),
                             ("CA", prov, cma or ""))

    def test_mixed_file_matches_single_country_runs(self):
        mixed = []
        for i in range(max(len(self.CA_ROWS), len(self.US_ROWS))):
            mixed += self.CA_ROWS[i:i + 1] + self.US_ROWS[i:i + 1]
        mixed += REAL_WATER
        rows, summary, _ = self._run(mixed)
        self.assertEqual(summary["resolved_us"], len(self.US_ROWS))
        self.assertEqual(summary["resolved_ca"], len(self.CA_ROWS))
        self.assertEqual(summary["outside_us"], len(REAL_WATER))
        self.assertEqual(summary["per_market"]["US:602"], 1)
        self.assertEqual(summary["per_market"]["CA:602"], 1)
        us_rows, _, _ = self._run(self.US_ROWS)
        ca_rows, _, _ = self._run(self.CA_ROWS)
        self.assertEqual(summary["column_set"], "us+ca")
        geo = geo_enricher.ALL_FIELDS
        for name in us_rows:
            # Every geographic column the US only run has, same value in the
            # mixed run; the Canada columns, which that run lacks, are blank.
            us_geo = [k for k in us_rows[name] if k in geo]
            self.assertEqual({k: rows[name][k] for k in us_geo},
                             {k: us_rows[name][k] for k in us_geo}, name)
            self.assertTrue(all(rows[name][k] == "" for k in CA), name)
        for name in ca_rows:
            ca_geo = [k for k in ca_rows[name] if k in geo]
            self.assertEqual({k: rows[name][k] for k in ca_geo},
                             {k: ca_rows[name][k] for k in ca_geo}, name)
            self.assertTrue(all(rows[name][k] == "" for k in
                                geo_enricher.US_ONLY_FIELDS), name)
        for name, *_ in REAL_WATER:
            self.assertEqual(rows[name]["country"], "OUTSIDE_US")


# ---------------------------------------------------------------------------
# Geometry repair.
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
class CanadaReadReductionTest(unittest.TestCase):
    """The two read reductions of load_canada_layers and the enricher give the
    same result as reading everything: the province layer built from the
    census division read when the two share their geometry files, and the
    Canada layers left unread when no point lies within their extent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        _build(self.d, gp=True)
        self.pts = [(SYN[n][1], SYN[n][0]) for n in SYN]

    def tearDown(self):
        self.tmp.cleanup()

    def _province_as_cd_geometry(self, names=None):
        """Rewrite the province layer as build_canada_boundaries.py does when
        the source has no province file: the census division geometry, each
        row carrying its province attributes."""
        import geopandas as gpd

        names = names or {"35": ("Ontario", "Ontario"), "24": ("Quebec", "Québec")}
        cd = gpd.read_file(geolib.canada_layer_path(self.d, "lcd_000b21a_e"))
        pr = gpd.GeoDataFrame(
            {"PRUID": list(cd["PRUID"]),
             "PRENAME": [names[u][0] for u in cd["PRUID"]],
             "PRFNAME": [names[u][1] for u in cd["PRUID"]]},
            geometry=cd.geometry.values, crs=cd.crs)
        pr.to_file(geolib.canada_layer_path(self.d, "lpr_000b21a_e"),
                   driver="ESRI Shapefile", encoding="UTF-8")

    def _assert_layers_equal(self, got, want):
        self.assertEqual(list(got), list(want))
        for name in want:
            with self.subTest(layer=name):
                self.assertEqual(list(got[name].columns), list(want[name].columns))
                self.assertEqual(list(got[name].index), list(want[name].index))
                self.assertEqual(got[name].crs, want[name].crs)
                cols = [c for c in want[name].columns if c != "geometry"]
                self.assertEqual(got[name][cols].values.tolist(),
                                 want[name][cols].values.tolist())
                self.assertEqual(list(got[name].geometry.to_wkb()),
                                 list(want[name].geometry.to_wkb()))

    def test_shared_province_read_equals_the_separate_read(self):
        self._province_as_cd_geometry()
        self.assertTrue(store.same_object(
            geolib.canada_layer_path(self.d, "lpr_000b21a_e"),
            geolib.canada_layer_path(self.d, "lcd_000b21a_e")))
        self.assertEqual(geolib._province_names_if_cd_geometry(self.d),
                         {"35": ("Ontario", "Ontario"), "24": ("Quebec", "Québec")})
        for pts in (None, self.pts, [self.pts[0]]):
            shared = geolib.load_canada_layers(self.d, pts)
            with mock.patch.object(geolib, "_province_names_if_cd_geometry",
                                   return_value=None):
                separate = geolib.load_canada_layers(self.d, pts)
            self._assert_layers_equal(shared, separate)

    def test_province_layer_with_its_own_geometry_is_read_separately(self):
        # The fixture's province layer has two province polygons, not the
        # census division geometry, so the read is never shared.
        self.assertIsNone(geolib._province_names_if_cd_geometry(self.d))
        layers = geolib.load_canada_layers(self.d)
        self.assertEqual(sorted(layers["lpr_000b21a_e"]["PRUID"]), ["24", "35"])

    def test_two_names_for_one_province_are_never_shared(self):
        import geopandas as gpd

        self._province_as_cd_geometry()
        path = geolib.canada_layer_path(self.d, "lpr_000b21a_e")
        pr = gpd.read_file(path)
        pr.loc[0, "PRENAME"] = "Ontario West"
        pr.to_file(path, driver="ESRI Shapefile", encoding="UTF-8")
        self.assertIsNone(geolib._province_names_if_cd_geometry(self.d))

    def test_extent_test(self):
        near = dict(zip(SYN, geolib.could_be_in_canada(self.d, self.pts)))
        for n in ("cma", "offshore", "us"):
            self.assertIn(n, near)
        self.assertTrue(near["cma"])
        self.assertFalse(near["offshore"])
        self.assertEqual(geolib.could_be_in_canada(self.d, []), [])

    def test_extent_unreadable_keeps_every_point(self):
        with mock.patch.object(geolib, "canada_layer_bounds",
                               side_effect=OSError("unreadable")):
            self.assertEqual(geolib.could_be_in_canada(self.d, self.pts),
                             [True] * len(self.pts))

    def test_no_canada_read_for_points_outside_every_extent(self):
        pts = [{"idx": 0, "lat": SYN["offshore"][0], "lon": SYN["offshore"][1]}]
        want = geo_enricher.assign_geopandas(pts, self.d)
        with mock.patch.object(geolib, "load_canada_layers",
                               side_effect=AssertionError("read")) as load:
            got = geo_enricher.assign_geopandas(pts, self.d)
        load.assert_not_called()
        self.assertEqual(got, want)
        self.assertEqual(got[0]["country"], "OUTSIDE_US")


class RepairGeometriesTest(unittest.TestCase):
    @unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
    def test_bowtie_repaired_to_two_lobes_valid_untouched(self):
        import geopandas as gpd
        from shapely.geometry import Point, Polygon, box

        bowtie = Polygon([(0, 0), (2, 2), (2, 0), (0, 2), (0, 0)])
        ok = box(5, 5, 6, 6)
        s = gpd.GeoSeries([bowtie, ok])
        self.assertFalse(s.is_valid[0])
        fixed, n = geolib.repair_geometries(s)
        self.assertEqual(n, 1)
        self.assertTrue(fixed.is_valid.all())
        self.assertIn(fixed[0].geom_type, ("Polygon", "MultiPolygon"))
        self.assertAlmostEqual(fixed[0].area, 2.0)
        self.assertTrue(fixed[0].contains(Point(0.2, 1.0)))   # left lobe
        self.assertTrue(fixed[0].contains(Point(1.8, 1.0)))   # right lobe
        self.assertIs(fixed[1], s[1])

    @unittest.skipUnless(HAS_GP, "geopandas/shapely not importable in this interpreter")
    def test_build_repairs_and_points_in_repaired_csd_resolve(self):
        """A census subdivision with a self intersecting ring, run through the
        build's reader and then the enricher: points in both lobes of the
        repaired polygon get that subdivision."""
        import geopandas as gpd
        from shapely.geometry import Polygon
        import build_canada_boundaries as bcb

        with tempfile.TemporaryDirectory() as t:
            d = os.path.join(t, "b")
            os.makedirs(d)
            _build(d, gp=True)
            # Replace CSD 3501001 (lon -10..-5, lat 9.99..20) with a bowtie
            # over the same box, written as a raw source file and read back
            # through the build's own reader.
            bow = Polygon([(-10, 9.99), (-5, 20), (-5, 9.99), (-10, 20),
                           (-10, 9.99)])
            src = os.path.join(t, "src")
            os.makedirs(src)
            csd = gpd.read_file(geolib.canada_layer_path(d, "lcsd000b21a_e"))
            csd.loc[csd["CSDUID"] == "3501001", "geometry"] = bow
            raw = os.path.join(src, "lcsd000b21a_e.shp")
            csd.to_file(raw, driver="ESRI Shapefile", encoding="UTF-8")
            self.assertEqual(int((~gpd.read_file(raw).is_valid).sum()), 1)
            repaired = bcb._read_layer(raw, "lcsd000b21a_e")
            self.assertTrue(repaired.is_valid.all())
            bcb._write_layer(repaired, d, "lcsd000b21a_e", 0.0)
            pts = [{"idx": 0, "lat": 15.0, "lon": -9.5},   # left lobe
                   {"idx": 1, "lat": 15.0, "lon": -5.5}]   # right lobe
            out = geo_enricher.assign_geopandas(pts, d)
        for i in (0, 1):
            self.assertEqual((out[i]["country"], out[i]["ca_csd_uid"]),
                             ("CA", "3501001"), i)


class RealRepairedGeometryTest(RealCanadaDataTestCase):
    """For every feature the Statistics Canada source file carries with an
    invalid geometry, a point inside its repaired polygon in the built layer
    resolves to that feature (or, where repaired features of one layer share
    the point, to the lowest unique id among them)."""

    def test_points_inside_repaired_polygons(self):
        import geopandas as gpd
        import build_canada_boundaries as bcb

        # The Statistics Canada source shapefiles: GEOAPPEND_CANADA_SOURCE_DIR
        # (a local directory or an s3:// URI), else statcan_source at the
        # boundary location (real_data.canada_source).
        source = real_data.canada_source()
        checked = {}
        for name in ("lcd_000b21a_e", "lcsd000b21a_e", "lfsa000b21a_e",
                     "lcma000b21a_e"):
            path = bcb.find_source(source, name)
            if not path:
                self.fail(f"Statistics Canada source {name}.shp not under "
                          f"{source}")
            fields, uid = geolib.CA_LAYERS[name]
            # The source is read once here and not kept in memory.
            src = store.read_file(path, cache=False)
            bad = set(src.loc[~src.is_valid, uid].astype(str))
            del src
            built = store.read_file(geolib.canada_layer_path(self.real_dir, name))
            built[uid] = built[uid].astype(str)
            self.assertTrue(built.is_valid.all(), f"{name} has invalid geometry")
            target = built[built[uid].isin(bad)]
            # One point per invalid source feature: a point on the surface of
            # its largest repaired part, so it lies inside the polygon.
            reps = []
            for _, row in target.iterrows():
                g = row.geometry
                part = max(getattr(g, "geoms", [g]), key=lambda p: p.area)
                reps.append((row[uid], part.representative_point()))
            pts = gpd.GeoSeries([p for _u, p in reps], crs=built.crs).to_crs(
                "EPSG:4326")
            raw = geo_enricher.assign_geopandas(
                [{"idx": i, "lat": p.y, "lon": p.x} for i, p in enumerate(pts)],
                self.real_dir)
            col = {"lcd_000b21a_e": "ca_cd_uid", "lcsd000b21a_e": "ca_csd_uid",
                   "lfsa000b21a_e": "ca_fsa", "lcma000b21a_e": "ca_cma_code"}[name]
            for i, (want, _p) in enumerate(reps):
                with self.subTest(layer=name, feature=want):
                    self.assertEqual(raw[i]["country"], "CA")
                    self.assertEqual(raw[i][col], want)
            checked[name] = len(reps)
        self.assertGreater(sum(checked.values()), 0, checked)


if __name__ == "__main__":
    unittest.main()
