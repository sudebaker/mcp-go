"""Endpoint configuration shared by the MinIO-backed RustFS tools."""

import os
from urllib.parse import urlsplit


DEFAULT_RUSTFS_ENDPOINT = "rustfs:9000"


def normalize_rustfs_endpoint(endpoint: str) -> tuple[str, bool]:
    """Normalize RUSTFS_ENDPOINT into (host[:port], secure) for Minio().

    minio-py prepends the scheme itself (``http://`` or ``https://`` depending on
    ``secure``), so the endpoint has to be a bare host[:port]: passing
    ``http://rustfs:9000`` makes the SDK build ``http://http://rustfs:9000`` and
    fail with "path in endpoint is not allowed". Mirrors ``rustfsEndpoint`` in
    internal/resources/rustfs_storage.go: drop the scheme (https sets secure),
    drop any path, keep host[:port].
    """
    endpoint = (endpoint or "").strip()
    secure = False
    if "://" in endpoint:
        parsed = urlsplit(endpoint)
        endpoint = parsed.netloc
        secure = parsed.scheme.lower() == "https"
    if "/" in endpoint:
        endpoint = endpoint.split("/", 1)[0]
    return endpoint, secure


def rustfs_client_endpoint() -> tuple[str, bool]:
    """Return the configured MinIO endpoint and TLS setting."""
    endpoint, secure_from_url = normalize_rustfs_endpoint(
        os.environ.get("RUSTFS_ENDPOINT", DEFAULT_RUSTFS_ENDPOINT)
    )
    # A nonblank explicit setting takes precedence over the URL scheme.
    ssl_env = os.environ.get("RUSTFS_USE_SSL", "").strip().lower()
    use_ssl = (ssl_env == "true") if ssl_env else secure_from_url
    return endpoint, use_ssl
