#!/usr/bin/env python3
"""
Data Analysis Tool.
Analyzes Excel/CSV files using Pandas with LLM-generated code.
Supports sandboxed execution and streaming progress.

Security Features:
- Input validation (file size, question length, format)
- Safe file operations via SafeFileOperations
- Sandboxed code execution
- Memory limits and timeouts
"""

import json
import sys
import re
import traceback
import os
from io import StringIO, BytesIO
from pathlib import Path
from typing import Any, Callable, Optional
from contextlib import redirect_stdout, redirect_stderr
from urllib.parse import urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common.resources import Resource, ToolContext
from common.rustfs_endpoint import rustfs_client_endpoint
from common.structured_logging import get_logger
from common.safe_file_ops import SafeFileOperations, SANDBOX_OUTPUT_DIR
from common.safe_import import sandbox_import
from common.sandbox import (
    execute_in_sandbox,
    sandbox_backend,
    sidecar_reachable,
    SandboxConfig,
    default_sandbox_image,
)
from common.llm_cache import call_llm_with_cache
from common.validators import validate_read_path, is_internal_url


logger = get_logger(__name__, "data_analysis")


try:
    import pandas as pd
    import numpy as np

    PANDAS_AVAILABLE = True
except ImportError:
    PANDAS_AVAILABLE = False
    pd = None  # type: ignore
    np = None  # type: ignore

try:
    import requests

    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False
    requests = None  # type: ignore

try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore

try:
    from minio import Minio
    from minio.error import S3Error

    MINIO_AVAILABLE = True
except ImportError:
    MINIO_AVAILABLE = False
    S3Error = Exception  # type: ignore
    Minio = None  # type: ignore  # annotation `Optional[Minio]` must stay resolvable


# Constants
CHUNK_PREFIX = "__CHUNK__:"
RESULT_PREFIX = "__RESULT__:"


def clean_output(output: str) -> str:
    """
    Remove protocol chunks and result markers from output.
    These are used for streaming but should not appear in final output.
    """
    if not output:
        return output
    lines = output.split('\n')
    cleaned = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(CHUNK_PREFIX) or stripped.startswith(RESULT_PREFIX):
            continue
        cleaned.append(line)
    return '\n'.join(cleaned)


# Input validation limits
MAX_QUESTION_LENGTH = 2000
MAX_FILE_SIZE_MB = 100
MAX_PROMPT_LENGTH = 50000
ALLOWED_OUTPUT_FORMATS = {"text", "json", "markdown", "image"}
SUPPORTED_FILE_EXTENSIONS = {".csv", ".xlsx", ".xls"}

_chunks_sent: list = []
_chunk_callback: Optional[Callable[[dict], None]] = None


def get_rustfs_s3_client() -> Optional[Minio]:
    """Get S3 client for rustfs using environment credentials."""
    if not MINIO_AVAILABLE:
        return None

    try:
        endpoint, use_ssl = rustfs_client_endpoint()
        access_key = os.environ.get("RUSTFS_ACCESS_KEY_ID")
        secret_key = os.environ.get("RUSTFS_SECRET_ACCESS_KEY")

        if not endpoint or not access_key or not secret_key:
            return None

        return Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=use_ssl,
        )
    except Exception:
        return None


def is_rustfs_url(url: str) -> bool:
    """
    Check if URL points to rustfs/S3 endpoint.

    Uses SSRF_ALLOWLIST to validate the host is allowed.
    Returns True only if:
    1. URL is not blocked by is_internal_url() SSRF checks
    2. Hostname exactly matches the configured bare RustFS endpoint.
    """
    # Check if URL is internal/blocked (returns True for dangerous URLs)
    if is_internal_url(url):
        return False

    rustfs_endpoint = os.environ.get("RUSTFS_ENDPOINT", "rustfs:9000")
    # A URL-form endpoint keeps the HTTP download path, where RustFS validates
    # the caller's presigned URL. Normalizing the client config must not also
    # authorize reads of caller-supplied paths with the server's credentials.
    if "://" in rustfs_endpoint:
        return False

    # Extract hostname from endpoint (e.g., "rustfs:9000" -> "rustfs")
    rustfs_host = rustfs_endpoint.split(
        ":")[0] if ":" in rustfs_endpoint else rustfs_endpoint

    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    rustfs_host_lower = rustfs_host.lower()

    # Exact match on configured host
    return hostname == rustfs_host_lower


def download_from_s3(url: str, client: Any) -> BytesIO:
    """
    Download file directly from S3 using minio client with timeout protection.

    Prevents indefinite blocking on S3 operations.
    Timeout is configurable via S3_OPERATION_TIMEOUT_SECONDS env var (default: 30s).
    """
    import signal

    parsed = urlparse(url)
    # URL format: http://rustfs:9000/bucket/key
    path_parts = parsed.path.lstrip("/").split("/", 1)

    if len(path_parts) != 2:
        raise ValueError(f"Invalid S3 URL format: {url}")

    bucket = path_parts[0]
    key = path_parts[1]

    # Get timeout from environment, default to 30 seconds
    timeout_seconds = int(os.environ.get("S3_OPERATION_TIMEOUT_SECONDS", "30"))

    def timeout_handler(signum, frame):
        raise TimeoutError(
            f"S3 operation timed out after {timeout_seconds} seconds")

    try:
        # Set signal handler for timeout
        old_handler = signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(timeout_seconds)

        try:
            response = client.get_object(bucket, key)
            # Read with timeout protection
            data = response.read()
            signal.alarm(0)  # Cancel alarm
        finally:
            signal.alarm(0)  # Ensure alarm is cancelled
            signal.signal(signal.SIGALRM, old_handler)  # Restore old handler

        return BytesIO(data)
    except TimeoutError as e:
        raise Exception(f"S3 download timed out: {e}") from e
    except S3Error as e:
        raise Exception(f"S3 download failed: {e}") from e


def set_chunk_callback(callback: Callable[[dict], None]):
    """Set callback for streaming chunks to the Go executor."""
    global _chunk_callback
    _chunk_callback = callback


def emit_chunk(chunk_type: str, data: Any):
    """Emit a chunk to the callback."""
    global _chunks_sent
    chunk = {"type": chunk_type, "data": data}
    _chunks_sent.append(chunk)
    if _chunk_callback:
        _chunk_callback(chunk)


def read_request() -> dict[str, Any]:
    """Read JSON request from STDIN."""
    input_data = sys.stdin.read()
    return json.loads(input_data)


def write_response(response: dict[str, Any]) -> None:
    """Write JSON response to STDOUT."""
    print(json.dumps(response, default=str))


def validate_request_input(
    question: str,
    output_format: str,
    files_list: Optional[list] = None,
    file_url: Optional[str] = None,
) -> tuple[bool, Optional[str], str]:
    """
    Validate all request inputs.

    Returns:
        (is_valid, error_message, normalized_output_format) tuple

    """
    # Normalize output format (map 'png' to 'image')
    if output_format and output_format.lower() == "png":
        output_format = "image"

    # Validate question
    if not question or not isinstance(question, str):
        return False, "question must be a non-empty string", output_format

    if len(question) > MAX_QUESTION_LENGTH:
        return (
            False,
            f"question exceeds maximum length of {MAX_QUESTION_LENGTH} characters",
            output_format,
        )

    # Validate output format
    if output_format not in ALLOWED_OUTPUT_FORMATS:
        return (
            False,
            f"Invalid output_format. Allowed: {', '.join(ALLOWED_OUTPUT_FORMATS)}",
            output_format,
        )

    # Validate file source (file_url or __files__ must be provided)
    has_files_list = files_list and len(files_list) > 0
    has_file_url = file_url and isinstance(file_url, str) and "://" in file_url

    if not has_files_list and not has_file_url:
        return (
            False,
            "One of file_url or __files__ must be provided",
            output_format,
        )

    return True, None, output_format


def download_file_from_url(file_url: str, filename: str) -> BytesIO:
    """
    Download file content from URL or S3.

    Supports:
    - Presigned S3 URLs (via HTTP)
    - Direct S3 access (for rustfs URLs with credentials)
    - Regular HTTP URLs

    Args:
        file_url: HTTP/S3 URL to download from
        filename: Original filename for error messages

    Returns:
        BytesIO buffer containing file content

    Raises:
        Exception: If download fails

    """
    # Check if this is a rustfs/S3 URL - use direct S3 client
    if is_rustfs_url(file_url):
        client = get_rustfs_s3_client()
        if client:
            emit_chunk(
                "status", {"message": "Downloading file from S3 storage (direct)"})
            try:
                return download_from_s3(file_url, client)
            except Exception as e:
                # Fall through to HTTP download as fallback
                logger.warning(
                    "S3 direct download failed, falling back to HTTP",
                    extra_data={"url": file_url, "error": str(e)},
                )

    # Fall back to HTTP download (for presigned URLs or regular HTTP)
    if not HTTPX_AVAILABLE:
        raise ImportError(
            "httpx is not installed. Install with: pip install httpx")

    if is_internal_url(file_url):
        raise ValueError(f"Access to internal URLs is not allowed: {file_url}")

    try:
        # CRITICAL: For S3 presigned URLs, do NOT follow redirects
        with httpx.Client(timeout=60.0) as client:
            response = client.get(file_url, follow_redirects=False)
            response.raise_for_status()
            return BytesIO(response.content)
    except Exception as e:
        raise Exception(
            f"Failed to download file '{filename}' from URL: {str(e)}"
        ) from e


def load_data_from_buffer(buffer: BytesIO, filename: str) -> "pd.DataFrame":
    """
    Load data from an in-memory buffer.

    Args:
        buffer: BytesIO buffer containing file content
        filename: Original filename to determine file type

    Returns:
        pandas DataFrame with loaded data

    Raises:
        ValueError: If file format is unsupported

    """
    if not PANDAS_AVAILABLE:
        raise ImportError("pandas is not installed")

    # Determine file type from extension
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_FILE_EXTENSIONS:
        raise ValueError(
            f"Unsupported file format: {suffix}. "
            f"Supported: {', '.join(SUPPORTED_FILE_EXTENSIONS)}"
        )

    # Reset buffer position to start
    buffer.seek(0)

    # Load using pandas
    try:
        if suffix == ".csv":
            return pd.read_csv(buffer)
        elif suffix in (".xlsx", ".xls"):
            return pd.read_excel(buffer)
        else:
            # Fallback: try CSV
            return pd.read_csv(buffer)
    except Exception as e:
        raise ValueError(f"Failed to parse file '{filename}': {str(e)}") from e


def load_data_from_base64(content: str, filename: str) -> "pd.DataFrame":
    """
    Load data from base64-encoded content with size validation.

    Prevents DoS attacks via unlimited base64 file uploads.
    Size limit is based on MAX_FILE_SIZE_MB constant (100MB by default).

    Args:
        content: Base64-encoded file content
        filename: Original filename to determine file type

    Returns:
        pandas DataFrame with loaded data

    Raises:
        ValueError: If content is invalid base64, file format is unsupported, or size exceeds limit

    """
    if not PANDAS_AVAILABLE:
        raise ImportError("pandas is not installed")

    try:
        import base64

        # Decode base64 content
        content_bytes = base64.b64decode(content)

        # Check decoded size against MAX_FILE_SIZE_MB limit
        size_mb = len(content_bytes) / (1024 * 1024)
        if size_mb > MAX_FILE_SIZE_MB:
            raise ValueError(
                f"Decoded file size ({size_mb:.2f}MB) exceeds maximum allowed size ({MAX_FILE_SIZE_MB}MB)"
            )
    except ValueError:
        # Re-raise ValueError (size limit exceeded)
        raise
    except Exception as e:
        raise ValueError(f"Invalid base64 content: {str(e)}") from e

    buffer = BytesIO(content_bytes)
    return load_data_from_buffer(buffer, filename)


def load_data(file_path: str, safe_ops: SafeFileOperations) -> "pd.DataFrame":
    """
    Load data from Excel or CSV file using safe file operations.

    Args:
        file_path: Path to the file to load
        safe_ops: SafeFileOperations instance for secure file access

    Returns:
        pandas DataFrame with loaded data

    Raises:
        FileNotFoundError: If file doesn't exist
        ValueError: If file format is unsupported or file is too large
        PermissionError: If file access is denied

    """
    if not PANDAS_AVAILABLE:
        raise ImportError("pandas is not installed")

    # Validate file path (returns Path object, raises on error)
    validated_path = validate_read_path(file_path)

    # Check file extension
    suffix = validated_path.suffix.lower()
    if suffix not in SUPPORTED_FILE_EXTENSIONS:
        raise ValueError(
            f"Unsupported file format: {suffix}. "
            f"Supported: {', '.join(SUPPORTED_FILE_EXTENSIONS)}"
        )

    # Load using safe file operations (includes size validation)
    try:
        if suffix == ".csv":
            return safe_ops.read_csv(str(validated_path))
        elif suffix in (".xlsx", ".xls"):
            return safe_ops.read_excel(str(validated_path))
        else:
            # Fallback: try CSV
            return safe_ops.read_csv(str(validated_path))
    except Exception as e:
        raise ValueError(f"Failed to load file {file_path}: {str(e)}") from e


def get_data_summary(df: Any) -> str:
    """Generate a summary of the dataframe for the LLM."""
    summary = []
    summary.append(
        f"DataFrame shape: {df.shape[0]} rows x {df.shape[1]} columns")
    summary.append(f"\nColumns ({len(df.columns)}):")
    for col in df.columns:
        dtype = df[col].dtype
        null_count = df[col].isnull().sum()
        sample = df[col].dropna().head(3).tolist()
        summary.append(
            f"  - {col}: {dtype}, {null_count} nulls, sample: {sample}")

    summary.append("\nFirst 5 rows preview:")
    summary.append(df.head().to_string())

    return "\n".join(summary)


def extract_code(llm_response: str) -> str:
    """Extract Python code from LLM response."""
    code_pattern = r"```(?:python)?\s*([\s\S]*?)```"
    matches = re.findall(code_pattern, llm_response)

    if matches:
        return matches[0].strip()

    lines = llm_response.strip().split("\n")
    code_lines = []
    in_code = False

    for line in lines:
        if (
            line.startswith("#")
            or "=" in line
            or line.startswith("df")
            or line.startswith("result")
        ):
            in_code = True

        if in_code:
            code_lines.append(line)

    if code_lines:
        return "\n".join(code_lines)

    return llm_response.strip()


def _read_resource_bytes(uri: str) -> bytes:
    """
    Read the bytes behind a res:// URI through the shared resource client.

    /internal/resource has required Authorization: Bearer <SANDBOX_API_TOKEN>
    since the sandbox sidecar phase 2 (fail-closed guard), so a bare urlopen
    gets 401. tools/common/resources/resource.py is the client the other
    tools use in-container: it attaches the header when the secret is set.
    """
    resource = Resource(uri=uri, name="", mime="", size=0, sha256="")
    return resource.read_bytes()


def docker_sandbox_available() -> bool:
    """
    Return True only when the configured execution backend can run code.

    With SANDBOX_API_URL set the backend is the sandbox sidecar (contract
    fase 3) and a GET /v1/health probe decides. Without it the legacy Docker
    path applies: DOCKER_AVAILABLE only reports whether the `docker` package
    imported (the container image ships the SDK but no /var/run/docker.sock),
    so a real ping is the only reliable signal. Never raises; never weakens
    the SANDBOX_REQUIRED gate.
    """
    if sandbox_backend() == "sidecar":
        available, reason = sidecar_reachable()
        if not available:
            logger.warning(f"Sandbox sidecar unavailable: {reason}")
        return available

    try:
        from common.sandbox import DOCKER_AVAILABLE, DockerSandboxedExecutor
    except Exception:  # pragma: no cover - broken install
        return False

    if not DOCKER_AVAILABLE:
        return False

    try:
        DockerSandboxedExecutor().client.ping()
        return True
    except Exception as exc:
        logger.warning(f"Docker sandbox unavailable: {exc}")
        return False


def execute_code_in_sandbox(
    code: str,
    df: Any,
    request_id: str,
) -> dict:
    """
    Execute code in Docker sandbox with streaming support.

    Degrades to execute_code_safely() when the daemon disappears between the
    availability check and the call, unless SANDBOX_REQUIRED=true.

    Returns dict with keys: success, result, stdout, stderr, chunks
    """
    global _chunks_sent
    _chunks_sent = []

    def on_chunk(chunk: dict):
        emit_chunk(chunk.get("type", "unknown"), chunk.get("data", {}))

    df_dict = df.to_dict(orient="records")

    # Get directories from environment
    readonly_dir = os.environ.get("INPUT_DIR", "/data/input")
    writable_dir = os.environ.get("OUTPUT_DIR", SANDBOX_OUTPUT_DIR)
    max_size_mb = int(os.environ.get(
        "MAX_FILE_SIZE_MB", str(MAX_FILE_SIZE_MB)))

    config = SandboxConfig(
        image=default_sandbox_image(),
        timeout_seconds=60,
        memory_limit="512m",  # Increased from 256m for data processing
        cpu_limit=0.5,
        pids_limit=50,
        network_disabled=True,
        build_on_missing=True,
        readonly_dir=readonly_dir,
        writable_dir=writable_dir,
        max_file_size_mb=max_size_mb,
    )

    try:
        result = execute_in_sandbox(code, df_dict, config, on_chunk)
    except Exception as exc:
        # The docker SDK raises DockerException (not SandboxResult) when the
        # daemon/socket is missing. Honour the hard gate, otherwise degrade.
        if os.environ.get("SANDBOX_REQUIRED", "false").lower() == "true":
            logger.error(
                f"Docker sandbox failed and SANDBOX_REQUIRED=true: {exc}"
            )
            return {
                "success": False,
                "result": None,
                "stdout": "",
                "stderr": (
                    "Code execution denied: SANDBOX_REQUIRED=true but the Docker "
                    f"sandbox failed ({exc}). Unsafe exec() on the host is blocked."
                ),
                "chunks": _chunks_sent,
            }
        logger.warning(
            f"Docker sandbox failed ({exc}); falling back to restricted mode"
        )
        return execute_code_safely(code, df, request_id)

    stdout = ""
    stderr = ""
    structured_result = {}

    if result.success:
        stdout = result.output
        structured_result = {"executed": True}
        if result.files:
            structured_result["files"] = result.files
    else:
        stderr = result.error or "Unknown error"

    return {
        "success": result.success,
        "result": None,
        "stdout": stdout,
        "stderr": stderr,
        "structured": structured_result,
        "chunks": _chunks_sent,
    }


def execute_code_safely(
    code: str,
    df: Any,
    request_id: str,
) -> dict:
    """
    Execute code in restricted environment (fallback when no Docker).

    SECURITY: Only allows execution when SANDBOX_REQUIRED is not set.
    When SANDBOX_REQUIRED=true, returns an error immediately — unsafe exec()
    on the host is not acceptable in production.

    Returns dict with keys: success, result, stdout, stderr
    """
    # Guard: refuse to execute without sandbox when required
    if os.environ.get("SANDBOX_REQUIRED", "false").lower() == "true":
        logger.error(
            "Refusing unsafe exec() — SANDBOX_REQUIRED=true but Docker is unavailable"
        )
        return {
            "success": False,
            "result": None,
            "stdout": "",
            "stderr": (
                "Code execution denied: SANDBOX_REQUIRED=true but Docker sandbox is "
                "unavailable. Unsafe exec() on the host is blocked. "
                "Install and start Docker, then try again."
            ),
        }
    SAFE_BUILTINS = {
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "dict": dict,
        "enumerate": enumerate,
        "filter": filter,
        # Same whitelist gate the sidecar bootstrap binds (__import__):
        # user-code `import pandas as pd` must work in every harness or the
        # LLM payload dies with "__import__ not found" (t_52311b49).
        "__import__": sandbox_import,
        "float": float,
        "format": format,
        "int": int,
        "isinstance": isinstance,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "print": print,
        "range": range,
        "reversed": reversed,
        "round": round,
        "set": set,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "type": type,
        "zip": zip,
    }

    # Align degraded mode with the container harness (t_14685e1f): the prompt
    # save rules are always present, so chart payloads must not die here on a
    # missing plt/safe_files binding. Best effort — matplotlib may be absent.
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        plt = None
    try:
        safe_files = SafeFileOperations(
            readonly_dir=os.environ.get("INPUT_DIR", "/data/input"),
            writable_dir=os.environ.get("OUTPUT_DIR", SANDBOX_OUTPUT_DIR),
            max_file_size_mb=int(
                os.environ.get("MAX_FILE_SIZE_MB", str(MAX_FILE_SIZE_MB))
            ),
        )
    except Exception:
        safe_files = None

    restricted_globals = {
        "__builtins__": SAFE_BUILTINS,
        "pd": pd,
        "np": np,
        "df": df,
        "plt": plt,
        "safe_files": safe_files,
    }

    stdout_capture = StringIO()
    stderr_capture = StringIO()

    result = None
    logger.warning("Executing user code in restricted mode (no Docker sandbox)")
    with redirect_stdout(stdout_capture), redirect_stderr(stderr_capture):
        try:
            exec(code, restricted_globals)

            if "result" in restricted_globals:
                result = restricted_globals["result"]
            elif "answer" in restricted_globals:
                result = restricted_globals["answer"]
            elif "output" in restricted_globals:
                result = restricted_globals["output"]

        except Exception as e:
            stderr_capture.write(
                f"Execution error: {str(e)}\n{traceback.format_exc()}")

    return {
        "success": stderr_capture.tell() == 0,
        "result": result,
        "stdout": stdout_capture.getvalue(),
        "stderr": stderr_capture.getvalue(),
    }


def format_result(result: Any, output_format: str, stdout: str = "") -> str:
    """Format the result based on requested format."""
    if result is None:
        # Check if there's output in stdout that should be shown instead
        cleaned = clean_output(stdout)
        if cleaned.strip():
            return cleaned
        return "No result generated."

    if isinstance(result, pd.DataFrame):
        if output_format == "json":
            return result.to_json(orient="records", indent=2)
        elif output_format == "markdown":
            return result.to_markdown()
        else:
            return result.to_string()

    if isinstance(result, pd.Series):
        if output_format == "json":
            return result.to_json(indent=2)
        else:
            return result.to_string()

    if isinstance(result, (dict, list)):
        return json.dumps(result, indent=2, default=str)

    return str(result)


def describe_llm_failure(error: Exception, llm_model: str) -> str:
    """Turn an LLM failure into something an operator can act on.

    A 404 from the LLM endpoint means the *model* is not served there (measured
    against an OpenAI-compatible stub, see test_llm_404.py); the retry wrapper only
    knows the status code, so the tool adds the part that points at the setting.
    """

    detail = str(error)
    if "404" not in detail:
        return detail
    return (
        f"LLM returned 404 for model '{llm_model}': the endpoint at LLM_API_URL does not "
        f"serve that model. Check LLM_MODEL and LLM_API_URL (and LLM_API_FORMAT). "
        f"Original error: {detail}"
    )


def build_analysis_prompt(data_summary: str, question: str, output_format: str) -> str:
    """
    Build the LLM prompt for analyze_data.

    The saving rules are ALWAYS present, never conditioned on output_format:
    the model must know how to persist artifacts — charts included — however
    the caller phrases the request ("plot monthly revenue" with no png enum
    must still produce the file). Paths never appear as literals here: they
    come from SANDBOX_OUTPUT_DIR and safe_files.save_figure (anti-drift,
    t_14685e1f — the pre-sidecar harness output mount under /data is
    read-only inside the container).
    """
    prompt_parts = [
        "You are a data analyst. Given the following pandas DataFrame summary, write Python code to answer the question.\n\n",
        "DATA SUMMARY:\n",
        data_summary[:10000],  # Limit data summary to prevent huge prompts
        "\n\nQUESTION: ",
        question,
        "\n\nIMPORTANT RULES:\n",
        "1. Write ONLY Python code, no explanations\n",
        "2. Use the variable 'df' for the DataFrame (it's already loaded)\n",
        "3. Use print() with markdown formatting — the sandbox captures stdout only\n",
        "4. Use pandas (pd) and numpy (np) — they're already imported. Use df.to_markdown(index=False) for tables (no need to import tabulate directly)\n",
        "5. Keep the code simple and efficient\n",
        "6. Use print(df.to_markdown()) to display DataFrames beautifully\n",
        "7. For file I/O, use 'safe_files' object (safe_files.read_csv(), safe_files.to_csv())\n",
        "8. ALWAYS use print() for every result. Never just assign to 'result' without printing it\n",
        f"9. Deliverable files must be written with 'safe_files' — they are collected from the sandbox output dir ({SANDBOX_OUTPUT_DIR}). Anything saved by other means (raw plt.savefig(), open(), hardcoded paths) is lost. Use a plain relative filename\n",
        "10. Charts/figures: plt (matplotlib, Agg backend — no display) is already imported. Build the figure with plt, save it with safe_files.save_figure(plt.gcf(), 'chart.png') and ALWAYS finish with plt.close(). Never call plt.savefig() yourself and never call plt.show()\n",
    ]

    if output_format == "image":
        prompt_parts.extend(
            [
                "11. VISUALIZATION REQUIRED: the answer MUST include a chart/plot saved with safe_files.save_figure(...) as described above\n",
                "12. Set result='Chart saved successfully' after saving the figure\n",
            ]
        )
        next_rule = 13
    else:
        next_rule = 11

    prompt_parts.extend(
        [
            f"{next_rule}. DO NOT use open(), os, sys, subprocess, or any file system operations directly\n",
            f"{next_rule + 1}. DO NOT import any modules except matplotlib for visualizations - use only pre-imported: pd, np, json, datetime, math, re. For markdown tables use df.to_markdown(index=False) directly\n\n",
            "Python code (use print() with markdown for ALL output):\n```python\n",
        ]
    )

    return "".join(prompt_parts)


def main() -> None:
    request = {}
    try:
        request = read_request()
        request_id = request.get("request_id", "")
        arguments = request.get("arguments", {})
        context = request.get("context", {})

        file_url_direct = arguments.get("file_url", "")
        file_name_direct = arguments.get("file_name", "")
        question = arguments.get("question", "")
        output_format = arguments.get("output_format", "text")
        use_sandbox = arguments.get("use_sandbox", True)

        # Resolve file_uris via ToolContext (backward compat: __files__)
        ctx = ToolContext(request)
        files_list = None
        try:
            resources = ctx.files("file_uris")
            files_list = [
                {"name": r.name, "url": r.uri, "content": ""}
                for r in resources
            ]
        except (KeyError, TypeError):
            files_list = []
            for f in arguments.get("__files__", []):
                if isinstance(f, dict):
                    files_list.append(f)
                else:
                    entry = {"url": f}
                    if file_name_direct:
                        entry["name"] = file_name_direct
                    files_list.append(entry)

        # Validate all inputs
        is_valid, error_msg, output_format = validate_request_input(
            question, output_format, files_list, file_url_direct
        )
        if not is_valid:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": error_msg,
                    },
                }
            )
            return

        # Validate LLM configuration
        llm_api_url = context.get("llm_api_url")
        llm_model = context.get("llm_model", "llama3")

        if not llm_api_url:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "LLM_ERROR",
                        "message": "LLM_API_URL not configured",
                    },
                }
            )
            return

        # Initialize safe file operations
        readonly_dir = os.environ.get("INPUT_DIR", "/data/input")
        writable_dir = os.environ.get("OUTPUT_DIR", SANDBOX_OUTPUT_DIR)
        max_size_mb = int(os.environ.get(
            "MAX_FILE_SIZE_MB", str(MAX_FILE_SIZE_MB)))

        safe_ops = SafeFileOperations(
            readonly_dir=readonly_dir,
            writable_dir=writable_dir,
            max_file_size_mb=max_size_mb,
        )

        # Determine data source and load data
        df = None
        actual_filename = "data"

        if file_url_direct:
            if file_url_direct.startswith("res://"):
                # Resolve res:// URI via internal streaming endpoint
                emit_chunk("status", {"message": "Reading file from resource URI"})
                try:
                    # First try _resources metadata (from Go injection)
                    try:
                        resource = ctx.file("file_url")
                        data_bytes = resource.read_bytes()
                    except (KeyError, TypeError):
                        # Fallback: the URI is a bare res:// token without
                        # injected metadata; stream it through the shared
                        # resource client (Bearer header attached), never a
                        # plain urlopen — /internal/resource answers 401.
                        data_bytes = _read_resource_bytes(file_url_direct)
                    if file_name_direct:
                        actual_filename = file_name_direct
                    else:
                        actual_filename = "data.csv"
                    if Path(actual_filename).suffix.lower() not in SUPPORTED_FILE_EXTENSIONS:
                        write_response(
                            {
                                "success": False,
                                "request_id": request_id,
                                "error": {
                                    "code": "INVALID_INPUT",
                                    "message": f"Unsupported file type: '{actual_filename}'. "
                                    f"Supported: {', '.join(SUPPORTED_FILE_EXTENSIONS)}",
                                },
                            }
                        )
                        return
                    df = load_data_from_buffer(BytesIO(data_bytes), actual_filename)
                    emit_chunk(
                        "data_loaded",
                        {
                            "rows": df.shape[0],
                            "columns": df.shape[1],
                            "source": "res_url",
                        },
                    )
                except Exception as e:
                    write_response(
                        {
                            "success": False,
                            "request_id": request_id,
                            "error": {"code": "FILE_LOAD_ERROR", "message": str(e)},
                        }
                    )
                    return
            else:
                # Direct HTTP URL (presigned S3 or any HTTP URL) - preferred path
                emit_chunk("status", {"message": "Downloading file from URL"})

                # Determine filename for format detection
                if file_name_direct:
                    actual_filename = file_name_direct
                else:
                    # Extract filename from URL path (strips query string)
                    url_path = urlparse(file_url_direct).path
                    actual_filename = Path(url_path).name
                    # Strip UUID prefix if present: "uuid_realname.xlsx" -> "realname.xlsx"
                    actual_filename = (
                        re.sub(
                            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}_",
                            "",
                            actual_filename,
                            flags=re.IGNORECASE,
                        )
                        or actual_filename
                    )

                # Validate extension
                if Path(actual_filename).suffix.lower() not in SUPPORTED_FILE_EXTENSIONS:
                    write_response(
                        {
                            "success": False,
                            "request_id": request_id,
                            "error": {
                                "code": "INVALID_INPUT",
                                "message": f"Unsupported file type: '{actual_filename}'. "
                                f"Supported: {', '.join(SUPPORTED_FILE_EXTENSIONS)}",
                            },
                        }
                    )
                    return

                try:
                    buffer = download_file_from_url(
                        file_url_direct, actual_filename)
                    df = load_data_from_buffer(buffer, actual_filename)
                    emit_chunk(
                        "data_loaded",
                        {
                            "rows": df.shape[0],
                            "columns": df.shape[1],
                            "source": "file_url",
                        },
                    )
                except Exception as e:
                    write_response(
                        {
                            "success": False,
                            "request_id": request_id,
                            "error": {"code": "FILE_DOWNLOAD_ERROR", "message": str(e)},
                        }
                    )
                    return

        elif files_list and len(files_list) > 0:
            # Use file_uris parameter (file upload)
            emit_chunk("status", {"message": "Processing uploaded file"})

            # Find first suitable data file
            data_file = None
            for file_item in files_list:
                filename = file_item.get("name", "")
                suffix = Path(filename).suffix.lower()
                if suffix in SUPPORTED_FILE_EXTENSIONS:
                    data_file = file_item
                    actual_filename = filename
                    break

            if not data_file:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "INVALID_INPUT",
                            "message": f"No supported data file found in __files__. Supported: {', '.join(SUPPORTED_FILE_EXTENSIONS)}",
                        },
                    }
                )
                return

            # Try base64 content first (if present), then fall back to URL
            file_content_base64 = data_file.get("content", "")
            file_url = data_file.get("url", "")

            try:
                if file_content_base64:
                    # Load from base64 content
                    emit_chunk(
                        "status", {"message": "Loading file from base64 content"})
                    df = load_data_from_base64(
                        file_content_base64, actual_filename)
                    emit_chunk(
                        "data_loaded",
                        {
                            "rows": df.shape[0],
                            "columns": df.shape[1],
                            "source": "base64_content",
                        },
                    )
                elif file_url:
                    # Download file from URL
                    emit_chunk(
                        "status", {"message": "Downloading file from URL"})
                    if file_url.startswith("res://"):
                        buffer = BytesIO(_read_resource_bytes(file_url))
                    else:
                        buffer = download_file_from_url(file_url, actual_filename)
                    df = load_data_from_buffer(buffer, actual_filename)
                    emit_chunk(
                        "data_loaded",
                        {"rows": df.shape[0],
                            "columns": df.shape[1], "source": "url"},
                    )
                else:
                    # Neither content nor URL provided
                    write_response(
                        {
                            "success": False,
                            "request_id": request_id,
                            "error": {
                                "code": "INVALID_INPUT",
                                "message": "Neither 'content' (base64) nor 'url' provided in __files__",
                            },
                        }
                    )
                    return
            except Exception as e:
                write_response(
                    {
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "FILE_LOAD_ERROR",
                            "message": str(e),
                        },
                    }
                )
                return

        else:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": "No data source provided",
                    },
                }
            )
            return

        # Continue with existing logic...

        data_summary = get_data_summary(df)

        emit_chunk("status", {"message": "Generating analysis code with LLM"})

        # Build prompt with length validation. The save rules live inside
        # build_analysis_prompt and are present for every output_format —
        # charts must survive a natural-language request with no png enum.
        prompt = build_analysis_prompt(data_summary, question, output_format)

        # Validate prompt length
        if len(prompt) > MAX_PROMPT_LENGTH:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "PROMPT_TOO_LONG",
                        "message": f"Generated prompt exceeds maximum length of {MAX_PROMPT_LENGTH} characters",
                    },
                }
            )
            return

        try:
            llm_response = call_llm_with_cache(llm_api_url, llm_model, prompt)
        except Exception as llm_error:
            write_response({
                "success": False,
                "request_id": request_id,
                "error": {
                    "code": "LLM_ERROR",
                    "message": describe_llm_failure(llm_error, llm_model),
                },
            })
            return
        code = extract_code(llm_response)

        emit_chunk("code_generated", {"code_length": len(code)})

        if use_sandbox:
            sandbox_required = os.environ.get("SANDBOX_REQUIRED", "false").lower() == "true"
            if not docker_sandbox_available():
                if sandbox_required:
                    write_response({
                        "success": False,
                        "request_id": request_id,
                        "error": {
                            "code": "SANDBOX_UNAVAILABLE",
                            "message": (
                                "Docker sandbox is required (SANDBOX_REQUIRED=true) but "
                                "Docker is not available. Code execution denied for security. "
                                "Install and start Docker, then try again."
                            ),
                        },
                    })
                    return

                # No daemon/socket: degrade to restricted in-process execution
                # instead of failing the whole call.
                emit_chunk(
                    "warning",
                    {"message": "Executing user code in restricted mode (no Docker sandbox)"},
                )
                exec_result = execute_code_safely(code, df, request_id)
            else:
                emit_chunk("status", {"message": "Executing code in sandbox"})
                exec_result = execute_code_in_sandbox(code, df, request_id)
        else:
            # Guard: unsafe exec() blocked when SANDBOX_REQUIRED=true
            sandbox_required = os.environ.get("SANDBOX_REQUIRED", "false").lower() == "true"
            if sandbox_required:
                write_response({
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "SANDBOX_UNAVAILABLE",
                        "message": (
                            "Docker sandbox is required (SANDBOX_REQUIRED=true) but "
                            "sandbox mode is disabled (use_sandbox=false). Code execution denied. "
                            "Set use_sandbox=true and ensure Docker is running."
                        ),
                    },
                })
                return

            emit_chunk(
                "warning", {"message": "Using unsafe exec() - sandbox disabled"})
            exec_result = execute_code_safely(code, df, request_id)

        if not exec_result["success"] and not exec_result["result"]:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "EXECUTION_FAILED",
                        "message": "Code execution failed",
                        "details": exec_result["stderr"],
                    },
                }
            )
            return

        emit_chunk("status", {"message": "Formatting results"})

        result = exec_result["result"]
        formatted_result = format_result(
            result, output_format, exec_result.get("stdout", ""))

        response_text = f"**Question:** {question}\n\n"
        if exec_result["stdout"]:
            # Clean output of protocol chunks before displaying
            cleaned_stdout = clean_output(exec_result["stdout"])
            response_text += (
                f"**Analysis output:**\n```\n{cleaned_stdout}\n```\n\n"
            )
        response_text += f"**Result:**\n{formatted_result}"

        structured = {
            "question": question,
            "generated_code": code,
            "result": result
            if isinstance(result, (str, int, float, bool, list, dict))
            else formatted_result,
            "stdout": exec_result["stdout"],
            "data_shape": list(df.shape),
        }

        if "chunks" in exec_result:
            structured["execution_chunks"] = exec_result["chunks"]

        emit_chunk("complete", {"success": True})

        content = [{"type": "text", "text": response_text}]

        files = exec_result.get("structured", {}).get("files", {})
        if files:
            for filename, data in files.items():
                if filename.lower().endswith(".png"):
                    content.append(
                        {"type": "image", "data": data, "mimeType": "image/png"}
                    )

        write_response(
            {
                "success": True,
                "request_id": request_id,
                "content": content,
                "structured_content": structured,
            }
        )

    except FileNotFoundError as e:
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", ""),
                "error": {"code": "FILE_NOT_FOUND", "message": str(e)},
            }
        )
    except ValueError as e:
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", ""),
                "error": {"code": "INVALID_INPUT", "message": str(e)},
            }
        )
    except PermissionError as e:
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", ""),
                "error": {"code": "PERMISSION_DENIED", "message": str(e)},
            }
        )
    except Exception as e:
        # Check if it's a requests exception
        error_code = "EXECUTION_FAILED"
        error_message = str(e)

        if REQUESTS_AVAILABLE and requests is not None:
            if isinstance(e, requests.RequestException):
                error_code = "LLM_ERROR"
                error_message = f"Failed to call LLM: {str(e)}"

        logger.error(
            "Unhandled exception in data_analysis",
            extra_data={"error": error_message,
                        "traceback": traceback.format_exc()},
        )
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", ""),
                "error": {
                    "code": error_code,
                    "message": error_message,
                },
            }
        )


if __name__ == "__main__":
    main()
