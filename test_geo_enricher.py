"""Tests for the coordinate geo-attributes enricher.

These tests build a tiny SYNTHETIC boundary fixture (two square states, each
with one square county, plus a Market crosswalk) entirely in a temp directory,
so they run with no downloads and exercise the pure-Python ray cast backend
even when geopandas is not installed. No real geographic data and no client
data are used.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

import geolib
import geo_enricher

HERE = os.path.dirname(os.path.abspath(__file__))
HAS_GEOPANDAS = geo_enricher._has_geopandas()


def _square(min_lon, min_lat, max_lon, max_lat):
    return {
        "type": "Polygon",
        "coordinates": [[
            [min_lon, min_lat], [max_lon, min_lat],
            [max_lon, max_lat], [min_lon, max_lat], [min_lon, min_lat],
        ]],
    }


def _write_geojson(path, feats):
    doc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"code": code, "name": name},
         "geometry": geom}
        for code, name, geom in feats
    ]}
    with open(path, "w") as f:
        json.dump(doc, f)


def _tempdir(test: unittest.TestCase) -> str:
    """A fresh temporary directory removed when the test ends, pass or fail."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return tmp.name


def build_fixture(d: str) -> None:
    """Two states: ZZ (FIPS 90) covers lon[-10,0]xlat[0,10], YY (FIPS 91)
    covers lon[0,10]xlat[0,10]. One county each, with a Market crosswalk."""
    _write_geojson(os.path.join(d, "states.geojson"), [
        ("ZZ", "Zedland", _square(-10, 0, 0, 10)),
        ("YY", "Yonland", _square(0, 0, 10, 10)),
    ])
    _write_geojson(os.path.join(d, "counties.geojson"), [
        ("90001", "Zed County, ZZ", _square(-10, 0, 0, 10)),
        ("91001", "Yon County, YY", _square(0, 0, 10, 10)),
    ])
    with open(os.path.join(d, "county_market_crosswalk.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["fips", "market_code", "market_name", "zip"])
        w.writerow(["90001", "500", "ZED METRO", "00001"])
        w.writerow(["91001", "501", "YON METRO", "00002"])


def build_gp_fixture(d: str, swap_county_order: bool = False) -> None:
    """Adds Census-shapefile-shaped layers (states/counties/zctas/places) to
    the SAME boundaries dir build_fixture() already populated with the
    GeoJSON + crosswalk fixture, using the IDENTICAL ZZ/YY two-square
    geometry the pure-Python fixture uses. This lets backend-agreement tests
    compare geopandas and pure-Python assignment on the same footprint, and
    lets the tie-break tests exercise the point (0.0, 5.0), which sits
    exactly on the shared edge between county 90001 (Zed County, ZZ) and
    county 91001 (Yon County, YY).

    swap_county_order builds the counties layer with its two rows in the
    opposite order, to test whether the tie-break winner depends on
    sjoin's input row order (it must not; see geo_enricher._dedup_sjoin).

    Requires geopandas; only call this from tests gated on HAS_GEOPANDAS.
    """
    import geopandas as gpd
    from shapely.geometry import box

    zz = box(-10, 0, 0, 10)
    yy = box(0, 0, 10, 10)

    states = gpd.GeoDataFrame(
        {"STATEFP": ["90", "91"], "STUSPS": ["ZZ", "YY"],
         "NAME": ["Zedland", "Yonland"]},
        geometry=[zz, yy], crs="EPSG:4326")

    county_rows = [("90", "90001", "Zed County, ZZ", zz),
                   ("91", "91001", "Yon County, YY", yy)]
    if swap_county_order:
        county_rows = list(reversed(county_rows))
    counties = gpd.GeoDataFrame(
        {"STATEFP": [r[0] for r in county_rows],
         "GEOID": [r[1] for r in county_rows],
         "NAME": [r[2] for r in county_rows]},
        geometry=[r[3] for r in county_rows], crs="EPSG:4326")

    # ZCTAs offset off the shared county boundary so zip resolution can be
    # exercised on interior points without itself straddling a tie.
    zctas = gpd.GeoDataFrame(
        {"ZCTA5CE20": ["00001", "00002"]},
        geometry=[box(-10, 0, -1, 10), box(1, 0, 10, 10)], crs="EPSG:4326")

    places = gpd.GeoDataFrame(
        {"NAME": ["Zed City", "Yon City"]},
        geometry=[box(-8, 2, -6, 4), box(2, 2, 4, 4)], crs="EPSG:4326")

    for sub, gdf in (
        ("cb_2024_us_state_500k", states),
        ("cb_2024_us_county_500k", counties),
        ("cb_2020_us_zcta520_500k", zctas),
        ("cb_2024_us_place_500k", places),
    ):
        sub_dir = os.path.join(d, sub)
        os.makedirs(sub_dir, exist_ok=True)
        gdf.to_file(os.path.join(sub_dir, sub + ".shp"))


class ColumnDetectionTest(unittest.TestCase):
    def test_detects_trusted_and_ignores_geo(self):
        cols = ["Venue ID", "Venue Name", "Latitude", "Longitude",
                "City", "State", "Zip", "Market", "County", "Address", "Notes"]
        m = geolib.detect_columns(cols)
        self.assertEqual(m["id"], "Venue ID")
        self.assertEqual(m["name"], "Venue Name")
        self.assertEqual(m["lat"], "Latitude")
        self.assertEqual(m["lon"], "Longitude")
        for ignored in ("City", "State", "Zip", "Market", "County", "Address"):
            self.assertIn(ignored, m["ignored_geo_columns"])
        self.assertNotIn("Notes", m["ignored_geo_columns"])

    def test_id_optional(self):
        m = geolib.detect_columns(["latitude", "longitude", "created_at"],
                                  require_id=False)
        self.assertIsNone(m["id"])
        self.assertEqual(m["lat"], "latitude")

    def test_requires_lat_lon(self):
        with self.assertRaises(ValueError):
            geolib.detect_columns(["id", "name"], require_id=False)


class AssignmentTest(unittest.TestCase):
    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)

    def test_full_geo_assignment_pure_python(self):
        # point at (-5, 5) is in state ZZ / county 90001 / Market 500
        pts = [{"idx": 0, "lat": 5.0, "lon": -5.0}]
        out = geo_enricher.assign_pure_python(pts, self.dir)[0]
        self.assertEqual(out["country"], "US")
        self.assertEqual(out["state"], "ZZ")
        self.assertEqual(out["state_fips"], "90")
        self.assertEqual(out["county_fips"], "90001")
        self.assertEqual(out["county_name"], "Zed County, ZZ")
        self.assertEqual(out["market_code"], "500")
        self.assertEqual(out["market_name"], "Zed Metro")
        self.assertEqual(out["_geo_source"], "pip")

    def test_outside_us(self):
        # point far outside both state squares
        pts = [{"idx": 0, "lat": 80.0, "lon": 80.0}]
        out = geo_enricher.assign_pure_python(pts, self.dir)[0]
        self.assertEqual(out["country"], "OUTSIDE_US")
        self.assertIsNone(out["state"])
        self.assertIsNone(out["county_fips"])
        self.assertEqual(out["_geo_source"], "pip")


class UserSuppliedCrosswalkTest(unittest.TestCase):
    """The US Market crosswalk is optional and supplied by the user."""

    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)
        self.cw = os.path.join(self.dir, "county_market_crosswalk.csv")
        # a second crosswalk kept outside the boundaries directory
        self.other_dir = _tempdir(self)
        self.other = os.path.join(self.other_dir, "mine.csv")
        with open(self.other, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["fips", "market_code", "market_name"])
            w.writerow(["90001", "9001", "EXAMPLE MARKET A"])
        self.inp = os.path.join(self.other_dir, "in.csv")
        with open(self.inp, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "lat", "lon"])
            w.writerow(["A1", "5.0", "-5.0"])
            w.writerow(["A2", "5.0", "5.0"])

    def _enrich(self, boundaries, **kw):
        import contextlib
        import io
        out = os.path.join(self.other_dir, "out.csv")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            geo_enricher.enrich(self.inp, boundaries, out, force_pure_python=True, **kw)
        with open(out, newline="") as f:
            return list(csv.DictReader(f)), buf.getvalue()

    def test_no_crosswalk_blank_market_and_one_warning(self):
        os.remove(self.cw)
        rows, text = self._enrich(self.dir)
        self.assertEqual([r["county_fips"] for r in rows], ["90001", "91001"])
        for r in rows:
            self.assertEqual(r["market_code"], "")
            self.assertEqual(r["market_name"], "")
            self.assertEqual(r["country"], "US")
        self.assertEqual(text.count("no county to Market crosswalk was supplied"), 1)

    def test_crosswalk_in_boundaries_dir_gives_no_warning(self):
        rows, text = self._enrich(self.dir)
        self.assertEqual(rows[0]["market_code"], "500")
        self.assertNotIn("crosswalk was supplied", text)

    def test_explicit_path_overrides_the_boundaries_dir_file(self):
        rows, text = self._enrich(self.dir, market_crosswalk=self.other)
        self.assertEqual(rows[0]["market_code"], "9001")
        self.assertEqual(rows[0]["market_name"], "Example Market A")
        self.assertEqual(rows[1]["market_code"], "")  # county 91001 is not in it
        self.assertNotIn("crosswalk was supplied", text)

    def test_explicit_path_works_with_no_file_in_boundaries_dir(self):
        os.remove(self.cw)
        rows, text = self._enrich(self.dir, market_crosswalk=self.other)
        self.assertEqual(rows[0]["market_code"], "9001")
        self.assertNotIn("crosswalk was supplied", text)

    def test_missing_explicit_path_raises(self):
        with self.assertRaises(FileNotFoundError):
            geolib.find_crosswalk(self.dir, os.path.join(self.dir, "nope.csv"))

    def test_crosswalk_missing_required_column_raises(self):
        with open(self.other, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["fips", "market_code"])
            w.writerow(["90001", "9001"])
        with self.assertRaises(ValueError):
            geolib.load_crosswalk(self.dir, crosswalk_path=self.other)

    def test_cli_option(self):
        out = os.path.join(self.other_dir, "cli_out.csv")
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "geo_enricher.py"),
             "--input", self.inp, "--boundaries-dir", self.dir, "--output", out,
             "--pure-python", "--market-crosswalk", self.other],
            capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["market_code"], "9001")


class RoundTripTest(unittest.TestCase):
    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)

    def _csv_input(self):
        path = os.path.join(self.dir, "in.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "name", "lat", "lon", "city", "state", "notes"])
            w.writerow(["A1", "Alpha", "5.0", "-5.0", "WRONGCITY", "WRONGSTATE", "n1"])
            w.writerow(["A2", "Beta", "5.0", "5.0", "WRONGCITY2", "WRONGSTATE2", "n2"])
            w.writerow(["A3", "Gamma", "80.0", "80.0", "", "", "n3"])
            w.writerow(["A4", "NoCoord", "", "", "", "", "n4"])
        return path

    def test_csv_round_trip_preserves_and_appends(self):
        inp = self._csv_input()
        out = os.path.join(self.dir, "out.csv")
        summary = geo_enricher.enrich(inp, self.dir, out, force_pure_python=True)
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
        # original columns preserved (including the ignored geo columns, kept as data)
        for col in ("id", "name", "lat", "lon", "city", "state", "notes"):
            self.assertIn(col, rows[0])
        # geo columns appended
        for col in geo_enricher.GEO_FIELDS:
            self.assertIn(col, rows[0])
        # NOTE: an input 'state' column collides with the derived 'state' field.
        # The appended derived values overwrite it; that is the trust principle
        # in action (derived geography wins). Verify the derived value:
        self.assertEqual(rows[0]["state"], "ZZ")
        self.assertEqual(rows[0]["county_fips"], "90001")
        self.assertEqual(rows[0]["market_code"], "500")
        # second row -> YY
        self.assertEqual(rows[1]["state"], "YY")
        self.assertEqual(rows[1]["market_code"], "501")
        # third row outside US
        self.assertEqual(rows[2]["country"], "OUTSIDE_US")
        # fourth row missing coords -> passed through, null geo
        self.assertEqual(rows[3]["id"], "A4")
        self.assertEqual(rows[3]["country"], "")
        self.assertEqual(rows[3]["notes"], "n4")
        # original non-colliding column data preserved verbatim
        self.assertEqual(rows[0]["notes"], "n1")
        self.assertEqual(rows[0]["name"], "Alpha")
        # summary
        self.assertEqual(summary["total_rows"], 4)
        self.assertEqual(summary["valid_coords"], 3)
        self.assertEqual(summary["skipped_missing_coords"], 1)
        self.assertEqual(summary["resolved_us"], 2)
        self.assertEqual(summary["outside_us"], 1)
        self.assertIn("city", summary["mapping"]["ignored_geo_columns"])

    def test_json_round_trip(self):
        path = os.path.join(self.dir, "in.json")
        with open(path, "w") as f:
            json.dump([
                {"id": "A1", "name": "Alpha", "lat": 5.0, "lon": -5.0, "extra": 1},
                {"id": "A2", "name": "Beta", "lat": 5.0, "lon": 5.0, "extra": 2},
            ], f)
        out = os.path.join(self.dir, "out.json")
        summary = geo_enricher.enrich(path, self.dir, out, force_pure_python=True)
        self.assertEqual(summary["format"], "json")
        with open(out) as f:
            recs = json.load(f)
        self.assertEqual(recs[0]["extra"], 1)
        self.assertEqual(recs[0]["state"], "ZZ")
        self.assertEqual(recs[0]["market_code"], "500")
        self.assertEqual(recs[0]["_geo_source"], "pip")
        self.assertEqual(recs[1]["state"], "YY")


class MissingCoordTest(unittest.TestCase):
    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)

    def test_missing_lat_lon_does_not_crash(self):
        path = os.path.join(self.dir, "in.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "lat", "lon"])
            w.writerow(["A1", "", ""])
            w.writerow(["A2", "notanumber", "5.0"])
            w.writerow(["A3", "5.0", "-5.0"])
        out = os.path.join(self.dir, "out.csv")
        summary = geo_enricher.enrich(path, self.dir, out, force_pure_python=True)
        self.assertEqual(summary["skipped_missing_coords"], 2)
        self.assertEqual(summary["valid_coords"], 1)


@unittest.skipUnless(HAS_GEOPANDAS, "geopandas/shapely not importable in this interpreter")
class GeopandasAssignmentTest(unittest.TestCase):
    """Correctness for assign_geopandas against the same synthetic ZZ/YY
    fixture the pure-Python backend tests use, built as Census-shapefile-
    shaped layers via build_gp_fixture."""

    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)
        build_gp_fixture(self.dir)

    def test_full_geo_assignment_geopandas(self):
        # interior point, clear of the ZZ/YY county boundary and clear of
        # the zcta/place fixture edges too
        pts = [{"idx": 0, "lat": 3.0, "lon": -7.0}]
        out = geo_enricher.assign_geopandas(pts, self.dir)[0]
        self.assertEqual(out["country"], "US")
        self.assertEqual(out["state"], "ZZ")
        self.assertEqual(out["state_fips"], "90")
        self.assertEqual(out["county_fips"], "90001")
        self.assertEqual(out["county_name"], "Zed County, ZZ")
        self.assertEqual(out["market_code"], "500")
        self.assertEqual(out["market_name"], "Zed Metro")
        self.assertEqual(out["zip"], "00001")
        self.assertEqual(out["city"], "Zed City")
        self.assertEqual(out["_geo_source"], "pip")

    def test_outside_us_geopandas(self):
        pts = [{"idx": 0, "lat": 80.0, "lon": 80.0}]
        out = geo_enricher.assign_geopandas(pts, self.dir)[0]
        self.assertEqual(out["country"], "OUTSIDE_US")
        self.assertIsNone(out["state"])
        self.assertIsNone(out["county_fips"])
        self.assertEqual(out["_geo_source"], "pip")

    def test_point_outside_zcta_and_place_leaves_those_null(self):
        # inside county ZZ, but in the lon gap between the two zcta boxes
        # and well clear of the place box: zip/city should resolve to null
        # rather than crash or misattribute.
        pts = [{"idx": 0, "lat": 8.0, "lon": -0.5}]
        out = geo_enricher.assign_geopandas(pts, self.dir)[0]
        self.assertEqual(out["county_fips"], "90001")
        self.assertIsNone(out["zip"])
        self.assertIsNone(out["city"])


@unittest.skipUnless(HAS_GEOPANDAS, "geopandas/shapely not importable in this interpreter")
class BackendAgreementTest(unittest.TestCase):
    """The geopandas and pure-Python backends must agree on every field the
    pure-Python backend resolves at all (zip/city are geopandas-only, so
    excluded), on the same fixture, for interior (non-boundary) points."""

    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)
        build_gp_fixture(self.dir)

    def test_backends_agree_on_shared_fields(self):
        pts = [
            {"idx": 0, "lat": 3.0, "lon": -7.0},   # interior ZZ
            {"idx": 1, "lat": 3.0, "lon": 7.0},    # interior YY
            {"idx": 2, "lat": 80.0, "lon": 80.0},  # outside US
        ]
        gp = geo_enricher.assign_geopandas(pts, self.dir)
        pp = geo_enricher.assign_pure_python(pts, self.dir)
        shared_fields = ["country", "state", "state_fips", "county_fips",
                         "county_name", "market_code", "market_name"]
        for idx in (0, 1, 2):
            for f in shared_fields:
                self.assertEqual(
                    gp[idx][f], pp[idx][f],
                    f"backend disagreement on idx={idx} field={f}: "
                    f"geopandas={gp[idx][f]!r} pure-python={pp[idx][f]!r}")


@unittest.skipUnless(HAS_GEOPANDAS, "geopandas/shapely not importable in this interpreter")
class BoundaryTieBreakTest(unittest.TestCase):
    """Characterizes and pins the sjoin dedup tie-break (geo_enricher.py's
    _dedup_sjoin). assign_geopandas's county join
    uses predicate="intersects", so a point sitting exactly on a shared
    boundary edge between two polygons matches BOTH of them; the point
    (0.0, 5.0) in the ZZ/YY fixture sits exactly on the shared edge between
    county 90001 (Zed County, ZZ) and county 91001 (Yon County, YY).

    The fix makes this deterministic: the surviving match is always the
    LOWEST GEOID among the tied candidates (a documented, arbitrary-but-
    stable rule, not an attempt to pick the "true" polygon for an
    inherently ambiguous boundary point), independent of the row order the
    input boundary layer happens to be built in.
    """

    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)
        build_gp_fixture(self.dir)

    def test_boundary_point_resolves_to_lowest_geoid_deterministically(self):
        pts = [{"idx": 0, "lat": 5.0, "lon": 0.0}]
        first = geo_enricher.assign_geopandas(pts, self.dir)[0]
        self.assertEqual(first["county_fips"], "90001")
        self.assertEqual(first["market_code"], "500")
        for _ in range(20):
            out = geo_enricher.assign_geopandas(pts, self.dir)[0]
            self.assertEqual(out["county_fips"], first["county_fips"])
            self.assertEqual(out["market_code"], first["market_code"])

    def test_tiebreak_independent_of_input_boundary_row_order(self):
        # A second fixture dir with the counties layer built in the
        # OPPOSITE row order (91001 before 90001). If the tie-break depended
        # on sjoin's plan/row order rather than the documented GEOID rule,
        # this would flip the winner. It must not.
        swapped_dir = _tempdir(self)
        build_fixture(swapped_dir)
        build_gp_fixture(swapped_dir, swap_county_order=True)
        pts = [{"idx": 0, "lat": 5.0, "lon": 0.0}]
        out = geo_enricher.assign_geopandas(pts, swapped_dir)[0]
        self.assertEqual(out["county_fips"], "90001")


class CrossProcessDeterminismPurePythonTest(unittest.TestCase):
    """Cross-process determinism digest for the pure-Python ray-cast
    backend: N fresh child processes call
    the backend with identical arguments; a mismatch in the resulting
    SHA-256 digest is a genuine failure, not a soft finding."""

    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)

    def test_cross_process_digest_pure_python(self):
        snippet = '''
import sys, json, hashlib
sys.path.insert(0, %r)
import geo_enricher
pts = [{"idx": 0, "lat": 5.0, "lon": -5.0},
       {"idx": 1, "lat": 5.0, "lon": 5.0},
       {"idx": 2, "lat": 80.0, "lon": 80.0}]
out = geo_enricher.assign_pure_python(pts, %r)
payload = json.dumps(out, sort_keys=True)
sys.stdout.write(hashlib.sha256(payload.encode("utf-8")).hexdigest())
''' % (HERE, self.dir)
        digests = []
        for _ in range(5):
            proc = subprocess.run([sys.executable, "-c", snippet],
                                  capture_output=True, text=True,
                                  env=dict(os.environ, PYTHONHASHSEED=""))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            digests.append(proc.stdout.strip())
        self.assertEqual(len(set(digests)), 1,
                         f"pure-python backend digest not stable across processes: {digests}")


@unittest.skipUnless(HAS_GEOPANDAS, "geopandas/shapely not importable in this interpreter")
class CrossProcessDeterminismGeopandasTest(unittest.TestCase):
    """Cross-process determinism digest for the geopandas backend, the same
    pattern, exercised over interior points AND the boundary
    tie point (0.0, 5.0) together, so the tie-break fix is covered by the
    same hard cross-process assertion, not just the same-process repeats in
    BoundaryTieBreakTest."""

    def setUp(self):
        self.dir = _tempdir(self)
        build_fixture(self.dir)
        build_gp_fixture(self.dir)

    def test_cross_process_digest_geopandas(self):
        snippet = '''
import sys, json, hashlib
sys.path.insert(0, %r)
import geo_enricher
pts = [{"idx": 0, "lat": 3.0, "lon": -7.0},
       {"idx": 1, "lat": 3.0, "lon": 7.0},
       {"idx": 2, "lat": 5.0, "lon": 0.0},
       {"idx": 3, "lat": 80.0, "lon": 80.0}]
out = geo_enricher.assign_geopandas(pts, %r)
payload = json.dumps(out, sort_keys=True)
sys.stdout.write(hashlib.sha256(payload.encode("utf-8")).hexdigest())
''' % (HERE, self.dir)
        digests = []
        for _ in range(5):
            proc = subprocess.run([sys.executable, "-c", snippet],
                                  capture_output=True, text=True,
                                  env=dict(os.environ, PYTHONHASHSEED=""))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            digests.append(proc.stdout.strip())
        self.assertEqual(len(set(digests)), 1,
                         f"geopandas backend digest not stable across processes: {digests}")


if __name__ == "__main__":
    unittest.main()
