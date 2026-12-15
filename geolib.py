"""Shared helpers for the coordinate geo-assignment engine.

TRUST PRINCIPLE: any geographic attribute columns present in the input
(city, state, zip, market, county, address, and similar) are NEVER used for
geographic assignment. The only trusted inputs are a unique id, a name (if
present), and lat/lon. Every geographic attribute is derived by point in
polygon against verified public geometries (US Census cartographic boundary
files) plus an optional county FIPS to Market crosswalk that the user supplies.
"""

from __future__ import annotations

import csv
import os
from collections import defaultdict

import boundary_store as store

# geopandas is imported LAZILY inside load_boundaries (the only consumer) so this
# module's pure helpers (detect_columns, load_crosswalk) import without the heavy
# geospatial stack.
#
# Every boundaries_dir below is a boundary location: an s3:// URI or a local
# directory (boundary_store.default_base() when the caller has no other). All
# reads of it go through boundary_store; only REFERENCE_DIR is always local.

# Columns we trust from input files (case and space insensitive aliases).
ID_ALIASES = ("venue id", "venueid", "screen id", "screenid", "id", "unique id")
NAME_ALIASES = ("venue name", "venuename", "name", "screen name", "location name")
LAT_ALIASES = ("latitude", "lat")
LON_ALIASES = ("longitude", "lon", "lng", "long")

# Geographic columns we deliberately IGNORE when they appear in the input
# (the trust principle: geography is derived, never copied from the input).
IGNORED_GEO_COLUMN_HINTS = (
    "address", "city", "state", "zip", "zipcode", "postal", "market",
    "county", "region", "msa", "metro", "province", "fsa",
)


def _norm(col: str) -> str:
    return col.strip().lower().replace("_", " ").replace("-", " ")


def _match(columns: list[str], aliases: tuple[str, ...]) -> str | None:
    normed = {_norm(c): c for c in columns}
    for alias in aliases:
        if alias in normed:
            return normed[alias]
    return None


def detect_columns(columns: list[str], require_id: bool = True) -> dict:
    """Identify trusted columns and list the ignored geographic columns.

    lat and lon are always required. id is required by default; pass
    require_id=False to allow inputs that have no id column (the caller is then
    expected to synthesize a sequential row id).
    """
    id_col = _match(columns, ID_ALIASES)
    name_col = _match(columns, NAME_ALIASES)
    lat_col = _match(columns, LAT_ALIASES)
    lon_col = _match(columns, LON_ALIASES)
    if not lat_col or not lon_col or (require_id and not id_col):
        raise ValueError(
            f"Could not detect required columns (id/lat/lon) in: {columns}"
        )
    trusted = {id_col, name_col, lat_col, lon_col} - {None}
    ignored_geo = [
        c for c in columns
        if c not in trusted and any(h in _norm(c) for h in IGNORED_GEO_COLUMN_HINTS)
    ]
    return {
        "id": id_col,
        "name": name_col,
        "lat": lat_col,
        "lon": lon_col,
        "ignored_geo_columns": ignored_geo,
        "other_columns": [c for c in columns if c not in trusted],
    }


SUBDIVISIONS_FILE = "county_market_subdivisions.geojson"
CROSSWALK_FILE = "county_market_crosswalk.csv"

# The shipped reference/ directory. It holds the Statistics Canada based
# Canadian Market reference and a small SYNTHETIC example crosswalk (see
# reference/MANIFEST.md). No US county to Market crosswalk is shipped: the
# user supplies one.
REFERENCE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reference")


def find_crosswalk(boundaries_dir: str, crosswalk_path: str | None = None) -> str | None:
    """Path of the user supplied county to Market crosswalk, or None.

    An explicit crosswalk_path (the --market-crosswalk option) wins and must
    exist. Otherwise county_market_crosswalk.csv at the boundary location is
    used when present. Either may be a local path or an s3:// URI. None means
    no crosswalk was supplied, and every US row then keeps a blank market_code
    and market_name.
    """
    if crosswalk_path:
        if not store.isfile(crosswalk_path):
            raise FileNotFoundError(
                f"Market crosswalk not found: {crosswalk_path}")
        return crosswalk_path
    path = store.join(boundaries_dir, CROSSWALK_FILE)
    return path if store.isfile(path) else None


def _find_subdivisions(boundaries_dir: str,
                       crosswalk_path: str | None = None) -> str | None:
    """The optional town level Market file: at the boundary location, or
    else beside an explicitly supplied crosswalk file."""
    path = store.join(boundaries_dir, SUBDIVISIONS_FILE)
    if store.isfile(path):
        return path
    if crosswalk_path:
        beside = store.join(store.dirname(crosswalk_path), SUBDIVISIONS_FILE)
        if store.isfile(beside):
            return beside
    return None


def load_market_subdivisions(boundaries_dir: str,
                             crosswalk_path: str | None = None
                             ) -> dict[str, list[tuple]]:
    """{county_code: [(code, market_code, market_name, geometry), ...]} for
    every county-equivalent whose area spans more than one Market (for example
    Connecticut's 2022 planning regions that mix historic counties, see
    build_county_equivalents.py). Each entry is one town with its own Market.
    Returns {} when the optional county_market_subdivisions.geojson is absent.
    """
    path = _find_subdivisions(boundaries_dir, crosswalk_path)
    if path is None:
        return {}
    doc = store.load_json(path)
    out: dict[str, list[tuple]] = defaultdict(list)
    for feat in doc.get("features", []):
        p = feat.get("properties") or {}
        out[str(p["county_code"])].append(
            (str(p.get("code", "")), str(p["market_code"]).strip(),
             str(p["market_name"]).strip().title(), feat.get("geometry") or {}))
    return dict(out)


def load_crosswalk(boundaries_dir: str,
                   split_counties: set | None = None,
                   crosswalk_path: str | None = None) -> dict[str, dict]:
    """Load county FIPS -> {market_code, market_name} from the user supplied
    crosswalk. {} when none was supplied (see find_crosswalk).

    Source file: county_market_crosswalk.csv at boundaries_dir, or the file
    named by crosswalk_path. Required columns: fips, market_code, market_name.
    Other columns (county, st, zipcode) are ignored. The file may be at county
    grain (one row per county) or at zip grain (several rows per county); the
    rows are deduped to one per county FIPS. FIPS may be unpadded ints, so
    they are zero padded to 5.

    A county whose rows carry more than one Market is an error, unless it
    is a split county-equivalent with its own town level Market layer
    (split_counties, by default the counties in county_market_subdivisions.
    geojson). A split county is returned with market_code / market_name None
    and split True; resolve_market() resolves its points town by town.
    """
    path = find_crosswalk(boundaries_dir, crosswalk_path)
    if path is None:
        return {}
    if split_counties is None:
        split_counties = set(load_market_subdivisions(boundaries_dir, crosswalk_path))
    out: dict[str, dict] = {}
    conflicts: dict[str, set] = defaultdict(set)
    with store.open_text(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = [c for c in ("fips", "market_code", "market_name")
                   if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(
                f"Market crosswalk {path} lacks required column(s): {missing}")
        for row in reader:
            fips = row["fips"].strip().zfill(5)
            rec = {"market_code": row["market_code"].strip(),
                   "market_name": row["market_name"].strip().title()}
            if fips in out and out[fips]["market_code"] != rec["market_code"]:
                conflicts[fips].add(rec["market_code"])
            out[fips] = out.get(fips, rec)
    for fips in set(conflicts) & set(split_counties):
        out[fips] = {"market_code": None, "market_name": None, "split": True}
        del conflicts[fips]
    if conflicts:
        raise ValueError(
            f"Crosswalk has conflicting Market per county: {dict(conflicts)}")
    return out


def load_market_data(boundaries_dir: str, crosswalk_path: str | None = None
                     ) -> tuple[dict, dict, str | None]:
    """(crosswalk, subdivisions, crosswalk file used) for the US Market step.

    With no crosswalk supplied this is ({}, {}, None): the optional town layer
    is only read together with a crosswalk, so a US row never gets a Market
    from the town layer alone."""
    path = find_crosswalk(boundaries_dir, crosswalk_path)
    if path is None:
        return {}, {}, None
    subdivisions = load_market_subdivisions(boundaries_dir, path)
    crosswalk = load_crosswalk(boundaries_dir, set(subdivisions), path)
    return crosswalk, subdivisions, path


def resolve_market(county_code: str | None, lon: float, lat: float,
                   crosswalk: dict, subdivisions: dict) -> tuple:
    """(market_code, market_name) for a point already resolved to county_code.

    Whole counties take the crosswalk's Market. A split county-equivalent is
    resolved by point in polygon on its towns; a point that falls in no town
    polygon (simplification slivers at the edge) takes the town whose
    centroid is nearest, so the result is deterministic and always one of the
    county's own town Markets. (None, None) when the county has no Market.
    """
    if not county_code:
        return None, None
    towns = subdivisions.get(county_code)
    if towns:
        for _code, market_code, market_name, geom in towns:
            if _point_in_geometry(lon, lat, geom):
                return market_code, market_name
        best = None
        for _code, market_code, market_name, geom in sorted(towns, key=lambda t: t[0]):
            c = _geometry_centroid(geom)
            if c is None:
                continue
            d = (c[0] - lon) ** 2 + (c[1] - lat) ** 2
            if best is None or d < best[0]:
                best = (d, market_code, market_name)
        if best:
            return best[1], best[2]
    rec = crosswalk.get(county_code)
    if rec and rec.get("market_code"):
        return rec["market_code"], rec["market_name"]
    return None, None


def load_boundaries(boundaries_dir: str, include_places: bool = True) -> dict:
    """Load the Census cartographic boundary shapefiles from the boundary
    location (streamed from S3; kept for the process only when the process
    layer cache is on, see boundary_store)."""
    def shp(sub):
        return store.join(boundaries_dir, sub, sub + ".shp")

    states = store.read_file(shp("cb_2024_us_state_500k"))
    counties = store.read_file(shp("cb_2024_us_county_500k"))
    zctas = store.read_file(shp("cb_2020_us_zcta520_500k"))
    out = {
        "states": states[["STATEFP", "STUSPS", "NAME", "geometry"]],
        "counties": counties[["STATEFP", "GEOID", "NAME", "geometry"]],
        "zctas": zctas[["ZCTA5CE20", "geometry"]],
    }
    if include_places:
        places_path = shp("cb_2024_us_place_500k")
        if store.exists(places_path):
            places = store.read_file(places_path)
            out["places"] = places[["NAME", "geometry"]]
    return out


# ---------------------------------------------------------------------------
# Pure-Python boundary helpers (no geopandas / shapely).
#
# These resolve geography from the simplified public boundary GeoJSONs using
# ray cast ring math, so the assignment path stays importable and runnable when
# the heavy geospatial stack is not installed. They are also the fallback for
# the batch enricher when geopandas is absent.
# ---------------------------------------------------------------------------


def _iter_polygons(geometry: dict):
    """Yield each polygon's outer ring [[lon,lat],...] for a GeoJSON Polygon or
    MultiPolygon geometry (outer ring is element 0 of each polygon)."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates") or []
    if gtype == "Polygon":
        if coords:
            yield coords[0]
    elif gtype == "MultiPolygon":
        for poly in coords:
            if poly:
                yield poly[0]


def _ring_area_centroid(ring: list) -> tuple[float, float, float]:
    """Signed area and area weighted centroid of a closed lon/lat ring (planar
    shoelace, adequate for placing an anchor at metro scale)."""
    a = cx = cy = 0.0
    n = len(ring)
    for i in range(n):
        x0, y0 = ring[i][0], ring[i][1]
        x1, y1 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    a *= 0.5
    if abs(a) < 1e-12:  # degenerate ring -> simple vertex mean
        xs = [p[0] for p in ring] or [0.0]
        ys = [p[1] for p in ring] or [0.0]
        return 0.0, sum(xs) / len(xs), sum(ys) / len(ys)
    return a, cx / (6 * a), cy / (6 * a)


def _geometry_centroid(geometry: dict) -> list[float] | None:
    """[lon,lat] centroid of a (Multi)Polygon, taken as the largest area ring's
    centroid (the mainland for a MultiPolygon)."""
    best = None  # (abs_area, [lon,lat])
    for ring in _iter_polygons(geometry):
        area, cx, cy = _ring_area_centroid(ring)
        if best is None or abs(area) > best[0]:
            best = (abs(area), [round(cx, 6), round(cy, 6)])
    return best[1] if best else None


def _point_in_ring(lon: float, lat: float, ring: list) -> bool:
    """Ray casting point in polygon for a single lon/lat ring."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat):
            x_cross = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_cross:
                inside = not inside
        j = i
    return inside


def _point_in_geometry(lon: float, lat: float, geometry: dict) -> bool:
    return any(_point_in_ring(lon, lat, ring) for ring in _iter_polygons(geometry))


def load_market_directory(geojson_dir: str) -> dict[str, dict]:
    """Build {market_code: {market_name, state, centroid:[lon,lat]}} from the
    simplified GeoJSONs (markets.geojson + states.geojson), pure Python (no
    geopandas). The Market name and centroid come from markets.geojson; state is
    the US state whose polygon CONTAINS the Market centroid (ray cast against
    states.geojson), or None when the centroid lands in no state polygon.
    """
    markets = store.load_json(store.join(geojson_dir, "markets.geojson"))
    states = store.load_json(store.join(geojson_dir, "states.geojson"))
    state_feats = [
        (sf["properties"].get("code"), sf["geometry"]) for sf in states["features"]
    ]

    directory: dict[str, dict] = {}
    for feat in markets["features"]:
        code = str(feat["properties"].get("code", "")).strip()
        if not code:
            continue
        name = (feat["properties"].get("name") or "").strip()
        centroid = _geometry_centroid(feat["geometry"])
        state = None
        if centroid is not None:
            for scode, sgeom in state_feats:
                if scode and _point_in_geometry(centroid[0], centroid[1], sgeom):
                    state = scode
                    break
        directory[code] = {"market_name": name, "state": state, "centroid": centroid}
    return directory


def load_state_features(geojson_dir: str) -> list[tuple[str, dict]]:
    """[(state_code, geometry), ...] from the shipped states.geojson, for the
    pure-Python point in state test (no geopandas)."""
    states = store.load_json(store.join(geojson_dir, "states.geojson"))
    return [
        (sf["properties"].get("code"), sf["geometry"])
        for sf in states["features"]
        if sf["properties"].get("code")
    ]


def state_for_point(lon: float, lat: float,
                    state_features: list[tuple[str, dict]]) -> str | None:
    """US state code whose polygon CONTAINS (lon, lat), or None when the point
    falls in no US state polygon (non-US or offshore). Ray cast, pure Python."""
    for scode, sgeom in state_features:
        if _point_in_geometry(lon, lat, sgeom):
            return scode
    return None


# ---------------------------------------------------------------------------
# Canada (Statistics Canada 2021 cartographic boundary files).
#
# Field names below are the ones the Statistics Canada 2021 files actually
# carry (read from the 2021 files themselves): province PRUID, PRENAME,
# PRFNAME; census division CDUID, CDNAME, CDTYPE; census subdivision CSDUID,
# CSDNAME, CSDTYPE; forward sortation area CFSAUID; census metropolitan area
# and census agglomeration CMAUID, CMAPUID, CMANAME, CMATYPE. Every layer
# carries PRUID. Native CRS is Statistics Canada Lambert, EPSG:3347.
# ---------------------------------------------------------------------------

# PRUID -> (two letter code, English name, French name). The province file
# carries PRUID and the names but only dotted abbreviations ("Ont."), so the
# two letter code comes from this fixed table. The names equal the file's
# PRENAME / PRFNAME values.
CA_PROVINCES = {
    "10": ("NL", "Newfoundland and Labrador", "Terre-Neuve-et-Labrador"),
    "11": ("PE", "Prince Edward Island", "Île-du-Prince-Édouard"),
    "12": ("NS", "Nova Scotia", "Nouvelle-Écosse"),
    "13": ("NB", "New Brunswick", "Nouveau-Brunswick"),
    "24": ("QC", "Quebec", "Québec"),
    "35": ("ON", "Ontario", "Ontario"),
    "46": ("MB", "Manitoba", "Manitoba"),
    "47": ("SK", "Saskatchewan", "Saskatchewan"),
    "48": ("AB", "Alberta", "Alberta"),
    "59": ("BC", "British Columbia", "Colombie-Britannique"),
    "60": ("YT", "Yukon", "Yukon"),
    "61": ("NT", "Northwest Territories", "Territoires du Nord-Ouest"),
    "62": ("NU", "Nunavut", "Nunavut"),
}

# Layer name -> (fields geoappend reads, unique id used for the tie-break).
CA_LAYERS = {
    "lpr_000b21a_e": (("PRUID", "PRENAME", "PRFNAME"), "PRUID"),
    "lcd_000b21a_e": (("CDUID", "CDNAME", "CDTYPE", "PRUID"), "CDUID"),
    "lcsd000b21a_e": (("CSDUID", "CSDNAME", "CSDTYPE", "PRUID"), "CSDUID"),
    "lfsa000b21a_e": (("CFSAUID", "PRUID"), "CFSAUID"),
    "lcma000b21a_e": (("CMAUID", "CMAPUID", "CMANAME", "CMATYPE", "PRUID"),
                      "CMAUID"),
}

# Simplified province GeoJSON for the pure-Python fallback (properties: code
# = two letter code, uid = PRUID, name = PRENAME), written by
# build_canada_boundaries.py under the same 3 MB cap as the US GeoJSONs.
CA_PROVINCES_FILE = "ca_provinces.geojson"


# The Canadian Market reference (reference/MANIFEST.md): one row per CMAUID,
# the Market name without the per province part suffix, the provinces the
# Market covers ("ON, QC", primary first) and the primary province.
CA_MARKET_REFERENCE_FILE = "canada_market_reference.csv"


def load_canada_market_reference(boundaries_dir: str) -> dict[str, dict]:
    """{cmaCode: {name, provinces, primary}} from canada_market_reference.csv.

    Read from the boundary location when it holds the file (a test fixture,
    a deployed package), else from the shipped reference/ copy. cmaCode is the three digit
    CMAUID text ("001", "505"). {} when neither copy exists, in which case
    the enricher falls back to the layer's own name with the suffix removed
    and leaves the two province columns null."""
    path = store.join(boundaries_dir, CA_MARKET_REFERENCE_FILE)
    if not store.exists(path):
        path = os.path.join(REFERENCE_DIR, CA_MARKET_REFERENCE_FILE)
    if not store.exists(path):
        return {}
    out: dict[str, dict] = {}
    with store.open_text(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            code = str(row["cmaCode"]).strip().zfill(3)
            out[code] = {"name": row["cmaName"].strip(),
                         "provinces": row["cmaProvincesCoverage"].strip(),
                         "primary": row["provinceReference"].strip()}
    return out


def repair_geometries(geoms):
    """(repaired GeoSeries, number of features repaired).

    The Statistics Canada 2021 files carry a few self intersecting rings (4
    census divisions, 54 census subdivisions, 14 forward sortation areas and
    2 CMA parts), and a point in polygon test against
    an invalid polygon is undefined. Only invalid features are touched: each
    is passed through shapely make_valid with the structure method (holes
    subtracted from shells, collapsed parts dropped), and when that yields a
    GeometryCollection only its polygonal parts are kept, as one MultiPolygon,
    so every feature stays a polygon the shapefile writer accepts. Valid
    features are returned unchanged, byte for byte."""
    import shapely
    from shapely.geometry import MultiPolygon, Polygon

    def polygonal(g):
        if g is None or g.is_empty:
            return g
        if isinstance(g, (Polygon, MultiPolygon)):
            return g
        polys = []
        for part in getattr(g, "geoms", []):
            p = polygonal(part)
            if isinstance(p, Polygon):
                polys.append(p)
            elif isinstance(p, MultiPolygon):
                polys.extend(p.geoms)
        return MultiPolygon(polys) if polys else Polygon()

    out = geoms.copy()
    bad = ~geoms.is_valid
    count = int(bad.sum())
    if count:
        fixed = []
        for g in geoms[bad]:
            try:
                r = shapely.make_valid(g, method="structure", keep_collapsed=False)
            except TypeError:  # shapely or GEOS without the structure method
                r = shapely.make_valid(g)
            fixed.append(polygonal(r))
        out[bad] = fixed
    return out, count


def canada_layer_path(boundaries_dir: str, name: str) -> str:
    """<boundaries_dir>/<name>/<name>.shp, the same layout as the US layers."""
    return store.join(boundaries_dir, name, name + ".shp")


def missing_canada_layers(boundaries_dir: str) -> list[str]:
    """Names of the five Canada layers absent from boundaries_dir."""
    return [n for n in CA_LAYERS
            if not store.exists(canada_layer_path(boundaries_dir, n))]


def market_key(country: str | None, market_code: str | None) -> tuple:
    """The Market key. A Canadian Market code (CMAUID) can equal a US Market
    code (602 is Winnipeg in Canada and can be a Market code in a US crosswalk),
    so a Market is identified by country and code together, never by the code
    alone."""
    return (country, market_code)


def ca_cma_display_name(name: str | None) -> str | None:
    """CMA name without the per province part suffix the file carries for a
    CMA that spans two provinces, so both parts of Ottawa - Gatineau (505) get
    one Market name: "Ottawa - Gatineau (Ontario part / partie de l'Ontario)"
    becomes "Ottawa - Gatineau"."""
    if name is None:
        return None
    name = str(name).strip()
    if name.endswith(")") and " (" in name:
        head, tail = name.rsplit(" (", 1)
        if "part" in tail.lower():
            return head.strip()
    return name


def _norm_attr(v):
    """An attribute value as load_canada_layers returns it: stripped text, or
    None for a null or NaN."""
    return None if v is None or v != v else str(v).strip()


PROVINCE_LAYER = "lpr_000b21a_e"
CD_LAYER = "lcd_000b21a_e"


def _province_names_if_cd_geometry(boundaries_dir: str) -> dict | None:
    """{PRUID: (PRENAME, PRFNAME)} when the province layer is the census
    division geometry under another attribute table, so one read of the
    census division layer can serve both; else None.

    build_canada_boundaries.py writes the province layer as the census
    divisions, each carrying its PRUID, when the source has no province file
    (_provinces_from_cds), so the two layers' .shp, .shx and .prj are the
    same bytes. Sharing the read is used only when every condition that
    makes the result identical to a separate read holds: those three files
    are the same objects, both attribute tables list the same feature ids
    with the same PRUID on every feature, and each PRUID has exactly one pair
    of names in the province table. Then a province row built from a census
    division row (its geometry and PRUID, the names looked up by PRUID)
    equals the province layer's row for the same feature, and a bounding box
    read of identical geometry returns the same features in the same order."""
    pr = canada_layer_path(boundaries_dir, PROVINCE_LAYER)
    cd = canada_layer_path(boundaries_dir, CD_LAYER)
    for ext in (".shp", ".shx", ".prj"):
        if not store.same_object(pr[:-4] + ext, cd[:-4] + ext):
            return None
    pr_attr = store.read_file(pr, ignore_geometry=True, fid_as_index=True)
    cd_attr = store.read_file(cd, ignore_geometry=True, fid_as_index=True)
    if "PRUID" not in pr_attr.columns or "PRUID" not in cd_attr.columns:
        return None
    if list(pr_attr.index) != list(cd_attr.index):
        return None
    pr_uid = [_norm_attr(v) for v in pr_attr["PRUID"]]
    if pr_uid != [_norm_attr(v) for v in cd_attr["PRUID"]]:
        return None
    names: dict = {}
    for uid, en, fr in zip(pr_uid,
                           pr_attr.get("PRENAME", [None] * len(pr_attr)),
                           pr_attr.get("PRFNAME", [None] * len(pr_attr))):
        pair = (_norm_attr(en), _norm_attr(fr))
        if names.setdefault(uid, pair) != pair:
            return None
    return names


def canada_layer_bounds(boundaries_dir: str) -> list[tuple]:
    """[(crs, (minx, miny, maxx, maxy)), ...], the extent of each of the five
    Canada layers in its own CRS, from the layer headers only."""
    out = []
    for name in CA_LAYERS:
        info = store.layer_info(canada_layer_path(boundaries_dir, name))
        out.append((info["crs"], tuple(info["total_bounds"])))
    return out


def could_be_in_canada(boundaries_dir: str, points_lonlat) -> list[bool]:
    """For each (lon, lat), whether it lies within the extent (padded by one
    unit of the layer CRS) of at least one of the five Canada layers. A point
    outside every extent cannot intersect any Canada feature, so leaving it
    out changes no result. Reads only the layer headers. When the extents
    cannot be read every point is kept (the full read then decides)."""
    pts = list(points_lonlat)
    if not pts:
        return []
    try:
        import geopandas as gpd
        import numpy as np
        from shapely.geometry import Point

        series = gpd.GeoSeries([Point(x, y) for x, y in pts], crs="EPSG:4326")
        keep = np.zeros(len(pts), dtype=bool)
        for crs, (minx, miny, maxx, maxy) in canada_layer_bounds(boundaries_dir):
            p = series.to_crs(crs) if crs is not None else series
            x, y = p.x.to_numpy(), p.y.to_numpy()
            keep |= ((x >= minx - 1) & (x <= maxx + 1)
                     & (y >= miny - 1) & (y <= maxy + 1))
        return [bool(k) for k in keep]
    except Exception:
        return [True] * len(pts)


def load_canada_layers(boundaries_dir: str, points_lonlat=None) -> dict:
    """{layer name: GeoDataFrame of its CA_LAYERS fields} for the five Canada
    layers (geopandas). points_lonlat ([(lon, lat), ...]) restricts reading to
    features whose envelope meets the bounding box of those points, taken in
    the layer's own CRS, which only drops features none of the points can
    intersect (a bounding box read handed to GDAL, or, with the process
    cache on, applied to the layer kept in memory; see
    boundary_store.read_file). When the province layer is the census
    division geometry (_province_names_if_cd_geometry) it is built from the
    census division read instead of reading the same geometry twice."""
    import geopandas as gpd

    def bbox_kwargs(path):
        if not points_lonlat:
            return {}
        try:
            from shapely.geometry import Point
            crs = store.layer_crs(path)
            pts = gpd.GeoSeries([Point(x, y) for x, y in points_lonlat],
                                crs="EPSG:4326").to_crs(crs)
            minx, miny, maxx, maxy = pts.total_bounds
            return {"bbox": (minx - 1, miny - 1, maxx + 1, maxy + 1)}
        except Exception:
            return {}

    def select(gdf, fields):
        for col in fields:
            if col not in gdf.columns:
                gdf[col] = None
        gdf = gdf[list(fields) + ["geometry"]].copy()
        for col in fields:
            gdf[col] = gdf[col].map(_norm_attr)
        return gdf

    province_names = _province_names_if_cd_geometry(boundaries_dir)
    raw = {}
    for name in CA_LAYERS:
        if name == PROVINCE_LAYER and province_names is not None:
            continue
        path = canada_layer_path(boundaries_dir, name)
        raw[name] = store.read_file(path, **bbox_kwargs(path))
    if province_names is not None:
        cd = raw[CD_LAYER]
        uids = [_norm_attr(v) for v in cd["PRUID"]] if "PRUID" in cd.columns \
            else [None] * len(cd)
        raw[PROVINCE_LAYER] = gpd.GeoDataFrame(
            {"PRUID": uids,
             "PRENAME": [province_names.get(u, (None, None))[0] for u in uids],
             "PRFNAME": [province_names.get(u, (None, None))[1] for u in uids]},
            geometry=cd.geometry.values, crs=cd.crs, index=cd.index)
    return {name: select(raw[name], fields)
            for name, (fields, _uid) in CA_LAYERS.items()}


def load_ca_province_features(boundaries_dir: str) -> list[tuple] | None:
    """[(code, uid, name, geometry), ...] from ca_provinces.geojson for the
    pure-Python fallback, sorted by PRUID, or None when the file is absent."""
    path = store.join(boundaries_dir, CA_PROVINCES_FILE)
    if not store.exists(path):
        return None
    doc = store.load_json(path)
    feats = []
    for feat in doc.get("features", []):
        p = feat.get("properties") or {}
        uid = str(p.get("uid", "")).strip()
        known = CA_PROVINCES.get(uid, (None, None, None))
        feats.append((p.get("code") or known[0], uid, p.get("name") or known[1],
                      feat.get("geometry") or {}))
    return sorted(feats, key=lambda t: t[1])


def ca_province_for_point(lon: float, lat: float,
                          features: list[tuple]) -> tuple | None:
    """(code, uid, name) of the province polygon containing (lon, lat), lowest
    PRUID first, or None. Ray cast, pure Python."""
    for code, uid, name, geom in features:
        if _point_in_geometry(lon, lat, geom):
            return code, uid, name
    return None
