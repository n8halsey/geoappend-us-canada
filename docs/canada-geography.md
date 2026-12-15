# Canada geography in geoappend

This note records how geoappend assigns Canadian geography, which public files
it uses, and the rules that keep US output unchanged. The README has the
column list and usage; this is the reference for why each rule is the way it
is.

## Source data

The Statistics Canada 2021 Census cartographic boundary files, published under
the Statistics Canada Open Licence. They are clipped to the shoreline and are
in Statistics Canada Lambert (EPSG:3347, NAD83). geoappend reprojects each
point to a layer's own CRS before the spatial join, as it does for the US.

| Layer | File | Fields geoappend reads |
|---|---|---|
| Provinces and territories | `lpr_000b21a_e` | PRUID, PRENAME, PRFNAME |
| Census divisions | `lcd_000b21a_e` | CDUID, CDNAME, CDTYPE, PRUID |
| Census subdivisions | `lcsd000b21a_e` | CSDUID, CSDNAME, CSDTYPE, PRUID |
| Forward sortation areas | `lfsa000b21a_e` | CFSAUID, PRUID |
| Census metropolitan areas and census agglomerations | `lcma000b21a_e` | CMAUID, CMAPUID, CMANAME, CMATYPE, PRUID |

These field names were read from the 2021 files themselves. The
province file carries dotted abbreviations (PREABBR such as "Ont.") rather than
two letter codes, so the two letter `ca_province_code` comes from the fixed
thirteen entry table `geolib.CA_PROVINCES` keyed by PRUID (10 NL, 11 PE, 12 NS,
13 NB, 24 QC, 35 ON, 46 MB, 47 SK, 48 AB, 59 BC, 60 YT, 61 NT, 62 NU).

`build_canada_boundaries.py --source-dir <dir> --output-dir <boundaries>`
finds those shapefiles in the source directory, a local directory or an
`s3://` URI read in place through `boundary_store.py` (directly or one
directory down), checks that each carries the fields above and that the census divisions
cover all thirteen provinces and territories, keeps only those fields, and
writes each layer as `<boundaries>/<name>/<name>.shp`. When the province file
is not in the source, the province layer is made of the census division
polygons themselves, each carrying its PRUID and the province names; that is
exact because census divisions tile every province and territory, and it
avoids a slow full resolution dissolve of the whole coastline. It also writes
`ca_provinces.geojson` (properties `code`, `uid`, `name`), one simplified
polygon per province, simplified until it is under the same 3 MB cap as the US
GeoJSONs (1.26 MB from the 2021 files), for the pure-Python fallback. The
optional `--simplify-m` simplifies the five layers in metres; the default is
full resolution.

## Assignment order

1. The US county join runs first, unchanged. A point with a US county match is
   US and keeps its US values, whether or not the Canada layers are loaded.
2. Only the points the US left OUTSIDE_US are tested against Canada: the
   province layer first, then census division, census subdivision, forward
   sortation area and CMA. A duplicate match on a shared edge keeps the lowest
   unique id, the same documented rule the US layers use.
3. Anything else is OUTSIDE_US.

Consequences, all intentional: where the two countries' separately generalised
lines overlap, the point is US; in a gap between them, or in open water, it is
OUTSIDE_US; US exclaves surrounded by Canada (Point Roberts WA, the Northwest
Angle MN) are US.

## Market for Canadian rows

The Canadian Market is the CMA or census agglomeration: `market_code` = CMAUID and
`market_name` = CMANAME, both null outside every CMA and census agglomeration. A
CMA that crosses a provincial line is stored once per province part with a
name such as "Ottawa - Gatineau (Ontario part / partie de l'Ontario)"; the part
suffix is dropped so both sides read "Ottawa - Gatineau" with code 505.

A CMA code can equal a US Market code in a crosswalk you supply (for example 602
is Winnipeg in Canada and could be any Market in a US crosswalk), so
every Market lookup and count is keyed by country and code together
(`geolib.market_key`). The summary's `per_market` counts read `US:602` and
`CA:602`.

## Backends

| Backend | Canada result |
|---|---|
| geopandas with all five layers | every Canada column and the Market |
| geopandas with a layer missing, or pure Python, with `ca_provinces.geojson` | country CA and the three province columns; the finer columns and the Market blank; one warning giving the row count and saying geopandas is needed for the rest |
| neither the layers nor `ca_provinces.geojson` | the point stays OUTSIDE_US and a warning says how many points outside the US were not tested against Canada |

The pure-Python ray cast tests outer rings only, so a lake inside a province
polygon reads as that province there, while the geopandas backend respects the
hole and reports OUTSIDE_US.

## Output columns by country mix

The columns a file carries depend on the countries its points fall in. The columns are shared (`country`,
`market_code`, `market_name`, `_geo_source`), US only (`state`, `state_fips`,
`county_fips`, `county_name`, `zip`, `city`) or Canada only (the fifteen `ca_`
columns). `geo_enricher.output_fields` decides:

| The file's points | Columns |
|---|---|
| no Canadian point (all US, all `OUTSIDE_US`, a mix of those two, or no usable coordinates) | the ten US columns, no `ca_` column |
| Canadian points and no US point (`OUTSIDE_US` rows allowed) | the four shared columns and the fifteen `ca_` columns, no US only column |
| both US and Canadian points | all twenty five, each row with its own country's values and blanks in the other country's columns |

The rule is applied after assignment, from the countries the rows resolved to,
so it is identical on the geopandas backend and the pure-Python fallback. On
the fallback a Canada only file has the same nineteen columns with only the
province columns and the shared columns filled. An input column named like a
column the rule leaves out is left as the input had it. The summary key
`column_set` reports `us`, `ca` or `us+ca`.

## Summary keys

The summary that `enrich()` returns carries `column_set` (see above), and its
`outside_us` counts rows in neither country. The Canada keys are
`resolved_ca`, `per_province`, `per_market`,
`canada_layer` (`present`, `province-only` or `absent`), `ca_outside_cma`,
`ca_partial` (Canadian rows missing a census division, census subdivision or
forward sortation area, expected 0), and `canada_warning`.
