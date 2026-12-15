# reference/ manifest

This directory holds the reference data that ships with geoappend. It contains no US Market data. The county to Market crosswalk for the US is supplied by the user (see `docs/county-to-market-crosswalk.md`). Do not edit these files by hand: `test_reference_data.py` and `test_canada_market_reference.py` fail when a file no longer matches the SHA-256 below.

## Files

| File | SHA-256 | Size | Rows |
|---|---|---|---|
| `reference/canada_market_reference.csv` | `7e03f641b046d98990569dd2111ebedcc466486570ea78f212787aaf97e9081f` | 5,581 bytes | 152 data rows (153 lines with the header), one per CMAUID, collapsed from the 156 parts of the Statistics Canada CMA layer |
| `reference/county_market_crosswalk_example.csv` | `3630b93dd82079abb78f7821451ac1821ab3dfd6ced1417562f68e3e6ed2de99` | 568 bytes | 9 data rows (10 lines with the header), SYNTHETIC |

### canada_market_reference.csv

- Source: Statistics Canada, 2021 Census cartographic boundary file for census metropolitan areas and census agglomerations (`lcma000b21a_e`), published under the Statistics Canada Open Licence, together with the Statistics Canada province and territory standard code translation table. It is public geography and holds no client data or personal data.
- Purpose: one row per Canadian Market (a CMA or a census agglomeration), with the list of provinces the Market covers and one primary province. `geo_enricher.py` reads it (`geolib.load_canada_market_reference`, boundary location first, then `reference/`) for every Canadian point inside a CMA or census agglomeration: `market_name` and `ca_cma_name` take `cmaName`, `ca_cma_provinces` takes `cmaProvincesCoverage` and `ca_cma_primary_province` takes `provinceReference`.
- Header: `cmaCode,cmaName,cmaType,cmaTypeCode,provinceReference,cmaProvincesCoverage,cmaLandAreaSqKm`, LF line endings, final newline, fields quoted only when needed.
- `cmaCode` is the Statistics Canada CMAUID, kept as the three digit text (`001`, `505`), so read it as a string. `cmaName` is one Market name with the bilingual part suffix removed (for example `Ottawa - Gatineau`, from `Ottawa - Gatineau (Ontario part / partie de l'Ontario)` and `Ottawa - Gatineau (partie du Québec / Quebec part)`); no other name is changed (`Greater Sudbury / Grand Sudbury` is the official name and stays). `cmaType` is `CMA` (code B, 42 Markets) or `CA` (code D, 105, and K, tracted CA, 9), with the Statistics Canada code in `cmaTypeCode`.
- `cmaProvincesCoverage` lists postal abbreviations separated by a comma and one space (`ON, QC`), the primary province first and the others in alphabetical order. 148 Markets list one province and 4 list two: 330 Campbellton (`NB, QC`), 502 Hawkesbury (`ON, QC`), 505 Ottawa - Gatineau (`ON, QC`) and 840 Lloydminster (`SK, AB`). Province abbreviations come from the Statistics Canada translation table (the SGC code equals the layer's PRUID).
- Primary province rule (`provinceReference`): the province holding the larger land area of the Market, the sum of the `LANDAREA` of its parts. `cmaLandAreaSqKm` is the Market's total `LANDAREA`, summed over its parts, in square kilometres.
- The build is a short script over the two Statistics Canada inputs (group the 156 parts by CMAUID, strip the part suffix, map PRUID to the postal code, rank provinces by summed land area). The script is not kept in this repository, and `test_canada_market_reference.py` re-derives the same facts from the two inputs when you place them under `statcan_source/` at the boundary location (or the local directory or `s3://` URI named by `GEOAPPEND_CANADA_SOURCE_DIR`).

### county_market_crosswalk_example.csv

- SYNTHETIC. The Market codes (9001 to 9004) and names (`EXAMPLE MARKET A` to `EXAMPLE MARKET D`) are invented for this repository and do not describe any real Market. The county FIPS codes, county names and zip codes are real public identifiers, used only so the example lines up with real Census counties: Los Angeles and Orange CA, New York and Kings NY, Dallas and Tarrant TX, and Cook IL.
- Its only purpose is to show the format and to give the tests and a quick demo something to read. It is not named `county_market_crosswalk.csv`, so the enricher never picks it up on its own: pass it with `--market-crosswalk reference/county_market_crosswalk_example.csv` to use it.
- Header: `"fips","county","st","market_code","market_name","zipcode"`, every field quoted, LF line endings, final newline. `fips` is the unpadded county FIPS (Los Angeles 6037 is 06037; the loader zero pads to 5).

## The crosswalk format you supply

A CSV with the columns `fips`, `market_code` and `market_name`, and optionally `county`, `st` and `zipcode`. One row per county is enough; zip grain files with many rows per county are fine, as the loader collapses repeated rows. Put it at `county_market_crosswalk.csv` at the boundary location or pass its path with `--market-crosswalk`. See `docs/county-to-market-crosswalk.md` for the full rules, including split counties and the optional town layer `county_market_subdivisions.geojson`.
