#!/usr/bin/env python3
"""
RustFS/S3 Storage Tool for MCP Orchestrator.
Provides upload, download, list, search, delete, and stat operations for S3-compatible storage.
`download` delivers the object CONTENT itself (text for small text objects,
base64 for everything else) — the presigned URL is only a conditional extra,
because the 9000 port is not published outside the orchestrator network.
"""

import json
import sys
import os
import io
import re
import base64
import traceback
from datetime import timedelta
from typing import Any, Optional
from urllib.parse import urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common.structured_logging import get_logger

logger = get_logger(__name__, "rustfs_storage")

try:
    from minio import Minio
    from minio.error import S3Error

    MINIO_AVAILABLE = True
except ImportError:
    MINIO_AVAILABLE = False
    S3Error = Exception
    Minio = None  # type: ignore  # annotation 'Optional[Minio]' must stay resolvable


MAX_UPLOAD_SIZE_MB = 100
ALLOWED_OPERATIONS = ["upload", "download", "list", "search", "delete", "stat"]
DEFAULT_BUCKET = "users"
# Presigned URL TTL (Time To Live) in seconds, configurable via RUSTFS_PRESIGNED_TTL_SECONDS env var
PRESIGNED_URL_TTL_SECONDS = int(os.environ.get("RUSTFS_PRESIGNED_TTL_SECONDS", "3600"))

# Download delivers the object content through the MCP response itself
# (t_832e270e): RustFS sits isolated on the internal network, the 9000 port is
# not published, so the presigned URL is only a conditional extra. Small text
# objects come back decoded as text, everything else base64-encoded. The
# overall inline cap mirrors MAX_UPLOAD_SIZE_MB already enforced on upload.
MAX_TEXT_INLINE_BYTES = 1024 * 1024
TEXT_SUFFIXES = (
    ".txt", ".json", ".csv", ".tsv", ".md", ".yaml", ".yml", ".xml",
    ".html", ".htm", ".log", ".canvas", ".ini", ".toml", ".py", ".js",
)


def read_request() -> dict[str, Any]:
    input_data = sys.stdin.read()
    return json.loads(input_data)


def write_response(response: dict[str, Any]) -> None:
    print(json.dumps(response, default=str))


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


def get_rustfs_client() -> Optional[Minio]:
    """
    Get MinIO client configured for RustFS.
    Returns None if credentials are missing or connection fails.
    """
    if not MINIO_AVAILABLE:
        logger.error("minio library not installed. Install with: pip install minio")
        return None

    endpoint, secure_from_url = normalize_rustfs_endpoint(
        os.environ.get("RUSTFS_ENDPOINT", "rustfs:9000")
    )
    access_key = os.environ.get("RUSTFS_ACCESS_KEY_ID")
    secret_key = os.environ.get("RUSTFS_SECRET_ACCESS_KEY")
    # An explicit RUSTFS_USE_SSL wins; otherwise the scheme of the endpoint
    # decides (https -> secure), same precedence as the Go storage client.
    ssl_env = os.environ.get("RUSTFS_USE_SSL", "").strip().lower()
    use_ssl = (ssl_env == "true") if ssl_env else secure_from_url

    if not endpoint:
        logger.error(
            "Missing RustFS configuration",
            extra_data={
                "hint": "Set RUSTFS_ENDPOINT environment variable",
                "example": "rustfs:9000 or localhost:9000"
            },
        )
        return None

    if not access_key or not secret_key:
        logger.error(
            "Missing RustFS credentials",
            extra_data={
                "missing": [
                    k for k, v in {
                        "RUSTFS_ACCESS_KEY_ID": access_key,
                        "RUSTFS_SECRET_ACCESS_KEY": secret_key,
                    }.items() if not v
                ],
                "hint": "Set RUSTFS_ACCESS_KEY_ID and RUSTFS_SECRET_ACCESS_KEY environment variables"
            },
        )
        return None

    try:
        client = Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=use_ssl,
        )
        # Verify connection by listing buckets
        client.list_buckets()
        return client
    except Exception as e:
        logger.error(
            "Failed to connect to RustFS",
            extra_data={
                "endpoint": endpoint,
                "error": str(e),
                "hint": "Check if RustFS service is running and network connectivity"
            },
        )
        return None


def rewrite_to_public_url(presigned_url: str) -> str:
    """Rewrite internal RustFS URL to the public URL, when configured.

    RUSTFS_PUBLIC_URL is not required (t_97f1a1de): when unset, the presigned
    URL returned points at the internal endpoint and only resolves from inside
    the orchestrator. When set, the rewritten URL is still conditional — RustFS
    sits alone on the mcp-internal network (internal: true), Docker publishes
    no 9000 there, so the URL only works where that host:port is reachable
    from the caller.

    Args:
        presigned_url: The presigned URL generated by MinIO (using internal endpoint)

    Returns:
        URL with internal endpoint replaced by public endpoint

    """
    endpoint = normalize_rustfs_endpoint(
        os.environ.get("RUSTFS_ENDPOINT", "rustfs:9000")
    )[0]
    public_url = os.environ.get("RUSTFS_PUBLIC_URL", "").strip()

    if not public_url:
        return presigned_url

    # The normalized endpoint is a bare host[:port], so only the scheme prefix
    # of the presigned URL is left to match.
    rewritten = presigned_url.replace(f"http://{endpoint}", public_url)
    rewritten = rewritten.replace(f"https://{endpoint}", public_url)

    return rewritten


def _looks_like_text(key: str, content_type: str) -> bool:
    """Decide whether an object should be decoded and returned as text.

    The content type wins (``text/*``, JSON, XML, YAML, CSV...); when it is
    undecisive, the key's suffix is checked. When neither matches, the object
    is treated as binary and returned base64-encoded.
    """
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("text/"):
        return True
    if ct in (
        "application/json",
        "application/xml",
        "application/csv",
        "application/x-yaml",
        "application/yaml",
        "application/javascript",
        "application/toml",
    ):
        return True
    return key.lower().endswith(TEXT_SUFFIXES)


def _fetch_object(client: Minio, bucket: str, key: str) -> bytes:
    """Read the full object through the internal S3 client, freeing the connection."""
    response = client.get_object(bucket, key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def validate_bucket_name(bucket: str) -> tuple[bool, Optional[str]]:
    if not bucket:
        return False, "Bucket name is required"

    if len(bucket) < 3 or len(bucket) > 63:
        return False, "Bucket name must be between 3 and 63 characters"

    if not re.match(r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$", bucket):
        return (
            False,
            "Bucket name must contain only lowercase letters, numbers, dots, and hyphens",
        )

    if ".." in bucket:
        return False, "Bucket name cannot contain consecutive dots"

    if bucket.startswith("xn--") or bucket.endswith("-s3alias"):
        return False, "Bucket name cannot start with 'xn--' or end with '-s3alias'"

    return True, None


def validate_object_key(key: str) -> tuple[bool, Optional[str]]:
    if not key:
        return False, "Object key is required"

    if len(key) > 1024:
        return False, "Object key too long (max 1024 characters)"

    if key.startswith("/") or key.startswith("\\"):
        return False, "Object key cannot start with slash"

    path_parts = key.split("/")
    for part in path_parts:
        if part in (".", ".."):
            return False, f"Invalid path component: {part}"

    return True, None


def ensure_bucket_exists(client: Minio, bucket: str) -> tuple[bool, Optional[str]]:
    try:
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
        return True, None
    except S3Error as e:
        return False, f"Failed to create bucket: {str(e)}"
    except Exception as e:
        return False, str(e)


def sanitize_prefix(prefix: str) -> str:
    prefix = prefix.replace("..", "")
    prefix = prefix.lstrip("/")
    return prefix[:200] if prefix else ""


def operation_upload(client: Minio, bucket: str, key: str, content: str) -> dict:
    try:
        content_bytes = base64.b64decode(content)
    except Exception as e:
        return {"success": False, "error": f"Invalid base64 content: {str(e)}"}

    size_mb = len(content_bytes) / (1024 * 1024)
    if size_mb > MAX_UPLOAD_SIZE_MB:
        return {
            "success": False,
            "error": f"File too large: {size_mb:.1f}MB (max {MAX_UPLOAD_SIZE_MB}MB)",
        }

    try:
        data = io.BytesIO(content_bytes)

        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)

        content_type = "application/octet-stream"
        if key.lower().endswith(".pdf"):
            content_type = "application/pdf"
        elif key.lower().endswith((".jpg", ".jpeg")):
            content_type = "image/jpeg"
        elif key.lower().endswith(".png"):
            content_type = "image/png"
        elif key.lower().endswith(".txt"):
            content_type = "text/plain"
        elif key.lower().endswith((".json", ".json")):
            content_type = "application/json"
        elif key.lower().endswith(".csv"):
            content_type = "text/csv"

        client.put_object(
            bucket,
            key,
            data,
            length=len(content_bytes),
            content_type=content_type,
        )

        stat = client.stat_object(bucket, key)

        # Generate presigned URL for download (configurable TTL via RUSTFS_PRESIGNED_TTL_SECONDS)
        presigned_url = client.presigned_get_object(
            bucket, key, expires=timedelta(seconds=PRESIGNED_URL_TTL_SECONDS)
        )

        return {
            "success": True,
            "bucket": bucket,
            "key": key,
            "size": stat.size,
            "content_type": stat.content_type,
            "etag": stat.etag,
            "presigned_url": presigned_url,
        }

    except S3Error as e:
        return {"success": False, "error": f"S3 error: {str(e)}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def operation_download(
    client: Minio, bucket: str, key: str, expiry: int = None
) -> dict:
    try:
        # The content travels in the MCP response itself (t_832e270e): with the
        # 9000 port unpublished, a presigned URL is only an unreachable extra.
        is_valid, err = validate_object_key(key)
        if not is_valid:
            return {"success": False, "error": err}

        is_valid, err = ensure_bucket_exists(client, bucket)
        if not is_valid:
            return {"success": False, "error": err}

        stat = client.stat_object(bucket, key)
        size = stat.size
        max_inline_bytes = MAX_UPLOAD_SIZE_MB * 1024 * 1024
        if size > max_inline_bytes:
            return {
                "success": False,
                "error": (
                    f"Object too large to inline: {size} bytes "
                    f"(max {MAX_UPLOAD_SIZE_MB}MB). It was not created through "
                    "this tool's upload cap; deliver it where the presigned "
                    "URL host is reachable or move it to a smaller object."
                ),
            }

        # Use provided expiry or fall back to configured TTL constant
        ttl_seconds = expiry if expiry is not None else PRESIGNED_URL_TTL_SECONDS

        presigned_url = client.presigned_get_object(
            bucket, key, expires=timedelta(seconds=ttl_seconds)
        )

        result = {
            "success": True,
            "bucket": bucket,
            "key": key,
            "presigned_url": rewrite_to_public_url(presigned_url),
            "expires": ttl_seconds,
            "size": size,
            "content_type": stat.content_type,
        }

        data = _fetch_object(client, bucket, key)
        if (
            len(data) <= MAX_TEXT_INLINE_BYTES
            and _looks_like_text(key, stat.content_type)
        ):
            try:
                result["content"] = data.decode("utf-8")
                result["encoding"] = "text"
                return result
            except UnicodeDecodeError:
                pass  # the declared text type lied; fall through to base64
        result["content_base64"] = base64.b64encode(data).decode("ascii")
        result["encoding"] = "base64"
        return result

    except S3Error as e:
        code = getattr(e, "code", "") or ""
        if code in ("NoSuchKey", "NotFound"):
            return {"success": False, "error": f"Object not found: {bucket}/{key}"}
        return {"success": False, "error": f"S3 error: {str(e)}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def operation_list(
    client: Minio, bucket: str, prefix: str = "", max_keys: int = 100
) -> dict:
    try:
        is_valid, err = validate_bucket_name(bucket)
        if not is_valid:
            return {"success": False, "error": err}

        is_valid, err = ensure_bucket_exists(client, bucket)
        if not is_valid:
            return {"success": False, "error": err}

        sanitized_prefix = sanitize_prefix(prefix)
        objects = client.list_objects(bucket, prefix=sanitized_prefix, recursive=False)

        files = []
        for obj in objects:
            files.append(
                {
                    "key": obj.object_name,
                    "size": obj.size,
                    "last_modified": obj.last_modified.isoformat()
                    if obj.last_modified
                    else None,
                    "etag": obj.etag,
                    "is_dir": obj.is_dir,
                }
            )

        return {
            "success": True,
            "bucket": bucket,
            "prefix": sanitized_prefix,
            "files": files,
            "count": len(files),
        }

    except S3Error as e:
        return {"success": False, "error": f"S3 error: {str(e)}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def operation_search(
    client: Minio, bucket: str, search_term: str, max_keys: int = 100
) -> dict:
    prefix = search_term.strip()
    if not prefix:
        prefix = ""

    return operation_list(client, bucket, prefix, max_keys)


def operation_delete(client: Minio, bucket: str, key: str) -> dict:
    try:
        is_valid, err = validate_object_key(key)
        if not is_valid:
            return {"success": False, "error": err}

        is_valid, err = ensure_bucket_exists(client, bucket)
        if not is_valid:
            return {"success": False, "error": err}

        client.remove_object(bucket, key)

        return {
            "success": True,
            "bucket": bucket,
            "key": key,
            "deleted": True,
        }

    except S3Error as e:
        return {"success": False, "error": f"S3 error: {str(e)}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def operation_stat(client: Minio, bucket: str, key: str) -> dict:
    try:
        is_valid, err = validate_object_key(key)
        if not is_valid:
            return {"success": False, "error": err}

        is_valid, err = ensure_bucket_exists(client, bucket)
        if not is_valid:
            return {"success": False, "error": err}

        stat = client.stat_object(bucket, key)

        return {
            "success": True,
            "bucket": bucket,
            "key": key,
            "size": stat.size,
            "content_type": stat.content_type,
            "etag": stat.etag,
            "last_modified": stat.last_modified.isoformat()
            if stat.last_modified
            else None,
        }

    except S3Error as e:
        return {"success": False, "error": f"S3 error: {str(e)}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def format_response_text(operation: str, result: dict) -> str:
    """Render the human-readable summary of a completed storage operation.

    The presigned URL is printed in full. Callers hand it back to other tools as
    ``__files__[].url``, and S3 authenticates it through the ``X-Amz-*`` query
    parameters: any truncation drops ``X-Amz-Signature`` and RustFS answers 403.
    """
    text = f"**RustFS Operation: {operation}**\n\n"

    if operation == "upload":
        text += "✅ File uploaded successfully\n"
        text += f"**Bucket:** {result.get('bucket')}\n"
        text += f"**Key:** {result.get('key')}\n"
        text += f"**Size:** {result.get('size')} bytes\n"
        text += (
            "**Download URL** (extra — only valid if that host:port is reachable\n"
            f"from your client; it usually is not): {result.get('presigned_url') or 'N/A'}\n"
        )

    elif operation == "download":
        text += "✅ File content retrieved from storage\n"
        text += f"**Bucket:** {result.get('bucket')}\n"
        text += f"**Key:** {result.get('key')}\n"
        text += f"**Size:** {result.get('size')} bytes\n"
        text += f"**Content-Type:** {result.get('content_type')}\n"
        if result.get("encoding") == "text":
            text += "**Content:** inline below (full file)\n\n"
            text += "<<<CONTENT_START\n"
            text += f"{result.get('content')}\n"
            text += "CONTENT_END>>>\n\n"
        elif result.get("encoding") == "base64":
            text += (
                "**Encoding:** base64 (binary or large object — decode before use)\n"
                "**Base64 content:** inline below (full file)\n\n"
            )
            text += "<<<CONTENT_BASE64_START\n"
            text += f"{result.get('content_base64')}\n"
            text += "CONTENT_BASE64_END>>>\n\n"
        text += f"**Presigned URL expires in:** {result.get('expires')} seconds\n"
        text += (
            "**Presigned URL** (extra — only valid if that host:port is reachable from\n"
            f"your client; it usually is not): {result.get('presigned_url') or 'N/A'}\n"
        )

    elif operation in ["list", "search"]:
        files = result.get("files", [])
        text += f"**Bucket:** {result.get('bucket')}\n"
        text += f"**Files found:** {result.get('count')}\n\n"
        if files:
            text += "**Files:**\n"
            for f in files[:10]:
                size_str = f"{f['size']:,}" if f.get("size") else "N/A"
                text += f"- {f['key']} ({size_str} bytes)\n"
            if len(files) > 10:
                text += f"\n... and {len(files) - 10} more\n"

    elif operation == "delete":
        text += "✅ File deleted successfully\n"
        text += f"**Bucket:** {result.get('bucket')}\n"
        text += f"**Key:** {result.get('key')}\n"

    elif operation == "stat":
        text += f"**Bucket:** {result.get('bucket')}\n"
        text += f"**Key:** {result.get('key')}\n"
        text += f"**Size:** {result.get('size')} bytes\n"
        text += f"**Content-Type:** {result.get('content_type')}\n"
        text += f"**ETag:** {result.get('etag')}\n"
        text += f"**Last-Modified:** {result.get('last_modified')}\n"

    return text


def main() -> None:
    logger.warning(
        "The rustfs_storage tool is deprecated. "
        "All storage operations now go through the Go ResourceManager. "
        "This tool remains available for backward compatibility but will be removed in a future release."
    )
    request = {}
    try:
        request = read_request()
        request_id = request.get("request_id", "")
        arguments = request.get("arguments", {})
        request.get("context", {})

        operation = arguments.get("operation", "").lower()
        bucket = arguments.get("bucket", DEFAULT_BUCKET)
        key = arguments.get("key", "")
        content = arguments.get("content", "")
        prefix = arguments.get("prefix", "")
        max_keys = arguments.get("max_keys", 100)
        expiry = arguments.get("expiry", 3600)

        if not MINIO_AVAILABLE:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "MISSING_DEPENDENCY",
                        "message": "minio library not installed. Install with: pip install minio",
                    },
                }
            )
            return

        if operation not in ALLOWED_OPERATIONS:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "INVALID_OPERATION",
                        "message": f"Invalid operation. Allowed: {', '.join(ALLOWED_OPERATIONS)}",
                    },
                }
            )
            return

        is_valid, err = validate_bucket_name(bucket)
        if not is_valid:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {"code": "INVALID_BUCKET", "message": err},
                }
            )
            return

        client = get_rustfs_client()
        if not client:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "CLIENT_ERROR",
                        "message": "Could not connect to RustFS. Check configuration.",
                    },
                }
            )
            return

        result = None

        if operation == "upload":
            if not key:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": "key is required for upload",
                        },
                    }
                )
                return
            if not content:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": "content (base64) is required for upload",
                        },
                    }
                )
                return
            result = operation_upload(client, bucket, key, content)

        elif operation == "download":
            if not key:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": "key is required for download",
                        },
                    }
                )
                return
            result = operation_download(client, bucket, key, expiry)

        elif operation == "list":
            result = operation_list(client, bucket, prefix, max_keys)

        elif operation == "search":
            if not prefix:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": "prefix is required for search",
                        },
                    }
                )
                return
            result = operation_search(client, bucket, prefix, max_keys)

        elif operation == "delete":
            if not key:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": "key is required for delete",
                        },
                    }
                )
                return
            result = operation_delete(client, bucket, key)

        elif operation == "stat":
            if not key:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": "key is required for stat",
                        },
                    }
                )
                return
            result = operation_stat(client, bucket, key)

        if not result:
            result = {"success": False, "error": "Unknown operation"}

        if not result.get("success"):
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "OPERATION_FAILED",
                        "message": result.get("error", "Unknown error"),
                    },
                }
            )
            return

        response_text = format_response_text(operation, result)

        write_response(
            {
                "success": True,
                "request_id": request_id,
                "content": [{"type": "text", "text": response_text}],
                "structured_content": result,
            }
        )

    except json.JSONDecodeError as e:
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", ""),
                "error": {
                    "code": "INVALID_INPUT",
                    "message": f"Failed to parse JSON input: {str(e)}",
                },
            }
        )
    except Exception as e:
        logger.error(
            "Unhandled exception in rustfs_storage",
            extra_data={"error": str(e), "traceback": traceback.format_exc()},
        )
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", "") if request else "",
                "error": {
                    "code": "EXECUTION_FAILED",
                    "message": str(e),
                },
            }
        )


if __name__ == "__main__":
    main()
