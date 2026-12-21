#!/usr/bin/env python3
"""RUSTFS_ENDPOINT must be normalized before Minio() (deploy incident, zeromcp).

minio-py prepends the scheme itself: with RUSTFS_ENDPOINT=http://rustfs:9000 the
SDK builds http://http://rustfs:9000 and rejects the URL with "path in endpoint
is not allowed" — the tool failed even on `list`. The Go client already
normalizes the endpoint (internal/resources/rustfs_storage.go, rustfsEndpoint);
this mirrors it on the Python side: bare host[:port], scheme-derived secure when
RUSTFS_USE_SSL is unset, paths dropped.
"""

import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS_DIR))

if "minio" not in sys.modules:
    try:
        import minio  # noqa: F401
    except ImportError:
        _minio = types.ModuleType("minio")
        _minio.Minio = object  # type: ignore[attr-defined]
        _error = types.ModuleType("minio.error")
        _error.S3Error = Exception  # type: ignore[attr-defined]
        _minio.error = _error  # type: ignore[attr-defined]
        sys.modules["minio"] = _minio
        sys.modules["minio.error"] = _error

_MODULE_PATH = Path(__file__).resolve().parent / "main.py"
_SPEC = importlib.util.spec_from_file_location(
    "rustfs_storage_main_endpoint_normalization", _MODULE_PATH
)
rustfs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rustfs)  # type: ignore[union-attr]

# CI installs pytest and the tools' shared deps but NOT minio: when the stub
# above is in place the real-SDK regression cannot run and is skipped (declared
# skipif, per the repo rule that a tool test never silently drops out).
HAVE_REAL_MINIO = hasattr(sys.modules.get("minio"), "__version__")


class _FakeMinio:
    """Records how the client is constructed so the endpoint/secure are checked."""

    instances: list = []

    def __init__(self, endpoint, access_key=None, secret_key=None, secure=True, **_kwargs):
        self.endpoint = endpoint
        self.secure = secure
        self.listed = 0
        _FakeMinio.instances.append(self)

    def list_buckets(self):
        self.listed += 1
        return []


class TestNormalizeEndpoint(unittest.TestCase):
    def test_scheme_is_dropped(self):
        self.assertEqual(
            rustfs.normalize_rustfs_endpoint("http://rustfs:9000"),
            ("rustfs:9000", False),
        )

    def test_https_scheme_sets_secure(self):
        self.assertEqual(
            rustfs.normalize_rustfs_endpoint("https://rustfs.example:9000"),
            ("rustfs.example:9000", True),
        )

    def test_bare_host_port_is_untouched(self):
        self.assertEqual(
            rustfs.normalize_rustfs_endpoint("rustfs:9000"), ("rustfs:9000", False)
        )

    def test_path_is_dropped(self):
        self.assertEqual(
            rustfs.normalize_rustfs_endpoint("rustfs:9000/users"),
            ("rustfs:9000", False),
        )
        self.assertEqual(
            rustfs.normalize_rustfs_endpoint("http://rustfs:9000/health"),
            ("rustfs:9000", False),
        )

    def test_surrounding_whitespace_is_trimmed(self):
        self.assertEqual(
            rustfs.normalize_rustfs_endpoint("  http://rustfs:9000/  "),
            ("rustfs:9000", False),
        )

    def test_empty_stays_empty(self):
        self.assertEqual(rustfs.normalize_rustfs_endpoint(""), ("", False))


class TestClientUsesNormalizedEndpoint(unittest.TestCase):
    def setUp(self):
        _FakeMinio.instances = []

    def _client(self, env):
        base = {
            "RUSTFS_ACCESS_KEY_ID": "test-access",
            "RUSTFS_SECRET_ACCESS_KEY": "test-secret",
        }
        base.update(env)
        with patch.object(rustfs, "MINIO_AVAILABLE", True), patch.object(
            rustfs, "Minio", _FakeMinio
        ), patch.dict(os.environ, base, clear=False):
            for key in ("RUSTFS_ENDPOINT", "RUSTFS_USE_SSL"):
                if key not in env:
                    os.environ.pop(key, None)
            return rustfs.get_rustfs_client()

    def test_scheme_endpoint_is_accepted(self):
        client = self._client({"RUSTFS_ENDPOINT": "http://rustfs:9000"})
        self.assertIsNotNone(client)
        self.assertEqual(client.endpoint, "rustfs:9000")
        self.assertFalse(client.secure)
        self.assertEqual(client.listed, 1)

    def test_bare_endpoint_still_works(self):
        client = self._client({"RUSTFS_ENDPOINT": "rustfs:9000"})
        self.assertIsNotNone(client)
        self.assertEqual(client.endpoint, "rustfs:9000")
        self.assertFalse(client.secure)

    def test_https_endpoint_sets_secure(self):
        client = self._client({"RUSTFS_ENDPOINT": "https://rustfs:9000"})
        self.assertIsNotNone(client)
        self.assertEqual(client.endpoint, "rustfs:9000")
        self.assertTrue(client.secure)

    def test_explicit_use_ssl_overrides_scheme(self):
        client = self._client(
            {"RUSTFS_ENDPOINT": "https://rustfs:9000", "RUSTFS_USE_SSL": "false"}
        )
        self.assertIsNotNone(client)
        self.assertFalse(client.secure)

        client = self._client(
            {"RUSTFS_ENDPOINT": "http://rustfs:9000", "RUSTFS_USE_SSL": "true"}
        )
        self.assertIsNotNone(client)
        self.assertTrue(client.secure)

    def test_path_in_endpoint_is_dropped(self):
        client = self._client({"RUSTFS_ENDPOINT": "rustfs:9000/users"})
        self.assertIsNotNone(client)
        self.assertEqual(client.endpoint, "rustfs:9000")


class TestRealMinioAcceptsNormalizedEndpoint(unittest.TestCase):
    """The regression itself: the real SDK rejects the raw scheme endpoint."""

    def setUp(self):
        if not HAVE_REAL_MINIO:
            self.skipTest("minio SDK not installed (stub in place)")
        from minio import Minio

        self.Minio = Minio

    def test_raw_scheme_endpoint_raises_in_sdk(self):
        with self.assertRaises(ValueError) as ctx:
            self.Minio("http://rustfs:9000", access_key="a", secret_key="b", secure=False)
        self.assertIn("path in endpoint is not allowed", str(ctx.exception))

    def test_normalized_endpoint_builds_a_client(self):
        host, secure = rustfs.normalize_rustfs_endpoint("http://rustfs:9000")
        client = self.Minio(host, access_key="a", secret_key="b", secure=secure)
        self.assertIn("rustfs:9000", client._base_url.host)


class TestPublicUrlRewriteWithSchemeEndpoint(unittest.TestCase):
    def test_rewrites_when_endpoint_carries_scheme(self):
        presigned = (
            "http://rustfs:9000/users/alice/report.pdf"
            "?X-Amz-Signature=abc123&X-Amz-Expires=3600"
        )
        with patch.dict(
            os.environ,
            {
                "RUSTFS_ENDPOINT": "http://rustfs:9000",
                "RUSTFS_PUBLIC_URL": "http://192.0.2.10:9000",
            },
        ):
            rewritten = rustfs.rewrite_to_public_url(presigned)

        self.assertEqual(
            rewritten,
            "http://192.0.2.10:9000/users/alice/report.pdf"
            "?X-Amz-Signature=abc123&X-Amz-Expires=3600",
        )


if __name__ == "__main__":
    unittest.main()
