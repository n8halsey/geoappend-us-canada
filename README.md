# geoappend

A standalone tool that takes any file of coordinate bearing records, assigns
full US and Canadian geographic attributes to every record by point in
polygon, and writes the original records back out with the geographic columns
appended. CSV in gives CSV out, JSON in gives JSON out. A file may mix US and
Canadian records.

For example, these three rows of `sample-inputs/advertising_screens_demo.csv`:

| Venue ID | Venue Name | Latitude | Longitude |
|---|---|---|---|
| SCR-SD-001 | Gaslamp Bulletin | 32.7110 | -117.1605 |
| SCR-PHX-002 | Tempe Digital | 33.4255 | -111.9400 |
| SCR-LA-001 | Sunset Bulletin | 34.0900 | -118.3617 |

come back with these columns added, along with the others listed under "What
it appends":

| Venue ID | country | state | county_fips | county_name | zip | city |
|---|---|---|---|---|---|---|
| SCR-SD-001 | US | CA | 06073 | San Diego | 92101 | San Diego |
| SCR-PHX-002 | US | AZ | 04013 | Maricopa | 85281 | Tempe |
| SCR-LA-001 | US | CA | 06037 | Los Angeles | 90046 | West Hollywood |

## Requirements

Python 3.10 or later and the packages in `requirements.txt`
(`pip install -r requirements.txt`). geopandas (with shapely and pyogrio) is a
listed requirement: it is the full fidelity backend for the US and the only
backend that resolves Canada below the province. Without it the tool still
runs on its pure-Python fallback, with the reduced detail described below.

## The trust principle

The only inputs this tool trusts are a unique id, an optional name, and
latitude and longitude. Any geographic columns that happen to be in the input
(city, state, zip, market, county, address, and similar) are ignored for
assignment, and the tool reports which ones it ignored. Every geographic
attribute is derived from the coordinates against verified public boundaries,
so the output geography is consistent and independent of whatever the input
claimed. This is the whole point: geography is derived from where the point
actually is, never copied from a field that may be wrong.

## What it appends

Which columns a file gets depends on the countries its points fall in (see
"Which columns a file gets" below). For a file with no Canadian point, the
tool appends, for every record with valid coordinates:

- `country` (US, CA for Canada, or OUTSIDE_US for points in neither country)
- `state` and `state_fips`
- `market_code` and `market_name` (the Market code and Market name)
- `county_fips` and `county_name`
- `zip`
- `city`
- `_geo_source` (always `pip`, so consumers know the geography was derived by
  point in polygon rather than supplied)

A file with at least one Canadian point also gets fifteen Canada columns
after those, always in this order. They are blank on every row whose `country`
is not `CA`:

- `ca_province_code` (two letters: ON, QC, BC), `ca_province_uid` (the
  Statistics Canada PRUID, two digits), `ca_province_name`
- `ca_cd_uid`, `ca_cd_name`, `ca_cd_type` (census division)
- `ca_csd_uid`, `ca_csd_name`, `ca_csd_type` (census subdivision)
- `ca_fsa` (forward sortation area, the first three characters of a postal
  code, such as M5V)
- `ca_cma_code`, `ca_cma_name`, `ca_cma_type` (the census metropolitan area or
  census agglomeration; type B is a CMA, D and K are census agglomerations)
- `ca_cma_provinces`, `ca_cma_primary_province` (every province the Market
  covers, in a states list format with the primary
  first, such as `ON, QC`, and the primary province, the one holding the
  larger land area of the Market), from `reference/canada_market_reference.csv`

### Which columns a file gets

The columns are shared, US only, or Canada only:

- Shared, written for every file: `country`, `market_code`, `market_name` (a US
  Market or a Canadian Market, keyed by country), and `_geo_source`.
- US only: `state`, `state_fips`, `county_fips`, `county_name`, `zip`, `city`.
- Canada only: the fifteen `ca_` columns.

The output follows the countries the points fall in:

| The file's points | Columns appended |
|---|---|
| All US, or US plus points in neither country | the ten US columns; no `ca_` column |
| All in neither country (every row `OUTSIDE_US`), or no row with usable coordinates | the same ten US columns |
| All Canadian, or Canadian plus points in neither country | the four shared columns, then the fifteen `ca_` columns; none of the six US only columns |
| At least one US point and at least one Canadian point | all twenty five: the ten US columns then the fifteen `ca_` columns |

In a mixed file each row carries its own country's values and blanks (null in
JSON) in the other country's columns. The rule holds on both the geopandas
backend and the pure-Python fallback (a Canada only file on the fallback gets
the same nineteen columns, with only the province and the shared columns
filled). An input column that happens to share a name with a column the rule
leaves out (for example an input `state` in a Canada only file) is not
touched. The summary's `column_set` key reads `us`, `ca` or `us+ca`.

The US is always tested first, and only a point the US does not claim is
tested against Canada. Loading the Canada layers therefore never changes a US
row: a file of US points gives the same output, byte for byte, with or without
them (the US regression test pins this). On a Canadian row `country` is `CA`; `state`, `state_fips`,
`county_fips`, `county_name`, `zip` and `city` are null (and are absent from a
Canada only file); and the Market
columns `market_code` and `market_name` carry the CMA or census agglomeration code
and name (repeating `ca_cma_code` and `ca_cma_name`), or null when the point
lies outside every CMA and census agglomeration, which is normal for most of
Canada's land area. The Market name is the one `reference/canada_market_reference.csv`
holds for that code (read from the boundary location first when it holds
its own copy, the same rule as the US crosswalk), so it never carries the
layer's bilingual province part suffix, and a CMA that spans two provinces
(Ottawa - Gatineau, 505) gets one Market name and the same province list
(`ON, QC`) on both sides.

The Statistics Canada 2021 files carry a few self intersecting rings (4
census divisions, 54 census subdivisions, 14 forward sortation areas and 2
CMA parts). `build_canada_boundaries.py` repairs each
invalid feature as it reads it (`geolib.repair_geometries`, shapely
`make_valid` keeping polygonal parts) and refuses to write a layer that is
still invalid; `test_canada.py` places a point inside every repaired polygon
and checks it resolves to that feature.

A Canadian Market code can equal a US Market code: 602 is a US Market code
and Winnipeg in Canada, and 505, 535 and 825 collide the same way. A Market is
therefore identified by `country` and `market_code` together, never by the code
alone (`geolib.market_key`), and the summary counts Markets by that pair.
Likewise `CA` in `country` means Canada while `CA` in `state` still means
California; never match `CA` across the two columns.

A point in neither country gets `country = OUTSIDE_US` and the rest of the
geographic fields null. That includes open water such as the Great Lakes and
the Strait of Juan de Fuca, because both agencies' cartographic boundary files
are clipped to the shoreline. A row with a missing or unparseable latitude or
longitude is passed through unchanged with null geography and a warning, never
a crash.

## Where the boundaries come from

All boundaries are PUBLIC data, not client data and not proprietary data. The
`build_boundaries.py` script consumes public US Census cartographic boundary
files (states, counties, zip code tabulation areas, places) and a county
FIPS to Market crosswalk that you supply, and emits the simplified GeoJSONs and shapefiles that
the enricher reads. Canada comes from the public Statistics Canada 2021 Census
cartographic boundary files (Statistics Canada Open Licence), prepared by
`build_canada_boundaries.py` (see `docs/canada-geography.md`). Nothing in this
repository contains private, client, or personal data.

## Two backends

The enricher selects its backend automatically:

- When `geopandas` and `shapely` are installed and the Census shapefiles are
  present at the boundary location, it uses a vectorized geopandas
  spatial join. This is the full fidelity path (it resolves zip and city in
  addition to country, state, county, and Market) and scales to one hundred
  thousand rows and beyond.
- When geopandas is not available, it falls back to a pure-Python ray cast
  against the simplified GeoJSONs plus the Market crosswalk. The fallback
  resolves country, state, state FIPS, county, and Market. Zip and city are
  left null in the fallback because their geometries are only loaded on the
  shapefile path. You can force the fallback with `--pure-python`.

Canada follows the same split. On the geopandas backend, with the five
Statistics Canada layers at the boundary location, a Canadian point gets
every Canada column. In the pure-Python fallback (or when a Canada layer is
missing) a Canadian point still gets `country = CA` and its province from the
simplified `ca_provinces.geojson`, the finer Canada columns and the Market
stay blank, and one plain warning states how many rows were affected and that
geopandas is needed for the rest. A Canadian point is therefore never silently
labeled OUTSIDE_US; when neither the layers nor `ca_provinces.geojson` are
present, the warning instead says how many points outside the US were not
tested against Canada.

## Usage

### Boundary location

The boundary files are read from one boundary location, a local directory or
an `s3://` URI. It is set by `base_uri` in `geoappend.ini` at the repository
root, which defaults to `boundaries`, the `./boundaries` directory beside the
code. The environment variable `GEOAPPEND_BOUNDARIES_URI` overrides it, and
`--boundaries-dir` on `geo_enricher.py` and `build_boundaries.py` overrides
both. `boundary_store.py` is the module that resolves and reads the location.

An `s3://` location is read in place: shapefiles are opened through GDAL's
`/vsis3/` virtual file system and the small files are fetched with boto3 into
memory, so nothing is copied to disk. Credentials come from the standard AWS
chain (for example `AWS_PROFILE`), and `region` in `geoappend.ini` names the
bucket's region when the AWS configuration does not. boto3 is imported only
when an `s3://` location is read.

### Building the boundary files

Build the boundaries once (public data, see build_boundaries.py for the exact
source files it expects). The build scripts read their sources from a local
directory or an `s3://` URI and write only to the local `--output-dir` you
name:

```
python build_boundaries.py --boundaries-dir <raw-census-dir> \
    --output-dir ./boundaries
python build_canada_boundaries.py --source-dir <raw-statcan-dir> \
    --output-dir ./boundaries
```

The second command (or `--canada-source-dir <raw-statcan-dir>` on the first)
writes the five Canada layers (`lpr_000b21a_e`, `lcd_000b21a_e`,
`lcsd000b21a_e`, `lfsa000b21a_e`, `lcma000b21a_e`, each as
`<name>/<name>.shp`) and `ca_provinces.geojson` into the same boundaries
directory as the US files. Canada is read from the same boundary location as
the US.

### Reference data (`reference/`)

US Market definitions belong to their publisher, so this repository does not
include a county to Market file. Supply your own as
`county_market_crosswalk.csv` at the boundary location, or with
`--market-crosswalk <path>`, and the Market columns fill. Without one, every
other column still fills and the two Market columns stay blank for US rows.

The file needs the columns `fips`, `market_code` and `market_name`;
`docs/county-to-market-crosswalk.md` describes the format, split counties and
the optional town layer `county_market_subdivisions.geojson`. US territories
have no Market in a crosswalk and stay without one.

`reference/` ships `canada_market_reference.csv` (Statistics Canada geography)
and `county_market_crosswalk_example.csv`, a SYNTHETIC crosswalk with invented
Market codes and names that shows the format and gives the tests and a quick
demo something to read. `reference/MANIFEST.md` gives each file's SHA-256, the
Statistics Canada source, and the format a crosswalk you supply must have.

To extend your own crosswalk to newer county boundaries (Connecticut's 2022
planning regions, Alaska's renamed and split census areas, Oglala Lakota SD) from
its zip grain rows and public Census inputs (the inputs are listed in the
script's docstring), run `build_county_equivalents.py`; it appends zip rows for
every missing GEOID (each zip placed by the Census 2020 ZCTA to county
subdivision relationship file, carrying that zip's own Market) and writes
`county_market_subdivisions.geojson`.

Then enrich any coordinate file:

```
python geo_enricher.py --input sample-inputs/advertising_screens_demo.csv \
    --boundaries-dir ./boundaries
```

With no `--boundaries-dir` the enricher reads the configured boundary
location.

The output defaults to the input name with `_geo_enriched` inserted before the
extension. Pass `--output <path>` to choose your own, and `--pure-python` to
force the lightweight backend.

## Sample inputs

`sample-inputs/` holds three made up files for a quick end to end run: nine
advertising screens and seven destination venues, each with an id, a name and
coordinates, and 738 points with a timestamp and no identifier. The last four
of those points are bad on purpose (zero coordinates, blank coordinates, a
latitude of 91 and a point across the country) to show how they are handled.
None of it is real data.

## Tests

```
python -m pytest
```

`test_canada.py` builds synthetic Canada layers in a temp directory and covers
every Canada rule (country CA, each Canada column, CMA versus census
agglomeration versus outside, the 602 Market collision, the fallback warning
and its row count, water to OUTSIDE_US, US precedence on the border, and mixed
US and Canadian input order). Its real-data tests resolve real Canadian and
border points against the US shapefiles and the five Canada layers at the
boundary location; they fail, saying which layer is missing or why the
location could not be reached, when one is not there. `test_us_regression.py` compares the US output
for fixed point sets against stored golden files, byte for byte. The golden files of the real boundary set have
blank Market columns, so that test skips when the boundary location holds its
own `county_market_crosswalk.csv`.

Every real-data test reads the configured boundary location (`geoappend.ini`,
or `GEOAPPEND_BOUNDARIES_URI`) in place. For an `s3://` location, run the suite
with AWS credentials that can read it. A real-data test skips only when no
boundary location is configured, which includes a `base_uri` folder that does
not exist yet, such as `./boundaries` before it is built. Otherwise a missing
geopandas, an unreachable location, bad credentials, a wrong prefix or a
missing file fails it with the reason (`real_data.py`). `test_boundary_store.py`
tests `boundary_store.py` itself against a local moto S3 server
(`moto[server]` in `requirements.txt`) and needs no AWS access.

`test_reference_data.py` fails if `reference/` or `reference/MANIFEST.md` is
missing, if a file's SHA-256 differs from the manifest, or if the loader does not
read the synthetic example crosswalk, an explicit crosswalk path, or the case of
no crosswalk at all. `test_canada_market_reference.py` checks that
`reference/canada_market_reference.csv` holds one row per Canadian Market, with
its province list and primary province; its check against the Statistics
Canada source reads the files from `GEOAPPEND_CANADA_SOURCE_DIR` (a local
directory or an `s3://` URI), else from `statcan_source` at the boundary
location. With geopandas installed and the real Census shapefiles at the
boundary location, `test_county_equivalents.py` also resolves real points
through the geopandas path, using a small synthetic crosswalk that the test
writes itself, and runs `build_boundaries.py` against the boundary location
into a temporary directory that is deleted when the test ends. When the
location also holds the GeoJSONs `build_boundaries.py` writes, it runs the
pure-Python real-data tests (otherwise they fail, saying so). The
synthetic-fixture tests need no downloads.

The enricher tests build a tiny synthetic boundary fixture in a temp directory, so they
run with no downloads and exercise the pure-Python backend even when geopandas
is not installed. They cover column detection, full geographic assignment,
preservation of all original columns plus appended geographic columns, CSV and
JSON round trips, missing coordinate handling, and the optional Market
crosswalk (supplied at the boundary location, by path, or not at all).

## License

PolyForm Noncommercial License 1.0.0. The full terms are in `LICENSE.md`. For
commercial use, reach me through [n8halsey.ai](https://n8halsey.ai).
