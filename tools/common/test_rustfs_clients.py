"""Regression tests for the RustFS client factories and their access paths."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

TOOLS_DIR = Path(__file__).resolve().parents[1]
CLIENT_FACTORIES = [
    ("canvas_diagram", "get_rustfs_client", False),
    ("case_evidence", "get_rustfs_client", True),
    ("data_analysis", "get_rustfs_s3_client", False),
]


def load_tool(name):
    spec = importlib.util.spec_from_file_location(
        f"{name}_rustfs_client_test", TOOLS_DIR / name / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=CLIENT_FACTORIES, ids=[item[0] for item in CLIENT_FACTORIES])
def rustfs_client(request, monkeypatch):
    name, factory_name, checks_connection = request.param
    module = load_tool(name)
    monkeypatch.setattr(module, "MINIO_AVAILABLE", True)
    monkeypatch.setenv("RUSTFS_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("RUSTFS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.delenv("RUSTFS_ENDPOINT", raising=False)
    monkeypatch.delenv("RUSTFS_USE_SSL", raising=False)
    return module, getattr(module, factory_name), checks_connection


@pytest.mark.parametrize(
    "endpoint, ssl_override, expected_host, secure",
    [
        (None, None, "rustfs:9000", False),
        ("rustfs:9000", None, "rustfs:9000", False),
        ("http://rustfs:9000", None, "rustfs:9000", False),
        ("  https://rustfs:9000/health  ", " ", "rustfs:9000", True),
        ("https://rustfs:9000", "false", "rustfs:9000", False),
        ("http://[2001:db8::1]:9000/status", " TRUE ", "[2001:db8::1]:9000", True),
        ("rustfs:9000/health", None, "rustfs:9000", False),
    ],
)
def test_minio_receives_normalized_config(
    rustfs_client, monkeypatch, endpoint, ssl_override, expected_host, secure
):
    module, factory, checks_connection = rustfs_client
    if endpoint is not None:
        monkeypatch.setenv("RUSTFS_ENDPOINT", endpoint)
    if ssl_override is not None:
        monkeypatch.setenv("RUSTFS_USE_SSL", ssl_override)
    constructor = Mock()
    monkeypatch.setattr(module, "Minio", constructor)

    assert factory() is constructor.return_value
    constructor.assert_called_once_with(
        expected_host, access_key="test-access", secret_key="test-secret", secure=secure
    )
    assert constructor.return_value.list_buckets.call_count == int(checks_connection)


@pytest.mark.parametrize("endpoint", [" ", "http://[::1"])
def test_invalid_endpoint_does_not_create_client(rustfs_client, monkeypatch, endpoint):
    module, factory, _ = rustfs_client
    monkeypatch.setenv("RUSTFS_ENDPOINT", endpoint)
    constructor = Mock()
    monkeypatch.setattr(module, "Minio", constructor)

    assert factory() is None
    constructor.assert_not_called()


@pytest.mark.parametrize("key", ["RUSTFS_ACCESS_KEY_ID", "RUSTFS_SECRET_ACCESS_KEY"])
def test_missing_credentials_do_not_create_client(rustfs_client, monkeypatch, key):
    module, factory, _ = rustfs_client
    monkeypatch.delenv(key)
    constructor = Mock()
    monkeypatch.setattr(module, "Minio", constructor)

    assert factory() is None
    constructor.assert_not_called()


def test_real_minio_accepts_url_configuration(rustfs_client, monkeypatch):
    minio = pytest.importorskip("minio", reason="requires the MinIO SDK")
    if not getattr(minio, "__version__", None):
        pytest.skip("requires the real MinIO SDK")
    module, factory, checks_connection = rustfs_client
    monkeypatch.setenv("RUSTFS_ENDPOINT", "https://rustfs:9000")
    monkeypatch.setattr(module, "Minio", minio.Minio)

    with patch.object(minio.Minio, "list_buckets", return_value=[]) as list_buckets:
        client = factory()

    assert isinstance(client, minio.Minio)
    assert client._base_url.host == "rustfs:9000"
    assert client._base_url.is_https
    assert list_buckets.call_count == int(checks_connection)


def test_canvas_public_url_rewrite_uses_normalized_host(monkeypatch):
    canvas = load_tool("canvas_diagram")
    monkeypatch.setenv("RUSTFS_ENDPOINT", " https://rustfs:9000/health ")
    monkeypatch.setenv("RUSTFS_PUBLIC_URL", "https://storage.example")
    object_path = "/diagramas/report%20one.canvas?X-Amz-Signature=test%2Btext"

    assert canvas.rewrite_to_public_url("https://rustfs:9000" + object_path) == (
        "https://storage.example" + object_path
    )


def test_analysis_url_configuration_keeps_http_download(monkeypatch):
    analysis = load_tool("data_analysis")
    monkeypatch.setenv("RUSTFS_ENDPOINT", "http://rustfs:9000")
    direct_client = Mock()
    monkeypatch.setattr(analysis, "get_rustfs_s3_client", direct_client)
    http_client = Mock()
    response = Mock(content=b"column\nvalue\n")
    http_client.get.return_value = response
    client_context = MagicMock()
    client_context.__enter__.return_value = http_client
    httpx = SimpleNamespace(Client=Mock(return_value=client_context))
    monkeypatch.setattr(analysis, "httpx", httpx)
    monkeypatch.setattr(analysis, "HTTPX_AVAILABLE", True)
    url = "http://rustfs:9000/users/input.csv?X-Amz-Signature=test"

    assert analysis.download_file_from_url(url, "input.csv").getvalue() == response.content
    direct_client.assert_not_called()
    http_client.get.assert_called_once_with(url, follow_redirects=False)


def test_analysis_direct_download_still_checks_ssrf(monkeypatch):
    analysis = load_tool("data_analysis")
    monkeypatch.setenv("RUSTFS_ENDPOINT", "storage.internal:9000")
    monkeypatch.delenv("SSRF_ALLOWLIST", raising=False)
    monkeypatch.setitem(analysis.is_internal_url.__globals__, "_ssrf_allowlist_cache", None)
    monkeypatch.setitem(analysis.is_internal_url.__globals__, "_ssrf_allowlist_cache_time", 0.0)

    assert not analysis.is_rustfs_url("http://storage.internal:9000/users/input.csv")
