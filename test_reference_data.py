"""Integrity tests for the reference data in reference/.

reference/ holds the Canadian Market reference (canada_market_reference.csv,
Statistics Canada geography) and a small SYNTHETIC example of the county to
Market crosswalk a user supplies for the US (county_market_crosswalk_example.csv,
invented Market codes and names, only to show the format and to test with).
reference/MANIFEST.md records each file's SHA-256 and size; these tests fail
when reference/ is missing or a file no longer matches the manifest.

* The manifest matches the files, and the example crosswalk has the documented
  header, invented Market codes only, and zip grain rows.
* The loader reads the example, finds a crosswalk by name in the boundaries
  directory, honours an explicit path over that file, and with no crosswalk at
  all returns an empty crosswalk instead of failing.
"""

from __future__ import annotations

import csv
import hashlib
import os
import re
import tempfile
import unittest

import geolib

HERE = os.path.dirname(os.path.abspath(__file__))
REF_DIR = os.path.join(HERE, "reference")
MANIFEST = os.path.join(REF_DIR, "MANIFEST.md")
EXAMPLE = os.path.join(REF_DIR, "county_market_crosswalk_example.csv")
REF_FILES = ("canada_market_reference.csv", "county_market_crosswalk_example.csv")
HEADER = ["fips", "county", "st", "market_code", "market_name", "zipcode"]


def _manifest_hashes() -> dict[str, str]:
    """{file name: sha256} read from the Files table of MANIFEST.md, rows of
    the form: | `reference/<name>` | `<64 hex>` | ..."""
    with open(MANIFEST, encoding="utf-8") as f:
        text = f.read()
    return {m.group(1): m.group(2) for m in re.finditer(
        r"\|\s*`reference/([^`]+)`\s*\|\s*`([0-9a-f]{64})`\s*\|", text)}


def _manifest_sizes() -> dict[str, int]:
    with open(MANIFEST, encoding="utf-8") as f:
        text = f.read()
    return {m.group(1): int(m.group(2).replace(",", "")) for m in re.finditer(
        r"\|\s*`reference/([^`]+)`\s*\|\s*`[0-9a-f]{64}`\s*\|\s*([\d,]+) bytes", text)}


class ReferenceIntegrityTests(unittest.TestCase):
    def test_reference_directory_and_manifest_exist(self):
        self.assertTrue(os.path.isdir(REF_DIR), "reference/ is missing")
        self.assertTrue(os.path.isfile(MANIFEST), "reference/MANIFEST.md is missing")
        for name in REF_FILES:
            self.assertTrue(os.path.isfile(os.path.join(REF_DIR, name)), f"reference/{name} is missing")

    def test_no_real_us_crosswalk_ships(self):
        self.assertEqual(sorted(n for n in os.listdir(REF_DIR) if n != "MANIFEST.md"),
                         sorted(REF_FILES))

    def test_sha256_and_size_match_manifest(self):
        hashes, sizes = _manifest_hashes(), _manifest_sizes()
        for name in REF_FILES:
            self.assertIn(name, hashes, f"MANIFEST.md has no SHA-256 row for {name}")
            with open(os.path.join(REF_DIR, name), "rb") as f:
                data = f.read()
            self.assertEqual(hashlib.sha256(data).hexdigest(), hashes[name],
                             f"{name} no longer matches its SHA-256 in MANIFEST.md")
            self.assertEqual(len(data), sizes[name], f"{name} size differs from MANIFEST.md")

    def test_example_header_and_synthetic_codes(self):
        with open(EXAMPLE, newline="", encoding="utf-8") as f:
            self.assertEqual(next(csv.reader(f)), HEADER)
        with open(EXAMPLE, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertGreater(len(rows), 0)
        for r in rows:
            self.assertRegex(r["market_code"], r"^90\d\d$", "example codes are invented 90xx values")
            self.assertTrue(r["market_name"].startswith("EXAMPLE MARKET "))
            self.assertTrue(r["zipcode"])


class ExampleCrosswalkLoaderTests(unittest.TestCase):
    def test_example_loads_one_market_per_county(self):
        cw = geolib.load_crosswalk(REF_DIR, crosswalk_path=EXAMPLE)
        self.assertEqual(cw["06037"]["market_code"], "9001")
        self.assertEqual(cw["06037"]["market_name"], "Example Market A")
        self.assertEqual(cw["17031"]["market_code"], "9004")
        self.assertEqual(cw["48113"]["market_code"], cw["48439"]["market_code"])
        for entry in cw.values():
            self.assertNotIn("split", entry)

    def test_reference_dir_is_not_searched_for_a_us_crosswalk(self):
        # the example is not named county_market_crosswalk.csv, so it is never picked up on its own
        self.assertIsNone(geolib.find_crosswalk(REF_DIR))
        self.assertEqual(geolib.load_crosswalk(REF_DIR), {})

    def test_empty_boundaries_dir_gives_empty_crosswalk(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(geolib.find_crosswalk(d))
            self.assertEqual(geolib.load_crosswalk(d), {})
            crosswalk, subdivisions, path = geolib.load_market_data(d)
            self.assertEqual((crosswalk, subdivisions, path), ({}, {}, None))

    def test_boundaries_dir_crosswalk_is_found_by_name(self):
        with tempfile.TemporaryDirectory() as d:
            with open(EXAMPLE, "rb") as src, open(
                    os.path.join(d, geolib.CROSSWALK_FILE), "wb") as dst:
                dst.write(src.read())
            self.assertEqual(geolib.find_crosswalk(d), os.path.join(d, geolib.CROSSWALK_FILE))
            self.assertEqual(geolib.load_crosswalk(d)["36061"]["market_code"], "9002")

    def test_explicit_path_beats_the_boundaries_dir_file(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, geolib.CROSSWALK_FILE), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["fips", "market_code", "market_name"])
                w.writerow(["06037", "9999", "OTHER"])
            self.assertEqual(geolib.load_crosswalk(d)["06037"]["market_code"], "9999")
            self.assertEqual(
                geolib.load_crosswalk(d, crosswalk_path=EXAMPLE)["06037"]["market_code"], "9001")


if __name__ == "__main__":
    unittest.main()
