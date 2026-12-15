"""US regression: Canada support must leave every US output value unchanged.

The golden files under tests_fixtures/ were generated ONCE from the code as it
stood before Canada support, by running

    python test_us_regression.py --generate

on that unmodified code. Their whole purpose is to pin the pre-Canada
behaviour, so they are not regenerated to follow later changes. The only edits
made since are the Market column rename (market_code, market_name) and, in the
real boundary files, blanking those two columns, because the US Market
crosswalk is supplied by the user and none ships with this repository.

Each test enriches a fixed point set with the current code and asserts the
output file's bytes equal the golden file, unmodified. A file whose points are
all US carries no Canada column (geo_enricher.CA_FIELDS, which the code before Canada support did not
have), so no stripping is needed (country conditional output columns); the
test also asserts no Canada column appears in the header or on
any row.

* Synthetic: the two square fixture from test_geo_enricher, on the pure-Python
  backend and, when geopandas is importable, on the geopandas backend. Always
  runs (geopandas half skips without geopandas).
* Real: US Census shapefiles at the configured boundary location
  (boundary_store.default_base(): base_uri in geoappend.ini unless
  GEOAPPEND_BOUNDARIES_URI overrides it), geopandas backend, with no Market
  crosswalk supplied (the golden Market columns are blank). Skipped with a
  stated reason when the location cannot be reached, the shapefiles are
  absent, or the location holds its own county_market_crosswalk.csv.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import tempfile
import unittest

import boundary_store as store
import geo_enricher
import geolib
import test_geo_enricher as tge

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "tests_fixtures")
SYN_POINTS = os.path.join(FIX, "us_regression_synthetic_points.csv")
REAL_POINTS = os.path.join(FIX, "us_regression_real_points.csv")
BASE_FIELDS = list(geo_enricher.GEO_FIELDS)


REAL_SKIP: str | None = None


def _real_dir() -> str | None:
    """The configured boundary location when it holds the cb_2024 county
    shapefile and no crosswalk of its own, else None (with the reason in
    REAL_SKIP)."""
    global REAL_SKIP
    base, REAL_SKIP = store.configured()
    if base is None:
        return None
    REAL_SKIP = store.check(store.join(
        base, "cb_2024_us_county_500k", "cb_2024_us_county_500k.shp"))
    if REAL_SKIP:
        return None
    if store.isfile(store.join(base, geolib.CROSSWALK_FILE)):
        # the golden files pin blank Market columns
        REAL_SKIP = f"{base} holds its own {geolib.CROSSWALK_FILE}"
        return None
    return base


def _csv_to_json(src: str, dst: str) -> None:
    with open(src, newline="") as f:
        rows = list(csv.DictReader(f))
    with open(dst, "w") as f:
        json.dump(rows, f, indent=2)


def _canonical(output_path: str, input_path: str, fmt: str) -> tuple[bytes, list]:
    """(the output file's bytes exactly as written, list of Canada columns
    found in the output header or on any row).

    A file with no Canadian point carries no Canada column at all (the
    country conditional output rule), so the output needs no stripping to
    equal the pre-Canada golden."""
    records, fields, _fmt = geo_enricher.read_records(output_path)
    ca_fields = list(getattr(geo_enricher, "CA_FIELDS", []))
    ca_values = [(k, "<column present>") for k in ca_fields if k in fields]
    for r in records:
        for k in ca_fields:
            v = r.get(k)
            if v not in (None, ""):
                ca_values.append((k, v))
    with open(output_path, "rb") as f:
        return f.read(), ca_values


def _run(points_csv: str, boundaries_dir: str, fmt: str, pure: bool,
         work: str) -> tuple[bytes, list]:
    src = os.path.join(work, "in." + fmt)
    if fmt == "json":
        _csv_to_json(points_csv, src)
    else:
        with open(points_csv, "rb") as a, open(src, "wb") as b:
            b.write(a.read())
    out = os.path.join(work, "out." + fmt)
    geo_enricher.enrich(src, boundaries_dir, out, force_pure_python=pure)
    return _canonical(out, src, fmt)


def _cases():
    """(golden file name, points csv, kind, fmt, pure)."""
    cases = []
    for fmt in ("csv", "json"):
        cases.append((f"us_regression_synthetic_pure.{fmt}", SYN_POINTS,
                      "synthetic", fmt, True))
        cases.append((f"us_regression_synthetic_gp.{fmt}", SYN_POINTS,
                      "synthetic", fmt, False))
        cases.append((f"us_regression_real_gp.{fmt}", REAL_POINTS,
                      "real", fmt, False))
    return cases


def _boundaries_for(kind: str, pure: bool, work: str) -> str | None:
    if kind == "real":
        return _real_dir()
    d = os.path.join(work, "bnd")
    os.makedirs(d, exist_ok=True)
    tge.build_fixture(d)
    if not pure:
        tge.build_gp_fixture(d)
    return d


class USRegressionTest(unittest.TestCase):
    def _check(self, golden, points, kind, fmt, pure):
        if not pure and not tge.HAS_GEOPANDAS:
            self.skipTest("geopandas/shapely not importable in this interpreter")
        with tempfile.TemporaryDirectory() as work:
            bdir = _boundaries_for(kind, pure, work)
            if bdir is None:
                self.skipTest(f"real US boundaries unavailable: {REAL_SKIP}")
            got, ca_values = _run(points, bdir, fmt, pure, work)
        with open(os.path.join(FIX, golden), "rb") as f:
            want = f.read()
        self.assertEqual(got, want, f"{golden}: US output changed")
        self.assertEqual(ca_values, [], f"{golden}: Canada columns set on US rows")


def _make_test(case):
    def test(self):
        self._check(*case)
    return test


for _case in _cases():
    _name = "test_" + _case[0].replace(".", "_")
    setattr(USRegressionTest, _name, _make_test(_case))


def generate() -> int:
    """Write the golden files. Run ONLY on code before Canada support."""
    for golden, points, kind, fmt, pure in _cases():
        if not pure and not tge.HAS_GEOPANDAS:
            print(f"skip {golden}: no geopandas")
            continue
        with tempfile.TemporaryDirectory() as work:
            bdir = _boundaries_for(kind, pure, work)
            if bdir is None:
                print(f"skip {golden}: no real boundaries")
                continue
            got, _ = _run(points, bdir, fmt, pure, work)
        with open(os.path.join(FIX, golden), "wb") as f:
            f.write(got)
        print(f"wrote {golden} ({len(got)} bytes)")
    return 0


if __name__ == "__main__":
    if "--generate" in sys.argv:
        sys.exit(generate())
    unittest.main()
