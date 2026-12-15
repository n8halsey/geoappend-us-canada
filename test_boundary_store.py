"""Synthetic tests for boundary_store.py, its S3 branches included, with no
network and no real boundary data.

S3 is a moto server started on 127.0.0.1 for this module (moto's standalone
server mode, run in a thread), so boto3 and GDAL's /vsis3/ reader both reach
the same fake bucket: boto3 through AWS_ENDPOINT_URL_S3, GDAL through its
AWS_S3_ENDPOINT, AWS_HTTPS and AWS_VIRTUAL_HOSTING config options. The fake
credentials live in a temporary AWS shared credentials file named by
AWS_PROFILE, so the tests can check that boundary_store never copies
credentials into os.environ. Every environment variable and GDAL option set
here is restored when the module ends, before the real data suites run.

The S3 tests need boto3 and moto[server] (both in requirements.txt), and the
layer tests also need geopandas; without them those tests skip and the path,
local encoding and real data gate tests still run. The real data gate tests
check the rule in real_data.py for when a boundary location counts as
configured.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import boundary_store as store
import real_data

try:  # the S3 tests need boto3 and a local moto server
    import boto3
    from botocore.exceptions import ClientError
    from botocore.stub import Stubber
    from moto.server import ThreadedMotoServer
    HAS_MOTO = True
except Exception:  # pragma: no cover - environment without boto3 or moto
    HAS_MOTO = False

try:  # GDAL options for /vsis3/ and the layer tests
    import pyogrio
    import geopandas  # noqa: F401
    HAS_GP = True
except Exception:  # pragma: no cover - environment without geopandas
    HAS_GP = False

NO_MOTO = "boto3 and moto[server] (requirements.txt) not importable"
NO_GP = "geopandas/pyogrio not importable in this interpreter"

HERE = os.path.dirname(os.path.abspath(__file__))

FAKE_KEY = "AKIAGEOAPPENDTESTKEY0"
FAKE_SECRET = "geoappend-test-secret-never-in-environ"
CRED_ENV = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
            "AWS_SECURITY_TOKEN")
GDAL_ENDPOINT_OPTIONS = ("AWS_S3_ENDPOINT", "AWS_HTTPS", "AWS_VIRTUAL_HOSTING")

_server = None
_env_patch = None
_tmp = None


def _reset_store() -> None:
    store.clear_cache()
    store.use_layer_cache(False)
    store._client = None
    store._gdal_creds = None


def setUpModule():
    global _server, _env_patch, _tmp
    if not HAS_MOTO:
        return
    _server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    _server.start()
    host, port = _server.get_host_and_port()
    _tmp = tempfile.TemporaryDirectory()
    creds = os.path.join(_tmp.name, "credentials")
    config = os.path.join(_tmp.name, "config")
    with open(creds, "w") as f:
        f.write(f"[geoappend-test]\naws_access_key_id = {FAKE_KEY}\n"
                f"aws_secret_access_key = {FAKE_SECRET}\n")
    with open(config, "w") as f:
        f.write("[profile geoappend-test]\nregion = us-east-1\n")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("AWS_") and k != store.ENV_VAR}
    env.update({
        "AWS_PROFILE": "geoappend-test",
        "AWS_SHARED_CREDENTIALS_FILE": creds,
        "AWS_CONFIG_FILE": config,
        "AWS_ENDPOINT_URL_S3": f"http://{host}:{port}",
    })
    _env_patch = mock.patch.dict(os.environ, env, clear=True)
    _env_patch.start()
    if HAS_GP:
        pyogrio.set_gdal_config_options({
            "AWS_S3_ENDPOINT": f"{host}:{port}",
            "AWS_HTTPS": "NO",
            "AWS_VIRTUAL_HOSTING": "FALSE",
        })
    _reset_store()


def tearDownModule():
    if HAS_GP:
        pyogrio.set_gdal_config_options({k: None for k in GDAL_ENDPOINT_OPTIONS})
        pyogrio.set_gdal_config_options({k: None for k in (
            "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
            "AWS_REGION")})
    _reset_store()
    if _env_patch is not None:
        _env_patch.stop()
    if _server is not None:
        _server.stop()
    if _tmp is not None:
        _tmp.cleanup()


def _client():
    return boto3.session.Session().client("s3", region_name="us-east-1")


_bucket_seq = [0]


def _new_bucket() -> str:
    _bucket_seq[0] += 1
    name = f"geoappend-test-{os.getpid()}-{_bucket_seq[0]}"
    _client().create_bucket(Bucket=name)
    return name


def _put(bucket: str, key: str, body: bytes) -> None:
    _client().put_object(Bucket=bucket, Key=key, Body=body)


# ---------------------------------------------------------------------------
# Paths (no S3 call).
# ---------------------------------------------------------------------------


class PathTests(unittest.TestCase):
    def test_join_trailing_leading_and_internal_double_slashes(self):
        self.assertEqual(store.join("s3://b/p/", "x.shp"), "s3://b/p/x.shp")
        self.assertEqual(store.join("s3://b/p", "/x/", "y.shp"), "s3://b/p/x/y.shp")
        self.assertEqual(store.join("s3://b/p//q/", "a//b.shp"), "s3://b/p/q/a/b.shp")
        self.assertEqual(store.join("s3://b", "x"), "s3://b/x")
        self.assertEqual(store.join("s3://b/", "", "x"), "s3://b/x")
        self.assertEqual(store.join("s3://b/p/"), "s3://b/p")

    def test_join_local_unchanged(self):
        self.assertEqual(store.join("/tmp/a", "b", "c.shp"),
                         os.path.join("/tmp/a", "b", "c.shp"))

    def test_dirname(self):
        self.assertEqual(store.dirname("s3://b/p/x.shp"), "s3://b/p")
        self.assertEqual(store.dirname("s3://b/p/"), "s3://b")
        self.assertEqual(store.dirname("s3://b/x"), "s3://b")
        # The bucket root is its own parent, like os.path.dirname("/").
        self.assertEqual(store.dirname("s3://b"), "s3://b")
        self.assertEqual(store.dirname("s3://b/"), "s3://b")
        self.assertEqual(store.dirname("s3://b/p//x.shp"), "s3://b/p")

    def test_basename(self):
        self.assertEqual(store.basename("s3://b/p/x.shp"), "x.shp")
        self.assertEqual(store.basename("s3://b/p/"), "p")

    def test_gdal_path_local_unchanged(self):
        self.assertEqual(store.gdal_path("/tmp/x.shp"), "/tmp/x.shp")


# ---------------------------------------------------------------------------
# S3 through boto3 (exists, listdir, small reads, caches).
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MOTO, NO_MOTO)
class S3SmallFileTests(unittest.TestCase):
    def setUp(self):
        _reset_store()
        self.bucket = _new_bucket()
        self.base = f"s3://{self.bucket}/data/"

    def tearDown(self):
        _reset_store()

    def test_exists(self):
        _put(self.bucket, "data/a.csv", b"x")
        _put(self.bucket, "data/layer/l.shp", b"x")
        self.assertTrue(store.exists(store.join(self.base, "a.csv")))
        self.assertTrue(store.exists(store.join(self.base, "layer")))
        self.assertTrue(store.exists(self.base))
        self.assertFalse(store.exists(store.join(self.base, "absent.csv")))
        self.assertFalse(store.exists(store.join(self.base, "lay")))
        self.assertIsNone(store.check(store.join(self.base, "a.csv")))
        self.assertIn("does not exist", store.check(store.join(self.base, "b.csv")))

    def test_access_error_raises_and_is_never_read_as_absent(self):
        path = store.join(self.base, "denied.csv")
        client = store._s3()
        with Stubber(client) as stub:
            stub.add_client_error("head_object", service_error_code="AccessDenied",
                                  service_message="Access Denied",
                                  http_status_code=403)
            with self.assertRaises(ClientError):
                store.exists(path)
        self.assertNotIn(path, store._exists_cache)
        with Stubber(client) as stub:
            stub.add_client_error("head_object", service_error_code="AccessDenied",
                                  http_status_code=403)
            reason = store.check(path)
        self.assertIn("is not reachable", reason)
        self.assertIn("AccessDenied", reason)

    def test_listing_errors_raise(self):
        client = store._s3()
        with Stubber(client) as stub:
            stub.add_client_error("list_objects_v2", service_error_code="AccessDenied",
                                  http_status_code=403)
            with self.assertRaises(ClientError):
                store.listdir(self.base)

    def test_listdir_paginates_and_never_matches_a_sibling_prefix(self):
        client = _client()
        for i in range(1005):
            client.put_object(Bucket=self.bucket, Key=f"data/many/f{i:04d}.txt", Body=b"")
        _put(self.bucket, "data/many/sub/inner.txt", b"")
        _put(self.bucket, "data/many2/sibling.txt", b"")
        _put(self.bucket, "data/manyx", b"")
        names = store.listdir(store.join(self.base, "many"))
        self.assertEqual(len(names), 1006)
        self.assertEqual(names[0], "f0000.txt")
        self.assertEqual(names[-1], "sub")
        self.assertNotIn("sibling.txt", names)
        self.assertNotIn("many2", names)
        self.assertEqual(store.listdir(store.join(self.base, "many/")), names)

    def test_empty_prefix_lists_like_an_empty_local_directory(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(store.listdir(d), [])
        self.assertEqual(store.listdir(store.join(self.base, "nothing")), [])

    def test_read_bytes_load_json_and_open_text(self):
        doc = {"name": "Québec", "n": 1}
        _put(self.bucket, "data/doc.geojson", json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        _put(self.bucket, "data/latin.csv", "a,b\r\nÎle,1\r\n".encode("latin-1"))
        _put(self.bucket, "data/utf8.csv", "a,b\r\nÎle,1\r\n".encode("utf-8"))
        p = store.join(self.base, "doc.geojson")
        self.assertEqual(store.read_bytes(p),
                         json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(store.load_json(p), doc)
        with store.open_text(store.join(self.base, "utf8.csv"), newline="") as f:
            self.assertEqual(f.read(), "a,b\r\nÎle,1\r\n")
        with store.open_text(store.join(self.base, "utf8.csv")) as f:
            self.assertEqual(f.read(), "a,b\nÎle,1\n")
        with store.open_text(store.join(self.base, "latin.csv"), encoding="latin-1",
                             newline="") as f:
            self.assertEqual(f.read(), "a,b\r\nÎle,1\r\n")
        with self.assertRaises(UnicodeDecodeError):
            with store.open_text(store.join(self.base, "latin.csv")) as f:
                f.read()

    def test_caches_keep_two_locations_apart(self):
        other = _new_bucket()
        _put(self.bucket, "data/same.json", b'{"where": "first"}')
        _put(other, "data/same.json", b'{"where": "second"}')
        _put(self.bucket, "data/only-first.csv", b"x")
        base2 = f"s3://{other}/data/"
        self.assertEqual(store.load_json(store.join(self.base, "same.json")),
                         {"where": "first"})
        self.assertEqual(store.load_json(store.join(base2, "same.json")),
                         {"where": "second"})
        self.assertTrue(store.exists(store.join(self.base, "only-first.csv")))
        self.assertFalse(store.exists(store.join(base2, "only-first.csv")))

    def test_clear_cache(self):
        p = store.join(self.base, "v.txt")
        _put(self.bucket, "data/v.txt", b"one")
        self.assertFalse(store.exists(store.join(self.base, "w.txt")))
        self.assertEqual(store.read_bytes(p), b"one")
        _put(self.bucket, "data/v.txt", b"two")
        _put(self.bucket, "data/w.txt", b"x")
        self.assertEqual(store.read_bytes(p), b"one")   # kept for the process
        self.assertFalse(store.exists(store.join(self.base, "w.txt")))
        store.clear_cache()
        self.assertEqual(store.read_bytes(p), b"two")
        self.assertTrue(store.exists(store.join(self.base, "w.txt")))

    def test_same_object(self):
        _put(self.bucket, "data/a.shp", b"geometry bytes")
        _put(self.bucket, "data/b.shp", b"geometry bytes")
        _put(self.bucket, "data/c.shp", b"other bytes!!!")
        a, b, c = (store.join(self.base, n) for n in ("a.shp", "b.shp", "c.shp"))
        self.assertTrue(store.same_object(a, b))
        self.assertFalse(store.same_object(a, c))
        self.assertFalse(store.same_object(a, store.join(self.base, "absent.shp")))
        with tempfile.TemporaryDirectory() as d:
            for n, body in (("a", b"xy"), ("b", b"xy"), ("c", b"xz")):
                with open(os.path.join(d, n), "wb") as f:
                    f.write(body)
            self.assertTrue(store.same_object(os.path.join(d, "a"), os.path.join(d, "b")))
            self.assertFalse(store.same_object(os.path.join(d, "a"), os.path.join(d, "c")))
            self.assertFalse(store.same_object(os.path.join(d, "a"), a))

    def test_real_data_gate_fails_on_a_wrong_prefix(self):
        _put(self.bucket, "data/present.csv", b"x")
        with mock.patch.dict(os.environ, {store.ENV_VAR: f"s3://{self.bucket}/wrong-prefix/"}):
            real_data._checked.clear()
            with self.assertRaises(real_data.RealDataUnavailable) as cm:
                real_data.require("present.csv")
            self.assertIn("does not exist", str(cm.exception))
        with mock.patch.dict(os.environ, {store.ENV_VAR: self.base}):
            real_data._checked.clear()
            self.assertEqual(real_data.require("present.csv"), self.base)
        real_data._checked.clear()


# ---------------------------------------------------------------------------
# S3 through GDAL /vsis3/ (layers).
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MOTO and HAS_GP, f"{NO_MOTO}, or {NO_GP}")
class S3LayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import geopandas as gpd
        from shapely.geometry import box

        _reset_store()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.local = os.path.join(cls.tmp.name, "squares.shp")
        gdf = gpd.GeoDataFrame(
            {"ID": ["a", "b", "c"], "NAME": ["Ouest", "Québec", "Est"]},
            geometry=[box(0, 0, 1, 1), box(2, 0, 3, 1), box(4, 0, 5, 1)],
            crs="EPSG:4326")
        gdf.to_file(cls.local, driver="ESRI Shapefile", encoding="UTF-8")
        cls.bucket = _new_bucket()
        for name in sorted(os.listdir(cls.tmp.name)):
            with open(os.path.join(cls.tmp.name, name), "rb") as f:
                _put(cls.bucket, f"data/squares/{name}", f.read())
        cls.path = f"s3://{cls.bucket}/data/squares/squares.shp"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        _reset_store()

    def setUp(self):
        store.clear_cache()
        store.use_layer_cache(False)

    def _local(self, **kw):
        import geopandas as gpd
        return gpd.read_file(self.local, **kw)

    def test_default_read_streams_without_keeping_the_layer(self):
        got = store.read_file(self.path)
        self.assertEqual(got.to_wkb().values.tolist(), self._local().to_wkb().values.tolist())
        self.assertEqual(store._layer_cache, {})
        self.assertEqual(store.gdal_path(self.path),
                         f"/vsis3/{self.bucket}/data/squares/squares.shp")

    def test_bbox_read_without_cache_keeps_only_matching_features(self):
        bbox = (1.5, 0.2, 3.5, 0.8)
        got = store.read_file(self.path, bbox=bbox)
        self.assertEqual(list(got["ID"]), ["b"])
        self.assertEqual(list(got["NAME"]), ["Québec"])
        self.assertEqual(list(got["ID"]), list(self._local(bbox=bbox)["ID"]))
        self.assertEqual(store._layer_cache, {})

    def test_process_cache_is_an_explicit_choice(self):
        store.use_layer_cache(True)
        bbox = (0.5, 0.5, 2.5, 0.6)
        whole = store.read_file(self.path)
        self.assertEqual(len(store._layer_cache), 1)
        got = store.read_file(self.path, bbox=bbox)
        self.assertEqual(len(store._layer_cache), 1)
        self.assertEqual(list(got["ID"]), list(self._local(bbox=bbox)["ID"]))
        self.assertEqual(list(got["ID"]), ["a", "b"])
        # A returned frame is a copy: changing it leaves the cached layer alone.
        whole.loc[0, "ID"] = "changed"
        self.assertEqual(store.read_file(self.path)["ID"].tolist(), ["a", "b", "c"])
        # cache=False skips the process cache even when it is on.
        store.clear_cache()
        store.read_file(self.path, cache=False)
        self.assertEqual(store._layer_cache, {})
        # cache=True uses it even when it is off.
        store.use_layer_cache(False)
        store.read_file(self.path, cache=True)
        self.assertEqual(len(store._layer_cache), 1)

    def test_layer_info_and_crs_from_the_header(self):
        info = store.layer_info(self.path)
        self.assertEqual(info["features"], 3)
        self.assertEqual(tuple(round(v, 6) for v in info["total_bounds"]),
                         (0.0, 0.0, 5.0, 1.0))
        self.assertEqual(store.layer_crs(self.path), "EPSG:4326")

    def test_attribute_only_read(self):
        got = store.read_file(self.path, ignore_geometry=True, fid_as_index=True)
        self.assertEqual(list(got.index), [0, 1, 2])
        self.assertEqual(list(got["NAME"]), ["Ouest", "Québec", "Est"])

    def test_credentials_never_placed_in_environ(self):
        before = dict(os.environ)
        store.exists(self.path)
        store.read_bytes(self.path.replace(".shp", ".prj"))
        store.read_file(self.path, bbox=(0, 0, 1, 1))
        store.layer_crs(self.path)
        self.assertEqual(dict(os.environ), before)
        for k in CRED_ENV:
            self.assertNotIn(k, os.environ)
        self.assertFalse([k for k, v in os.environ.items() if FAKE_SECRET in v])
        self.assertEqual(pyogrio.get_gdal_config_option("AWS_ACCESS_KEY_ID"), FAKE_KEY)


# ---------------------------------------------------------------------------
# When the real data gate counts a boundary location as configured.
# ---------------------------------------------------------------------------


class RealDataGateTests(unittest.TestCase):
    """real_data.configured_base and require: skip only when no location is
    configured (including a geoappend.ini local folder that does not exist,
    the shipped ./boundaries before it is built), fail with the reason
    otherwise."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        real_data._checked.clear()
        self.addCleanup(real_data._checked.clear)
        env = {k: v for k, v in os.environ.items()
               if k not in (store.ENV_VAR, real_data.SOURCE_ENV_VAR)}
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def _ini(self, base_uri: str) -> None:
        ini = os.path.join(self.tmp.name, "geoappend.ini")
        with open(ini, "w", encoding="utf-8") as f:
            f.write(f"[boundaries]\nbase_uri = {base_uri}\nregion =\n")
        patch = mock.patch.object(store, "CONFIG_FILE", ini)
        patch.start()
        self.addCleanup(patch.stop)

    def test_ini_local_folder_that_does_not_exist_skips(self):
        self._ini(os.path.join(self.tmp.name, "boundaries"))
        self.assertIsNone(real_data.configured_base())
        with self.assertRaises(unittest.SkipTest) as cm:
            real_data.require(real_data.US_COUNTY_SHP, geopandas=True)
        self.assertIn("GEOAPPEND_BOUNDARIES_URI", str(cm.exception))
        with self.assertRaises(unittest.SkipTest):
            real_data.canada_source()

    def test_no_base_uri_skips(self):
        self._ini("")
        self.assertIsNone(real_data.configured_base())
        with self.assertRaises(unittest.SkipTest):
            real_data.require(real_data.US_COUNTY_SHP)

    def test_ini_local_folder_that_exists_is_configured_and_fails_on_a_missing_layer(self):
        d = os.path.join(self.tmp.name, "boundaries")
        os.makedirs(d)
        self._ini(d)
        self.assertEqual(real_data.configured_base(), d)
        with self.assertRaises(real_data.RealDataUnavailable) as cm:
            real_data.require(real_data.US_COUNTY_SHP)
        self.assertIn("does not exist", str(cm.exception))
        with open(os.path.join(d, "states.geojson"), "w") as f:
            f.write("{}")
        self.assertEqual(real_data.require("states.geojson"), d)

    def test_environment_variable_always_counts_as_configured(self):
        self._ini(os.path.join(self.tmp.name, "boundaries"))
        missing = os.path.join(self.tmp.name, "nowhere")
        with mock.patch.dict(os.environ, {store.ENV_VAR: missing}):
            self.assertEqual(real_data.configured_base(), missing)
            with self.assertRaises(real_data.RealDataUnavailable) as cm:
                real_data.require(real_data.US_COUNTY_SHP)
            self.assertIn("does not exist", str(cm.exception))

    def test_ini_s3_uri_counts_as_configured(self):
        self._ini("s3://example-bucket/boundaries/")
        self.assertEqual(real_data.configured_base(),
                         "s3://example-bucket/boundaries/")

    def test_canada_source(self):
        d = os.path.join(self.tmp.name, "boundaries")
        os.makedirs(d)
        self._ini(d)
        # No source configured: skipped.
        with self.assertRaises(unittest.SkipTest):
            real_data.canada_source()
        # statcan_source at the boundary location is used when it is there.
        os.makedirs(os.path.join(d, real_data.SOURCE_DIR_NAME))
        with open(os.path.join(d, real_data.SOURCE_DIR_NAME, "x.shp"), "w") as f:
            f.write("x")
        real_data._checked.clear()
        self.assertEqual(real_data.canada_source(),
                         os.path.join(d, real_data.SOURCE_DIR_NAME))
        # A source named by the environment variable must be there.
        absent = os.path.join(self.tmp.name, "absent-source")
        with mock.patch.dict(os.environ, {real_data.SOURCE_ENV_VAR: absent}):
            with self.assertRaises(real_data.RealDataUnavailable) as cm:
                real_data.canada_source()
            self.assertIn("does not exist", str(cm.exception))


# ---------------------------------------------------------------------------
# Local reads decode UTF-8 whatever the locale.
# ---------------------------------------------------------------------------


class LocalEncodingTests(unittest.TestCase):
    def test_local_open_text_and_load_json_read_utf8_in_a_c_locale(self):
        with tempfile.TemporaryDirectory() as d:
            j = os.path.join(d, "doc.geojson")
            t = os.path.join(d, "doc.csv")
            with open(j, "w", encoding="utf-8") as f:
                json.dump({"name": "Québec"}, f, ensure_ascii=False)
            with open(t, "w", encoding="utf-8", newline="") as f:
                f.write("name\r\nÎle-du-Prince-Édouard\r\n")
            code = ("import boundary_store as s, sys\n"
                    "print(ascii(s.load_json(sys.argv[1])['name']))\n"
                    "print(ascii(s.open_text(sys.argv[2], newline='').read()))\n")
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("LC_") and k != "LANG"}
            env.update({"LC_ALL": "C", "PYTHONUTF8": "0"})
            r = subprocess.run([sys.executable, "-c", code, j, t], cwd=HERE,
                               env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(),
                         [ascii("Québec"), ascii("name\r\nÎle-du-Prince-Édouard\r\n")])


if __name__ == "__main__":
    unittest.main()
