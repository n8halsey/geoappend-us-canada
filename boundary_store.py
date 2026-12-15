"""The one place that knows where boundary and reference geodata live and how
to read them.

A boundary location is either an ``s3://bucket/prefix`` URI or a plain local
directory. The default comes from the single config value ``base_uri`` in
``geoappend.ini`` beside this module (a relative local path there is taken
from the directory holding ``geoappend.ini``), overridden by the environment
variable ``GEOAPPEND_BOUNDARIES_URI`` (and, in the scripts, by
``--boundaries-dir``).

How each kind of file is read from S3, with no local copy:

* Shapefiles and other vector layers go to geopandas through GDAL's
  ``/vsis3/`` virtual file system (``gdal_path``), which fetches the bytes it
  needs with HTTP range requests. Nothing is written to disk.
* Small files (GeoJSON, CSV, a shapefile's ``.dbf`` read by hand) are fetched
  with boto3 ``get_object`` straight into memory (``read_bytes``,
  ``open_text``, ``load_json``).

boto3 is imported only when an ``s3://`` location is read, so a local folder
needs nothing beyond the packages the enricher already uses.

Credentials come from the standard AWS chain (for example the ``AWS_PROFILE``
environment variable), resolved in process by boto3, so SSO, assumed role
and credential_process profiles work the same as static keys. They are handed
to GDAL as in memory config options only, never written to a file, an
environment variable or a log.

Layers are not kept by default. A one off read (a command line run) streams
the layer and keeps only what the caller asked for: a bounding box read is
handed to GDAL, which returns only the matching features, so a run near
Toronto holds a few Canadian features, never whole national layers. A
shapefile without a spatial index is still scanned end to end by GDAL for a
bounding box read (on the Statistics Canada census division layer a one
feature bounding box read fetches all 278 MB of the ``.shp``), but the bytes
are filtered as they stream and are not held.

The process layer cache is an explicit choice, for a caller that reads the
same layers many times (the test suite turns it on through
``real_data.RealDataTestCase``): ``use_layer_cache(True)``, or ``cache=True``
on one read. A cached layer is read whole once per process and later reads,
bounding box reads included, are answered from that copy.
"""

from __future__ import annotations

import configparser
import io
import json
import logging
import os

log = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "geoappend.ini")
ENV_VAR = "GEOAPPEND_BOUNDARIES_URI"

_S3 = "s3://"

HOW_TO_SET = (
    "set the boundary location in one of three ways: base_uri in "
    "geoappend.ini, the GEOAPPEND_BOUNDARIES_URI environment variable, or "
    "--boundaries-dir; each takes a local folder built with "
    "build_boundaries.py or an s3:// URI")


# ---------------------------------------------------------------------------
# Configuration.
# ---------------------------------------------------------------------------


def _config() -> configparser.SectionProxy | None:
    """The [boundaries] section of geoappend.ini, or None when the file or
    the section is absent."""
    cp = configparser.ConfigParser()
    if not cp.read(CONFIG_FILE, encoding="utf-8") or not cp.has_section("boundaries"):
        return None
    return cp["boundaries"]


def default_base() -> str:
    """The boundary location: GEOAPPEND_BOUNDARIES_URI when set, else
    base_uri from geoappend.ini (a relative local path is taken from the
    directory holding geoappend.ini). Raises ValueError, naming the three
    ways to set it, when neither gives a location."""
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        return env
    cfg = _config()
    base = cfg.get("base_uri", "").strip() if cfg is not None else ""
    if not base:
        raise ValueError(f"no boundary location is configured: {HOW_TO_SET}")
    if is_s3(base) or os.path.isabs(base):
        return base
    return os.path.normpath(os.path.join(HERE, base))


def resolve_base(base: str | None) -> str:
    """base when given (a --boundaries-dir argument), else default_base()."""
    return base if base else default_base()


def region() -> str | None:
    """AWS region of the bucket: region in geoappend.ini when set, else the
    region of the standard AWS configuration (None lets boto3 decide)."""
    cfg = _config()
    value = cfg.get("region", "").strip() if cfg is not None else ""
    if value:
        return value
    return (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
            or None)


def require(base: str) -> str:
    """base unchanged when it exists, else a FileNotFoundError that says how
    to set the location."""
    reason = check(base)
    if reason:
        raise FileNotFoundError(f"boundary location {reason}; {HOW_TO_SET}")
    return base


# ---------------------------------------------------------------------------
# Paths.
# ---------------------------------------------------------------------------


def is_s3(path: str) -> bool:
    return isinstance(path, str) and path.startswith(_S3)


def _split(uri: str) -> tuple[str, str]:
    bucket, _, key = uri[len(_S3):].partition("/")
    return bucket, key


def _squash(key: str) -> str:
    """key with every run of slashes reduced to one."""
    while "//" in key:
        key = key.replace("//", "/")
    return key


def join(base: str, *parts: str) -> str:
    """Join path parts onto a local directory or an s3:// URI. On S3 a
    leading, trailing or repeated slash in base or a part never yields an
    empty key segment: join("s3://b/p//", "/a//b.shp") is "s3://b/p/a/b.shp"."""
    if is_s3(base):
        bucket, key = _split(base)
        segs = [_squash(key).strip("/")]
        segs += [_squash(str(p)).strip("/") for p in parts]
        key = "/".join(s for s in segs if s)
        return _S3 + bucket + ("/" + key if key else "")
    return os.path.join(base, *parts)


def dirname(path: str) -> str:
    """Parent of a local path (absolute) or of an s3:// URI. The bucket root
    is its own parent, as "/" is locally: dirname("s3://b") is "s3://b"."""
    if is_s3(path):
        bucket, key = _split(path)
        key = _squash(key).strip("/")
        parent = key.rsplit("/", 1)[0] if "/" in key else ""
        return _S3 + bucket + ("/" + parent if parent else "")
    return os.path.dirname(os.path.abspath(path))


def basename(path: str) -> str:
    if is_s3(path):
        return path.rstrip("/").rsplit("/", 1)[-1]
    return os.path.basename(path)


# ---------------------------------------------------------------------------
# S3 access (boto3 for listing and small reads, GDAL for layers).
# ---------------------------------------------------------------------------

_client = None
_exists_cache: dict[str, bool] = {}
_bytes_cache: dict[str, bytes] = {}
_layer_cache: dict[tuple, object] = {}
_info_cache: dict[str, dict] = {}
_gdal_creds: tuple | None = None
_use_layer_cache = False


def use_layer_cache(on: bool = True) -> None:
    """Turn the process layer cache on or off for every later read_file call
    that does not pass cache itself. Off by default (see the module notes)."""
    global _use_layer_cache
    _use_layer_cache = bool(on)


def _boto3():
    """boto3, imported only when an s3:// location is read."""
    try:
        import boto3
    except ImportError as err:
        raise ImportError(
            "reading an s3:// boundary location needs boto3 (pip install "
            "boto3); a local boundary folder does not") from err
    return boto3


def _s3():
    global _client
    if _client is None:
        _client = _boto3().session.Session().client("s3", region_name=region())
    return _client


def _not_found(err) -> bool:
    code = str(getattr(err, "response", {}).get("Error", {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


def _s3_prefix_has_objects(uri: str) -> bool:
    bucket, key = _split(uri)
    prefix = key.rstrip("/") + "/" if key else ""
    resp = _s3().list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
    return resp.get("KeyCount", 0) > 0


def exists(path: str) -> bool:
    """True when the file (or, for S3, the object or prefix) exists. A missing
    S3 object is False; any other S3 error (no credentials, access denied,
    network) is raised, so a broken connection is never mistaken for absent
    data."""
    if not is_s3(path):
        return os.path.exists(path)
    if path in _exists_cache:
        return _exists_cache[path]
    _boto3()
    from botocore.exceptions import ClientError

    bucket, key = _split(path)
    found = False
    if key and not key.endswith("/"):
        try:
            _s3().head_object(Bucket=bucket, Key=key)
            found = True
        except ClientError as err:
            if not _not_found(err):
                raise
    if not found:
        found = _s3_prefix_has_objects(path)
    _exists_cache[path] = found
    return found


def isfile(path: str) -> bool:
    """True for an existing local file or S3 object (not a directory or a
    bare prefix)."""
    if not is_s3(path):
        return os.path.isfile(path)
    bucket, key = _split(path)
    if not key or key.endswith("/"):
        return False
    _boto3()
    from botocore.exceptions import ClientError

    try:
        _s3().head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as err:
        if _not_found(err):
            return False
        raise


def isdir(path: str) -> bool:
    if not is_s3(path):
        return os.path.isdir(path)
    return _s3_prefix_has_objects(path)


def listdir(path: str) -> list[str]:
    """Sorted names directly under a local directory or an S3 prefix (file
    names and sub prefix names, like os.listdir). An S3 prefix with no
    objects lists as [], like an empty local directory (S3 has no empty
    directories, so an absent prefix lists the same way); a listing error
    (credentials, access, network) is raised."""
    if not is_s3(path):
        return sorted(os.listdir(path))
    bucket, key = _split(path)
    key = _squash(key).strip("/")
    prefix = key + "/" if key else ""
    names: set[str] = set()
    pages = _s3().get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix, Delimiter="/")
    for page in pages:
        for cp in page.get("CommonPrefixes", []):
            names.add(cp["Prefix"][len(prefix):].rstrip("/"))
        for obj in page.get("Contents", []):
            name = obj["Key"][len(prefix):]
            if name:
                names.add(name)
    return sorted(names)


def read_bytes(path: str) -> bytes:
    """Whole file contents, for small files. S3 objects are fetched into
    memory with get_object (kept for the rest of the process)."""
    if not is_s3(path):
        with open(path, "rb") as f:
            return f.read()
    if path not in _bytes_cache:
        bucket, key = _split(path)
        body = _s3().get_object(Bucket=bucket, Key=key)["Body"]
        try:
            data = body.read()
        finally:
            body.close()
        log.debug("boundary_store: read %s into memory (%d bytes)", path, len(data))
        _bytes_cache[path] = data
    return _bytes_cache[path]


def open_text(path: str, encoding: str | None = None, newline: str | None = None):
    """A text file object for a small file, UTF-8 unless encoding says
    otherwise, whatever the locale. Local files are opened with open(); S3
    objects are read into memory."""
    if not is_s3(path):
        return open(path, encoding=encoding or "utf-8", newline=newline)
    return io.TextIOWrapper(io.BytesIO(read_bytes(path)),
                            encoding=encoding or "utf-8", newline=newline)


def load_json(path: str):
    """Parsed JSON (GeoJSON) document from a local file or an S3 object,
    decoded as UTF-8 whatever the locale."""
    if not is_s3(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return json.loads(read_bytes(path))


def _configure_gdal() -> None:
    """Hand the AWS chain's current credentials to GDAL as in memory config
    options (refreshed when boto3 refreshes them)."""
    global _gdal_creds
    import pyogrio

    session = _boto3().session.Session()
    creds = session.get_credentials()
    if creds is None:
        raise RuntimeError(
            "no AWS credentials found in the standard chain; set AWS_PROFILE "
            "to a profile that can read the boundary location")
    frozen = creds.get_frozen_credentials()
    reg = region() or session.region_name
    current = (frozen.access_key, frozen.secret_key, frozen.token, reg)
    if current == _gdal_creds:
        return
    pyogrio.set_gdal_config_options({
        "AWS_ACCESS_KEY_ID": frozen.access_key,
        "AWS_SECRET_ACCESS_KEY": frozen.secret_key,
        "AWS_SESSION_TOKEN": frozen.token or None,
        "AWS_REGION": reg,
    })
    _gdal_creds = current


def gdal_path(path: str) -> str:
    """What geopandas / pyogrio can open directly: the /vsis3/ form of an
    s3:// URI (streamed by range requests, credentials configured), or the
    local path unchanged."""
    if not is_s3(path):
        return path
    _configure_gdal()
    bucket, key = _split(path)
    return f"/vsis3/{bucket}/{key}"


def same_object(a: str, b: str) -> bool:
    """True when a and b hold the same bytes: two S3 objects with equal size
    and ETag, or two local files with equal contents. False when either is
    absent or when one is local and the other on S3. Errors other than not
    found are raised."""
    if is_s3(a) != is_s3(b):
        return False
    if not is_s3(a):
        import filecmp

        if not (os.path.isfile(a) and os.path.isfile(b)):
            return False
        return filecmp.cmp(a, b, shallow=False)
    _boto3()
    from botocore.exceptions import ClientError

    heads = []
    for p in (a, b):
        bucket, key = _split(p)
        try:
            h = _s3().head_object(Bucket=bucket, Key=key)
        except ClientError as err:
            if _not_found(err):
                return False
            raise
        heads.append((h["ContentLength"], h["ETag"]))
    return heads[0] == heads[1]


def layer_info(path: str) -> dict:
    """pyogrio.read_info for the layer (header reads only: CRS, feature
    count, total_bounds, fields); kept for the process for S3 layers."""
    import pyogrio

    if not is_s3(path):
        return pyogrio.read_info(path)
    if path not in _info_cache:
        _info_cache[path] = pyogrio.read_info(gdal_path(path))
    return _info_cache[path]


def layer_crs(path: str):
    """The layer's CRS as pyogrio.read_info reports it (header reads only)."""
    return layer_info(path)["crs"]


def read_file(path: str, bbox: tuple | None = None, cache: bool | None = None,
              **kwargs):
    """gpd.read_file for a local path or an s3:// URI.

    Local paths are read exactly as before (bbox passed to the reader). An S3
    layer is streamed through /vsis3/. Without the process cache (the
    default) a bbox read is handed to GDAL and only the matching features are
    kept. With the cache (cache=True, or use_layer_cache(True) and cache
    left None) the layer is read whole once per process and kept in memory,
    and a bbox read returns the features whose geometry intersects the box,
    in file order. cache=False never uses the process cache."""
    import geopandas as gpd

    if not is_s3(path):
        if bbox is not None:
            kwargs["bbox"] = bbox
        return gpd.read_file(path, **kwargs)
    if cache is None:
        cache = _use_layer_cache
    if not cache:
        if bbox is not None:
            kwargs["bbox"] = bbox
        log.debug("boundary_store: streaming %s (not cached)", path)
        return gpd.read_file(gdal_path(path), **kwargs)
    key = (path, tuple(sorted(kwargs.items())))
    if key not in _layer_cache:
        log.debug("boundary_store: streaming %s into the process cache", path)
        _layer_cache[key] = gpd.read_file(gdal_path(path), **kwargs)
    gdf = _layer_cache[key]
    if bbox is None:
        return gdf.copy()
    import numpy as np
    from shapely.geometry import box

    hits = np.sort(gdf.sindex.query(box(*bbox), predicate="intersects"))
    return gdf.iloc[hits].reset_index(drop=True).copy()


def clear_cache() -> None:
    """Drop every in memory copy (layers, small files, existence checks)."""
    _exists_cache.clear()
    _bytes_cache.clear()
    _layer_cache.clear()
    _info_cache.clear()


def check(path: str) -> str | None:
    """None when path exists, else a plain reason it cannot be used (absent,
    or the error reaching it). Used by real_data.require, which fails a real
    data test with this reason."""
    try:
        if exists(path):
            return None
        return f"{path} does not exist"
    except Exception as err:  # credentials, network, access, boto3 missing
        return f"{path} is not reachable ({type(err).__name__}: {err})"


def configured() -> tuple[str | None, str | None]:
    """(location, None) for the configured boundary location, or (None,
    reason) when none is configured. real_data.configured_base builds the
    test gate on it."""
    try:
        return default_base(), None
    except ValueError as err:
        return None, str(err)
