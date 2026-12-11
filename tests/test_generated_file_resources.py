"""Generated files must travel as MCP resources, not as server paths.

Reported by Aristeo (docs/mcp-generated-files-issue.md): `generate_report` answered
success with `Report generated successfully: /tmp/reports/….pdf` and no bytes, and
`canvas_diagram` answered with text and a RustFS/path reference but never the
canvas. A path in the MCP server filesystem is not a file the user can download, so
both tools now return the artifact in `resource.blob` with a safe filename as `uri`
and a useful failure when it cannot be delivered (unreadable or over 2 MiB).
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

MAX_RESOURCE_BYTES = 2 * 1024 * 1024


def _load(name: str, relative: str):
    path = TOOLS_DIR / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resource_of(response: dict) -> dict:
    for block in response.get("content", []):
        if block.get("type") == "resource":
            return block["resource"]
    raise AssertionError(f"no resource block in {json.dumps(response)[:400]}")


# ── pdf_reports ───────────────────────────────────────────────────────────

@pytest.fixture
def pdf_module(tmp_path, monkeypatch):
    module = _load("pdf_reports_main", "pdf_reports/main.py")
    monkeypatch.setattr(module, "DEPENDENCIES_AVAILABLE", True)
    monkeypatch.setattr(module, "get_template_env", lambda: object())
    monkeypatch.setattr(module, "render_llm_response",
                        lambda data, env: "<html><body>ok</body></html>")
    monkeypatch.setattr(module, "get_default_output_dir", lambda: tmp_path)
    return module


def _run_pdf(module, monkeypatch, pdf_bytes: bytes, output_path=None):
    def fake_generate(html_content, output_path_arg, styles_css_path=None):
        Path(output_path_arg).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path_arg).write_bytes(pdf_bytes)

    monkeypatch.setattr(module, "generate_pdf", fake_generate)
    arguments = {"report_type": "llm_response", "data": {"title": "demo"}}
    if output_path:
        arguments["output_path"] = output_path
    monkeypatch.setattr(module, "read_request",
                        lambda: {"request_id": "req-1", "arguments": arguments})
    captured = {}
    monkeypatch.setattr(module, "write_response", lambda response: captured.update(response))
    module.main()
    return captured


def test_the_pdf_travels_as_a_resource_blob(pdf_module, monkeypatch):
    response = _run_pdf(pdf_module, monkeypatch, b"%PDF-1.7 synthetic")

    assert response["success"] is True
    resource = _resource_of(response)
    assert resource["mimeType"] == "application/pdf"
    assert base64.b64decode(resource["blob"]).startswith(b"%PDF-"), (
        "el cliente descarga el blob: tiene que ser el PDF de verdad")
    assert "text" not in resource, "el base64 no va en text: el cliente lee blob"
    assert resource["uri"].startswith("llm_response_") and resource["uri"].endswith(".pdf")
    assert "/" not in resource["uri"] and not resource["uri"].startswith("file://"), (
        "una ruta local no es un fichero descargable para el cliente")


def test_a_pdf_over_the_limit_fails_instead_of_emitting_a_blob(pdf_module, monkeypatch):
    too_big = b"%PDF-1.7 " + b"0" * (MAX_RESOURCE_BYTES + 10)

    response = _run_pdf(pdf_module, monkeypatch, too_big)

    assert response["success"] is False
    assert response["error"]["code"] == "ARTIFACT_TOO_LARGE"
    assert "2 MiB" in response["error"]["message"]
    assert "content" not in response, "no se emite blob de un fichero que el cliente rechaza"


def test_an_unreadable_pdf_fails_and_does_not_return_a_path(pdf_module, monkeypatch):
    def explode(html_content, output_path_arg, styles_css_path=None):
        Path(output_path_arg).write_bytes(b"")  # se crea vacío y luego se borra
        Path(output_path_arg).unlink()

    monkeypatch.setattr(pdf_module, "generate_pdf", explode)
    monkeypatch.setattr(pdf_module, "read_request",
                        lambda: {"request_id": "req-2",
                                 "arguments": {"report_type": "llm_response", "data": {}}})
    captured = {}
    monkeypatch.setattr(pdf_module, "write_response", lambda response: captured.update(response))

    pdf_module.main()

    assert captured["success"] is False
    assert captured["error"]["code"] == "ARTIFACT_UNREADABLE"
    assert "content" not in captured
    assert "/tmp" not in json.dumps(captured), (
        "un fallo no puede ofrecer la ruta local como forma de obtener el fichero")


def test_the_boundary_at_exactly_the_limit_is_delivered(pdf_module, monkeypatch):
    """2 MiB exactos se entregan: el tope es el fichero, no el Base64 del cable."""
    exact = b"%PDF-1.7 " + b"0" * (MAX_RESOURCE_BYTES - 9)

    response = _run_pdf(pdf_module, monkeypatch, exact)

    assert response["success"] is True
    assert response["structured_content"]["file_size"] == MAX_RESOURCE_BYTES
    blob = _resource_of(response)["blob"]
    assert len(base64.b64decode(blob)) == MAX_RESOURCE_BYTES


def test_the_pdf_structured_content_does_not_carry_the_server_path(pdf_module, monkeypatch):
    response = _run_pdf(pdf_module, monkeypatch, b"%PDF-1.7 synthetic")

    structured = response["structured_content"]
    assert "output_path" not in structured, "la ruta absoluta del servidor no se publica"
    assert structured["filename"].count("/") == 0


# ── nombre de descarga seguro ─────────────────────────────────────────────

@pytest.mark.parametrize("proposed,expected_suffix", [
    ("../../etc/passwd", ".pdf"),
    ("..\\..\\x.pdf", ".pdf"),
    ("C:\\temp\\informe.pdf", ".pdf"),
    ("informe.exe", ".pdf"),
    ("a b\nc.pdf", ".pdf"),
    ("llm_response_20261211_080600.pdf", ".pdf"),
    ("x" * 400, ".canvas"),
])
def test_the_resource_name_is_a_safe_filename_with_the_forced_suffix(proposed, expected_suffix):
    from common.validators import resource_filename

    name = resource_filename(proposed, expected_suffix)

    assert name.endswith(expected_suffix)
    assert 1 <= len(name) <= 120
    assert "/" not in name and "\\" not in name and ".." not in name
    assert all(char.isalnum() or char in "._-" for char in name), name


# ── canvas_diagram ────────────────────────────────────────────────────────

def test_the_canvas_travels_as_a_resource_blob(monkeypatch):
    module = _load("canvas_diagram_main", "canvas_diagram/main.py")
    monkeypatch.setattr(module, "read_request", lambda: {
        "request_id": "req-c1",
        "arguments": {"description": "Cliente -> Pedido -> Factura", "layout": "tree"},
        "context": {},
    })
    captured = {}
    monkeypatch.setattr(module, "write_response", lambda response: captured.update(response))

    module.main()

    assert captured["success"] is True
    resource = _resource_of(captured)
    assert resource["mimeType"] in (
        "application/vnd.obsidian.canvas+json", "application/json")
    assert resource["uri"].endswith(".canvas")
    assert "/" not in resource["uri"], "el uri es un nombre, no una ruta"
    payload = json.loads(base64.b64decode(resource["blob"]).decode("utf-8"))
    assert "nodes" in payload and "edges" in payload, (
        "el blob es el canvas completo, no un resumen")
    assert payload["nodes"], "el canvas sintético debe traer nodos"
    text_block = next(block["text"] for block in captured["content"]
                      if block["type"] == "text")
    assert "**Saved to:**" not in text_block, (
        "la ruta local no puede ofrecerse como forma de obtener el fichero")
    assert "presigned" not in text_block.lower(), (
        "una URL prefirmada es una credencial temporal: no se publica")
    assert "http://" not in text_block and "https://" not in text_block
    structured = captured["structured_content"]
    assert "local_path" not in structured and "rustfs_url" not in structured


def test_an_oversized_canvas_fails_with_a_useful_message(monkeypatch):
    module = _load("canvas_diagram_main_big", "canvas_diagram/main.py")
    monkeypatch.setattr(module, "read_request", lambda: {
        "request_id": "req-c2", "arguments": {"description": "x", "layout": "tree"},
        "context": {},
    })
    monkeypatch.setattr(module, "MAX_RESOURCE_BYTES", 10)  # fuerza el límite
    captured = {}
    monkeypatch.setattr(module, "write_response", lambda response: captured.update(response))

    module.main()

    assert captured["success"] is False
    assert captured["error"]["code"] == "ARTIFACT_TOO_LARGE"
    assert "2 MiB" in captured["error"]["message"] or "limit" in captured["error"]["message"]
    assert "content" not in captured
