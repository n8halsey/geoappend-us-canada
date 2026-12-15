"""Integrity tests for reference/canada_market_reference.csv.

The file holds one Market per Statistics Canada CMA or CA (CMAUID), built from
the 156 parts of the 2021 CMA and CA cartographic boundary layer
(lcma000b21a_e) and the Statistics Canada province and territory code
translation table. A Market that crosses a province line
is stored in the layer as one part per province, each name carrying a
bilingual part suffix such as "(Ontario part / partie de l'Ontario)"; the
reference collapses those parts to one row, strips the suffix, lists every
province in a states list format ("ON, QC") and names a primary
province (the one holding the larger land area).

Always run: the file exists, matches its SHA-256 and size in MANIFEST.md, has
the documented header, unique codes, no part suffix in any name, and a
provinces list that is well formed with the primary province in it.
Run when the Statistics Canada source files can be reached, locally or at an
s3:// URI read in place through boundary_store (needs geopandas): 156 parts collapse
to the expected row count, every Market lists exactly the provinces its parts
fall in, CMAUIDs 330, 502, 505 and 840 each list both provinces, and the
primary province is the one with the larger land area.
"""

from __future__ import annotations

import csv
import hashlib
import os
import re
import unittest

import boundary_store as store

try:  # geopandas is only needed to read the CMA layer's attribute table
    import geopandas  # noqa: F401
    HAS_GP = True
except Exception:  # pragma: no cover - environment without geopandas
    HAS_GP = False

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.join(HERE, "reference", "canada_market_reference.csv")
MANIFEST = os.path.join(HERE, "reference", "MANIFEST.md")
# Where the Statistics Canada source files are looked for: the directory or
# s3:// URI named by GEOAPPEND_CANADA_SOURCE_DIR, else statcan_source at the
# configured boundary location. It holds the lcma000b21a_e shapefile and the
# province and territory code translation table (columns "SGC Code" and
# "Alpha Code"), each directly under it or one directory level down.
CMA_NAME = "lcma000b21a_e.shp"
TRANSLATION_NAME = "canada-province-territory-standard-code-translation-table.csv"


def _source_dir() -> tuple[str | None, str | None]:
    """(source directory, None), or (None, reason) when none is configured."""
    env = os.environ.get("GEOAPPEND_CANADA_SOURCE_DIR")
    if env:
        return env, None
    base, reason = store.configured()
    if base is None:
        return None, reason
    return store.join(base, "statcan_source"), None


def _find(src: str, name: str) -> str | None:
    """<src>/<name>, or <src>/<any>/<name>, else None."""
    direct = store.join(src, name)
    if store.isfile(direct):
        return direct
    if not store.isdir(src):
        return None
    for sub in store.listdir(src):
        p = store.join(src, sub, name)
        if store.isfile(p):
            return p
    return None
HEADER = ["cmaCode", "cmaName", "cmaType", "cmaTypeCode", "provinceReference",
          "cmaProvincesCoverage", "cmaLandAreaSqKm"]
PART_SUFFIX = re.compile(r"\((?=[^()]*\b(?:part|partie)\b)[^()]*\)", re.IGNORECASE)
POSTAL = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
MULTI_PROVINCE = {"330": {"NB", "QC"}, "502": {"ON", "QC"}, "505": {"ON", "QC"}, "840": {"AB", "SK"}}


def _read_ref() -> list[dict]:
    with open(REF, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


class CanadaMarketReferenceFileTests(unittest.TestCase):
    def test_file_matches_manifest(self):
        with open(MANIFEST, encoding="utf-8") as f:
            text = f.read()
        m = re.search(r"\|\s*`reference/canada_market_reference\.csv`\s*\|\s*`([0-9a-f]{64})`\s*\|\s*([\d,]+) bytes", text)
        self.assertIsNotNone(m, "MANIFEST.md has no row for canada_market_reference.csv")
        with open(REF, "rb") as f:
            data = f.read()
        self.assertEqual(hashlib.sha256(data).hexdigest(), m.group(1))
        self.assertEqual(len(data), int(m.group(2).replace(",", "")))

    def test_header_and_unique_codes(self):
        with open(REF, newline="", encoding="utf-8") as f:
            self.assertEqual(next(csv.reader(f)), HEADER)
        rows = _read_ref()
        codes = [r["cmaCode"] for r in rows]
        self.assertEqual(len(codes), len(set(codes)), "a CMAUID appears on more than one row")
        for r in rows:
            self.assertRegex(r["cmaCode"], r"^\d{3}$")
            self.assertIn(r["cmaType"], {"CMA", "CA"})
            self.assertIn(r["cmaTypeCode"], {"B", "D", "K"})

    def test_no_name_carries_a_part_suffix(self):
        for r in _read_ref():
            name = r["cmaName"]
            self.assertFalse(PART_SUFFIX.search(name), f"{r['cmaCode']} name keeps a part suffix: {name!r}")
            self.assertNotIn("(", name, f"{r['cmaCode']} name has a parenthesis: {name!r}")
            self.assertEqual(name, name.strip())
            self.assertTrue(name)

    def test_province_list_format_and_primary(self):
        for r in _read_ref():
            provs = r["cmaProvincesCoverage"].split(", ")
            self.assertTrue(set(provs) <= POSTAL, f"{r['cmaCode']}: {provs}")
            self.assertEqual(len(provs), len(set(provs)))
            self.assertEqual(provs[0], r["provinceReference"], "primary province is listed first")
            self.assertEqual(provs[1:], sorted(provs[1:]), "other provinces follow in alphabetical order")


def _layer_files() -> tuple[str | None, str | None, str | None]:
    """(CMA shapefile, translation table, None), or (None, None, reason)."""
    if not HAS_GP:
        return None, None, "geopandas not importable in this interpreter"
    src, reason = _source_dir()
    if src is None:
        return None, None, reason
    try:
        cma, table = _find(src, CMA_NAME), _find(src, TRANSLATION_NAME)
    except Exception as err:  # credentials, network, access, boto3 missing
        return None, None, f"{src} is not reachable ({type(err).__name__}: {err})"
    if cma is None or table is None:
        return None, None, (f"{CMA_NAME} or {TRANSLATION_NAME} not under {src} "
                            f"(set GEOAPPEND_CANADA_SOURCE_DIR)")
    return cma, table, None


CMA_SHP, TRANSLATION, LAYER_SKIP = _layer_files()


@unittest.skipIf(LAYER_SKIP, f"Statistics Canada source not available: {LAYER_SKIP}")
class CanadaMarketReferenceAgainstLayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parts = store.read_file(CMA_SHP, ignore_geometry=True)
        with store.open_text(TRANSLATION, newline="", encoding="utf-8-sig") as f:
            cls.sgc = {r["SGC Code"]: r["Alpha Code"] for r in csv.DictReader(f)}
        cls.ref = {r["cmaCode"]: r for r in _read_ref()}

    def test_156_parts_collapse_to_one_row_per_cmauid(self):
        self.assertEqual(len(self.parts), 156)
        expected = set(self.parts["CMAUID"])
        self.assertEqual(len(expected), 152)
        self.assertEqual(set(self.ref), expected)
        self.assertEqual(len(self.ref), 152)

    def test_every_market_lists_every_province_its_parts_fall_in(self):
        for uid, grp in self.parts.groupby("CMAUID"):
            expected = {self.sgc[p] for p in grp["PRUID"]}
            listed = self.ref[uid]["cmaProvincesCoverage"].split(", ")
            self.assertEqual(set(listed), expected, f"CMAUID {uid}")
            self.assertEqual(len(listed), len(expected))

    def test_the_four_cross_province_markets_list_both_provinces(self):
        multi = {u for u, r in self.ref.items() if ", " in r["cmaProvincesCoverage"]}
        self.assertEqual(multi, set(MULTI_PROVINCE))
        for uid, provs in MULTI_PROVINCE.items():
            self.assertEqual(set(self.ref[uid]["cmaProvincesCoverage"].split(", ")), provs)
            self.assertEqual(len(self.parts[self.parts["CMAUID"] == uid]), 2)

    def test_primary_province_holds_the_larger_land_area(self):
        for uid, grp in self.parts.groupby("CMAUID"):
            area: dict[str, float] = {}
            for p, a in zip(grp["PRUID"], grp["LANDAREA"]):
                area[self.sgc[p]] = area.get(self.sgc[p], 0.0) + float(a)
            self.assertEqual(self.ref[uid]["provinceReference"], max(area, key=area.get), f"CMAUID {uid}")

    def test_names_equal_layer_names_with_the_suffix_removed(self):
        for uid, grp in self.parts.groupby("CMAUID"):
            stripped = {re.sub(r"\s*\([^()]*\b(?:part|partie)\b[^()]*\)\s*$", "", n, flags=re.IGNORECASE).strip()
                        for n in grp["CMANAME"]}
            self.assertEqual(stripped, {self.ref[uid]["cmaName"]}, f"CMAUID {uid}")


if __name__ == "__main__":
    unittest.main()
