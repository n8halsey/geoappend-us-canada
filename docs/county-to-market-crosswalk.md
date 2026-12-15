# County to Market crosswalk

geoappend resolves a point to a county by point in polygon, then looks the
county up in a county FIPS to Market crosswalk to fill `market_code` and
`market_name`. US Market definitions belong to their publisher, so this
repository does not include a county to Market file. You supply your own.
Without one, every other column still fills and the two Market columns stay
blank for US rows. The Canadian
Market columns do not need it, because `reference/canada_market_reference.csv`
ships with the repository.

## How to supply it

Either of these, and the explicit path wins when both are given:

- Put a file named `county_market_crosswalk.csv` at the boundary location
  (`base_uri` in `geoappend.ini`, `./boundaries` by default, or
  `GEOAPPEND_BOUNDARIES_URI`, or `--boundaries-dir`).
- Pass `--market-crosswalk <path>` to `geo_enricher.py` (or
  `--market-crosswalk <path>` to `build_boundaries.py`, which uses it to dissolve
  the county layer into a Market polygon layer).

If you supply none and at least one point lands in the US, `geo_enricher.py`
prints one warning that a crosswalk was not supplied and carries on.

## Format

A CSV with a header row. Required columns:

- `fips`: the county FIPS. It may be unpadded (Los Angeles 6037 is read as
  06037), because the loader zero pads to five digits.
- `market_code`: the Market code, kept as text.
- `market_name`: the Market name. It is written to the output in title case.

Optional columns `county`, `st` and `zipcode` are ignored by the enricher. The
file may be at county grain (one row per county) or at zip grain (one row per zip
code, many rows per county). Repeated rows for a county are collapsed to one. A
county whose rows carry two different Market codes is an error
(`Crosswalk has conflicting Market per county`) unless it is a split county, below.
Counties that are not in the file get blank Market columns, which is also what
the US territories get.

`reference/county_market_crosswalk_example.csv` shows the format. It is
SYNTHETIC: the codes (9001 to 9004) and names (`EXAMPLE MARKET A` to `D`) are
invented and describe no real Market. Try it with:

    python geo_enricher.py --input sample-inputs/advertising_screens_demo.csv \
        --market-crosswalk reference/county_market_crosswalk_example.csv

## Split counties (optional)

Some county equivalents span more than one Market, for example the Connecticut
planning regions that replaced the historic counties in 2022. To handle such a
county, add a GeoJSON file named `county_market_subdivisions.geojson` beside the
crosswalk (at the boundary location, or in the same directory as the file you
pass with `--market-crosswalk`). It holds one feature per town, with the
properties `county_code` (the five digit county FIPS), `code` (the town
identifier), `name`, `market_code` and `market_name`. A county that is in this file
may carry several Markets in the crosswalk. A point in it is then resolved by
point in polygon on the town (or the nearest town centroid when the simplified
polygons leave a sliver), instead of by one county wide guess. The file is read
only together with a crosswalk.

## Rebuilding for newer county boundaries

A crosswalk is often keyed on older county FIPS than the Census cartographic
boundary files use. `build_county_equivalents.py` reads your crosswalk at zip
grain (all six columns `fips`, `county`, `st`, `market_code`, `market_name` and
`zipcode`), finds the county equivalents in the newer boundaries that it does not
know, and writes an extended crosswalk and, where needed, a
`county_market_subdivisions.geojson`. Its docstring lists the Census inputs it
needs.
