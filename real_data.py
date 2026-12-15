"""The one gate every real data test passes through.

Real data tests read the configured boundary location (``base_uri`` in
``geoappend.ini``, or ``GEOAPPEND_BOUNDARIES_URI``) in place. When a location
is configured, an unreachable location, bad credentials, a wrong prefix, a
missing layer or a missing geopandas FAILS the test with the reason; nothing
passes by silently not checking. The only skip is for a boundary location
that is not configured (``configured_base``):

* ``GEOAPPEND_BOUNDARIES_URI`` set, local folder or ``s3://`` URI: configured.
* ``base_uri`` in ``geoappend.ini`` naming an ``s3://`` URI: configured.
* ``base_uri`` naming a local folder that exists: configured.
* ``base_uri`` naming a local folder that does not exist, which is the state
  of a fresh clone before ``build_boundaries.py`` has written the default
  ``./boundaries``, or no ``base_uri`` at all: not configured, so the real
  data tests skip and say how to set a location.

geopandas is a listed requirement (``requirements.txt``), so a real data test
that needs it fails, rather than skips, when a location is configured and
geopandas cannot be imported.

The Statistics Canada source files a few tests compare against are an
optional input of their own (``canada_source``): ``GEOAPPEND_CANADA_SOURCE_DIR``
when it is set, which then must be reachable, else ``statcan_source`` at the
configured boundary location when it is there. With neither, those tests skip.

``RealDataTestCase`` also turns on the process layer cache
(``boundary_store.use_layer_cache``): the suite reads the same S3 layers many
times, so it keeps each one in memory once, while a command line run keeps the
default low memory path.
"""

from __future__ import annotations

import os
import unittest

import boundary_store as store

SOURCE_ENV_VAR = "GEOAPPEND_CANADA_SOURCE_DIR"
SOURCE_DIR_NAME = "statcan_source"


class RealDataUnavailable(AssertionError):
    """The configured boundary location cannot serve a real data test."""


_checked: dict[str, str | None] = {}


def configured_base() -> str | None:
    """The configured boundary location, or None when none is configured (see
    the module notes for the rule)."""
    if os.environ.get(store.ENV_VAR, "").strip():
        return store.default_base()
    base, _reason = store.configured()
    if base is None:
        return None
    if not store.is_s3(base) and not os.path.exists(base):
        return None
    return base


def _problem(path: str) -> str | None:
    if path not in _checked:
        _checked[path] = store.check(path)
    return _checked[path]


def _require_geopandas() -> None:
    try:
        import geopandas as _gpd  # noqa: F401
        import shapely as _shapely  # noqa: F401
    except Exception as err:
        raise RealDataUnavailable(
            f"geopandas is required (requirements.txt) for real data tests "
            f"but cannot be imported: {type(err).__name__}: {err}") from err


def require(*relative_paths: str, geopandas: bool = False) -> str:
    """The configured boundary location, after checking that every path under
    it exists. Raises unittest.SkipTest only when no boundary location is
    configured; otherwise raises RealDataUnavailable with the reason when a
    path is absent or cannot be reached, or when geopandas is needed and
    cannot be imported."""
    base = configured_base()
    if base is None:
        raise unittest.SkipTest(
            f"no boundary location configured; {store.HOW_TO_SET}")
    if geopandas:
        _require_geopandas()
    problems = [p for p in (_problem(store.join(base, rel))
                            for rel in relative_paths) if p]
    if problems:
        raise RealDataUnavailable(
            "real data test cannot run against the configured boundary "
            "location: " + "; ".join(problems))
    return base


def canada_source() -> str:
    """The Statistics Canada source location: GEOAPPEND_CANADA_SOURCE_DIR when
    set (a local folder or an s3:// URI), else statcan_source at the
    configured boundary location. Raises RealDataUnavailable with the reason
    when GEOAPPEND_CANADA_SOURCE_DIR names a location that is absent or
    cannot be reached, or when the boundary location cannot be reached; raises
    unittest.SkipTest when neither gives a source location."""
    env = os.environ.get(SOURCE_ENV_VAR, "").strip()
    if env:
        problem = _problem(env)
        if problem:
            raise RealDataUnavailable(
                f"{SOURCE_ENV_VAR} cannot be used: {problem}")
        return env
    base = require()
    src = store.join(base, SOURCE_DIR_NAME)
    try:
        present = store.exists(src)
    except Exception as err:  # credentials, network, access, boto3 missing
        raise RealDataUnavailable(
            f"Statistics Canada source cannot be checked: {src} is not "
            f"reachable ({type(err).__name__}: {err})") from err
    if present:
        return src
    raise unittest.SkipTest(
        f"no Statistics Canada source configured: set {SOURCE_ENV_VAR}, or "
        f"put {SOURCE_DIR_NAME}/ at the boundary location ({base})")


US_COUNTY_SHP = "cb_2024_us_county_500k/cb_2024_us_county_500k.shp"


def canada_layers() -> tuple[str, ...]:
    """Relative paths of the five Statistics Canada layers."""
    import geolib

    return tuple(f"{n}/{n}.shp" for n in geolib.CA_LAYERS)


class RealDataTestCase(unittest.TestCase):
    """Base class of every real data test class. REQUIRES lists the paths,
    relative to the boundary location, the class reads; REQUIRES_GEOPANDAS
    marks classes that need geopandas. setUpClass sets cls.real_dir or fails
    the whole class with the reason (or skips it when no boundary location is
    configured)."""

    REQUIRES: tuple[str, ...] = ()
    REQUIRES_GEOPANDAS = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.real_dir = require(*cls.REQUIRES, geopandas=cls.REQUIRES_GEOPANDAS)
        store.use_layer_cache(True)
