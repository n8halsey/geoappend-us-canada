"""Tests for county-equivalents the original crosswalk did not know
(Connecticut's 2022 planning regions, Alaska's renamed and split census
areas, Oglala Lakota SD) and for town level Market resolution of split
county-equivalents.

Two layers:

* Synthetic tests (always run): a tiny fixture with one whole county and one
  county-equivalent split across two Markets by two towns.
* Real boundary tests (run against the configured boundary location,
  boundary_store.default_base(), when it holds the GeoJSONs
  build_boundaries.py writes, skipped with the reason otherwise): known Connecticut and Texas points resolve to the right county
  and to the SYNTHETIC Market that a crosswalk written by the test assigns
  that county. No real Market code or name is used anywhere in this file.
"""

from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest

import boundary_store as store
import geolib
import geo_enricher

# The configured boundary location (base_uri in geoappend.ini unless
# GEOAPPEND_BOUNDARIES_URI overrides it), the same one every real-data suite
# reads.
REAL_DIR, REAL_GEOJSON_SKIP = store.configured()
if REAL_DIR:
    REAL_GEOJSON_SKIP = (store.check(store.join(REAL_DIR, "states.geojson"))
                         or store.check(store.join(REAL_DIR, "counties.geojson")))


def _square(min_lon, min_lat, max_lon, max_lat):
    return {"type": "Polygon", "coordinates": [[
        [min_lon, min_lat], [max_lon, min_lat], [max_lon, max_lat],
        [min_lon, max_lat], [min_lon, min_lat]]]}


def build_split_fixture(d: str, with_subdivisions: bool = True) -> None:
    """State 09 spans lon 0..4. County 09001 (lon 0..2) is whole, Market 9001.
    County-equivalent 09190 (lon 2..4) is split: town West (lon 2..3) is in
    Market 9001, town East (lon 3..4) is in Market 9002. The codes and names
    are invented."""
    def fc(feats):
        return {"type": "FeatureCollection", "features": feats}

    with open(os.path.join(d, "states.geojson"), "w") as f:
        json.dump(fc([{"type": "Feature", "properties": {"code": "CT", "name": "Connecticut"},
                       "geometry": _square(0, 0, 4, 2)}]), f)
    with open(os.path.join(d, "counties.geojson"), "w") as f:
        json.dump(fc([
            {"type": "Feature", "properties": {"code": "09001", "name": "Fairfield, CT"},
             "geometry": _square(0, 0, 2, 2)},
            {"type": "Feature", "properties": {"code": "09190", "name": "Western Connecticut, CT"},
             "geometry": _square(2, 0, 4, 2)}]), f)
    with open(os.path.join(d, "county_market_crosswalk.csv"), "w", newline="") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL)
        w.writerow(["fips", "county", "st", "market_code", "market_name", "zipcode"])
        w.writerow(["9001", "Fairfield", "CT", "9001", "EXAMPLE MARKET A", "06901"])
        w.writerow(["9190", "Western Connecticut", "CT", "9001", "EXAMPLE MARKET A", "06901"])
        w.writerow(["9190", "Western Connecticut", "CT", "9002", "EXAMPLE MARKET B", "06776"])
    if with_subdivisions:
        with open(os.path.join(d, geolib.SUBDIVISIONS_FILE), "w") as f:
            json.dump(fc([
                {"type": "Feature", "properties": {
                    "county_code": "09190", "code": "0919000001", "name": "West",
                    "market_code": "9001", "market_name": "EXAMPLE MARKET A"},
                 "geometry": _square(2, 0, 3, 2)},
                {"type": "Feature", "properties": {
                    "county_code": "09190", "code": "0919000002", "name": "East",
                    "market_code": "9002", "market_name": "EXAMPLE MARKET B"},
                 "geometry": _square(3, 0, 4, 1.5)}]), f)


class SplitCountyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_split_county_without_town_layer_still_raises(self):
        build_split_fixture(self.dir, with_subdivisions=False)
        with self.assertRaises(ValueError):
            geolib.load_crosswalk(self.dir)

    def test_split_county_is_marked_not_guessed(self):
        build_split_fixture(self.dir)
        cw = geolib.load_crosswalk(self.dir)
        self.assertEqual(cw["09190"], {"market_code": None, "market_name": None, "split": True})
        self.assertEqual(cw["09001"]["market_code"], "9001")

    def test_points_resolve_by_town(self):
        build_split_fixture(self.dir)
        pts = [{"idx": 0, "lon": 1.0, "lat": 1.0},   # whole county 09001
               {"idx": 1, "lon": 2.5, "lat": 1.0},   # town West
               {"idx": 2, "lon": 3.5, "lat": 1.0},   # town East
               {"idx": 3, "lon": 3.6, "lat": 1.8}]   # in 09190, in no town: nearest centroid East
        out = geo_enricher.assign_pure_python(pts, self.dir)
        self.assertEqual((out[0]["county_fips"], out[0]["market_code"]), ("09001", "9001"))
        self.assertEqual((out[1]["county_fips"], out[1]["market_code"]), ("09190", "9001"))
        self.assertEqual((out[1]["market_name"]), "Example Market A")
        self.assertEqual((out[2]["county_fips"], out[2]["market_code"]), ("09190", "9002"))
        self.assertEqual(out[2]["market_name"], "Example Market B")
        self.assertEqual(out[3]["market_code"], "9002")

    def test_resolve_market_unknown_county_is_null(self):
        build_split_fixture(self.dir)
        cw = geolib.load_crosswalk(self.dir)
        subs = geolib.load_market_subdivisions(self.dir)
        self.assertEqual(geolib.resolve_market("99999", 0, 0, cw, subs), (None, None))
        self.assertEqual(geolib.resolve_market(None, 0, 0, cw, subs), (None, None))


# County FIPS -> (SYNTHETIC Market code, name) for the real point tests. The
# Connecticut counties and Dallas County are real county FIPS (public Census
# codes); the Market codes and names are invented for these tests. The two
# split Connecticut planning regions (09140, 09190) are left out, because
# their town layer needs real town geometry; the synthetic tests above
# cover split counties.
REAL_TEST_CROSSWALK = {
    "09110": ("9002", "EXAMPLE MARKET B"),
    "09120": ("9001", "EXAMPLE MARKET A"),
    "09130": ("9002", "EXAMPLE MARKET B"),
    "09150": ("9002", "EXAMPLE MARKET B"),
    "09160": ("9002", "EXAMPLE MARKET B"),
    "09170": ("9002", "EXAMPLE MARKET B"),
    "09180": ("9002", "EXAMPLE MARKET B"),
    "48113": ("9003", "EXAMPLE MARKET C"),
}


def write_real_test_crosswalk(d: str) -> str:
    """Write REAL_TEST_CROSSWALK to d and return the file's path."""
    path = os.path.join(d, "real_test_crosswalk.csv")
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["fips", "market_code", "market_name"])
        for fips, (code, name) in sorted(REAL_TEST_CROSSWALK.items()):
            w.writerow([fips, code, name])
    return path


@unittest.skipIf(REAL_GEOJSON_SKIP,
                 f"boundary GeoJSONs built by build_boundaries.py not available: "
                 f"{REAL_GEOJSON_SKIP}")
class RealBoundaryTests(unittest.TestCase):
    POINTS = [
        # name, lat, lon, expected county GEOID
        ("Stamford", 41.0534, -73.5387, "09190"),
        ("Danbury", 41.3948, -73.4540, "09190"),
        ("Norwalk", 41.1177, -73.4082, "09190"),
        ("New Milford", 41.5770, -73.4085, "09190"),
        ("Bridgeport", 41.1792, -73.1894, "09120"),
        ("Shelton", 41.3165, -73.0932, "09140"),
        ("Waterbury", 41.5582, -73.0515, "09140"),
        ("Hartford", 41.7658, -72.6734, "09110"),
        ("New Haven", 41.3083, -72.9279, "09170"),
        ("New London", 41.3557, -72.0995, "09180"),
        ("Torrington", 41.8007, -73.1212, "09160"),
        ("Willimantic (Windham town, Southeastern region)", 41.7107, -72.2081, "09180"),
        ("Putnam", 41.9151, -71.9090, "09150"),
        ("Middletown", 41.5623, -72.6506, "09130"),
        ("Dallas", 32.7767, -96.7970, "48113"),
    ]

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cw = write_real_test_crosswalk(tmp.name)
        pts = [{"idx": i, "lat": p[1], "lon": p[2]} for i, p in enumerate(cls.POINTS)]
        cls.out = geo_enricher.assign_pure_python(pts, REAL_DIR, cw)

    def test_known_points_resolve_to_expected_county_and_market(self):
        for i, (name, _lat, _lon, county) in enumerate(self.POINTS):
            with self.subTest(name=name):
                self.assertEqual(self.out[i]["county_fips"], county)
                want = REAL_TEST_CROSSWALK.get(county, (None, None))[0]
                self.assertEqual(self.out[i]["market_code"], want)


REAL_SHP_SKIP = (store.check(store.join(
    REAL_DIR, "cb_2024_us_county_500k", "cb_2024_us_county_500k.shp"))
    if REAL_DIR else REAL_GEOJSON_SKIP)


def _shapefile_dir():
    """The configured boundary location when it holds the real Census
    shapefiles, or None (reason in REAL_SHP_SKIP)."""
    return None if REAL_SHP_SKIP else REAL_DIR


try:
    import geopandas  # noqa: F401
    import shapely  # noqa: F401
    _HAS_GEOPANDAS = True
except Exception:
    _HAS_GEOPANDAS = False


@unittest.skipUnless(_HAS_GEOPANDAS and _shapefile_dir(),
                     "needs geopandas and the real Census shapefiles at the "
                     f"boundary location ({REAL_SHP_SKIP or 'geopandas missing'})")
class RealShapefileMarketTests(unittest.TestCase):
    """The full fidelity geopandas path on the real cb_2024 shapefiles, with a
    SYNTHETIC crosswalk written by the test and passed as market_crosswalk."""

    POINTS = RealBoundaryTests.POINTS

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cw = write_real_test_crosswalk(tmp.name)
        pts = [{"idx": i, "lat": p[1], "lon": p[2]} for i, p in enumerate(cls.POINTS)]
        cls.out = geo_enricher.assign_geopandas(pts, _shapefile_dir(), cw)

    def test_known_points_resolve_to_expected_county_and_market(self):
        for i, (name, _lat, _lon, county) in enumerate(self.POINTS):
            with self.subTest(name=name):
                self.assertEqual(self.out[i]["country"], "US")
                self.assertEqual(self.out[i]["county_fips"], county)
                want = REAL_TEST_CROSSWALK.get(county, (None, None))
                self.assertEqual(self.out[i]["market_code"], want[0])
                self.assertEqual(self.out[i]["market_name"],
                                 want[1].title() if want[1] else None)


@unittest.skipUnless(_HAS_GEOPANDAS and _shapefile_dir(),
                     "needs geopandas and the real Census shapefiles at the "
                     f"boundary location ({REAL_SHP_SKIP or 'geopandas missing'})")
class RealBuildBoundariesTest(unittest.TestCase):
    """build_boundaries.py reads its sources in place from the boundary
    location and writes only to the caller's output directory (here a temp
    directory removed when the test ends, pass or fail)."""

    def test_build_from_boundary_location_into_temp_dir(self):
        import contextlib
        import io

        import build_boundaries

        argv = []
        # The Market dissolve reads the 2021 county shapefile; with it present
        # the synthetic crosswalk gives exactly one Market whose county
        # (48113) is in the 2021 file, the Connecticut planning regions being
        # absent from it.
        with_markets = store.exists(store.join(
            REAL_DIR, "cb_2021_us_county_500k", "cb_2021_us_county_500k.shp"))
        with tempfile.TemporaryDirectory() as tmp, \
                tempfile.TemporaryDirectory() as out:
            if with_markets:
                argv = ["--market-crosswalk", write_real_test_crosswalk(tmp)]
            with contextlib.redirect_stdout(io.StringIO()):
                rc = build_boundaries.main(["--output-dir", out] + argv)
            self.assertEqual(rc, 0)
            want = ["counties.geojson", "states.geojson"]
            if with_markets:
                want.insert(1, "markets.geojson")
            got = sorted(n for n in os.listdir(out) if n.endswith(".geojson"))
            self.assertEqual(got, want)
            docs = {}
            for name in got:
                path = os.path.join(out, name)
                self.assertLessEqual(os.path.getsize(path), build_boundaries.MAX_BYTES)
                with open(path) as f:
                    docs[name] = json.load(f)["features"]
        self.assertGreater(len(docs["counties.geojson"]), 3200)
        self.assertGreaterEqual(len(docs["states.geojson"]), 50)
        if with_markets:
            self.assertEqual([ft["properties"]["code"] for ft in docs["markets.geojson"]],
                             ["9003"])


class BuildOutputLocalTest(unittest.TestCase):
    """build_boundaries.py refuses an s3:// output directory before it reads
    anything, so this runs with no boundary location."""

    def test_output_dir_must_be_local(self):
        import contextlib
        import io

        import build_boundaries

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                build_boundaries.main(["--output-dir", "s3://example-bucket/out"])


if __name__ == "__main__":
    unittest.main()
