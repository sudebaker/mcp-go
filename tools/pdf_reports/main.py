#!/usr/bin/env python3
"""
PDF Report Generation Tool.
Generates PDF reports from structured data using Jinja2 templates and WeasyPrint.

Supported report types:
- incident: Incident reports
- meeting: Meeting minutes
- audit: Audit reports
- executive_summary: Executive summary reports with key findings
- formal_report: Formal reports with charts and tables
- corporate_email: Corporate email format (plain text style)
"""

import json
import os
import sys
import traceback
import base64
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common.validators import resource_filename, validate_output_path
from common.structured_logging import get_logger

logger = get_logger(__name__, "pdf_reports")

# El cliente MCP (Aristeo) descarga lo que venga en ``resource.blob``; una ruta
# local del servidor no es un fichero para el usuario. Límite acordado con el
# cliente: 2 MiB por FICHERO, hasta tres ficheros por resultado. Ojo: por el cable
# viajan ~2,67 MB de Base64 (+33 %) en el peor caso admitido; el límite se mide
# sobre el fichero, no sobre la cadena, y es el cliente quien lo aplica.
MAX_RESOURCE_BYTES = 2 * 1024 * 1024

try:
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    from jinja2.sandbox import SandboxedEnvironment
    from weasyprint import HTML, CSS
    import markdown

    DEPENDENCIES_AVAILABLE = True
except ImportError:
    DEPENDENCIES_AVAILABLE = False
    SandboxedEnvironment = None


_template_env = None


def get_template_env() -> "Environment":
    """Get or create cached Jinja2 environment with sandbox security.

    SECURITY: Uses SandboxedEnvironment to prevent template injection attacks
    while allowing safe template operations.
    """
    global _template_env
    if _template_env is None:
        templates_dir = Path(os.environ.get("TEMPLATES_DIR", "/app/templates/reports"))

        if SandboxedEnvironment is not None:
            _template_env = SandboxedEnvironment(
                loader=FileSystemLoader(templates_dir),
                autoescape=select_autoescape(["html", "xml"]),
            )
        else:
            _template_env = Environment(
                loader=FileSystemLoader(templates_dir),
                autoescape=select_autoescape(["html", "xml"]),
            )
    return _template_env


def get_default_output_dir() -> Path:
    """Get default output directory."""
    return Path("/tmp/reports")


def read_request() -> dict[str, Any]:
    """Read JSON request from STDIN."""
    input_data = sys.stdin.read()
    return json.loads(input_data)


def write_response(response: dict[str, Any]) -> None:
    """Write JSON response to STDOUT."""
    print(json.dumps(response))


def build_base_context(data: dict[str, Any], report_type: str) -> dict[str, Any]:
    """Build common context with defaults."""
    return {
        "report_type": report_type,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "title": data.get("title", f"{report_type.title()} Report"),
    }


def generate_pdf(
    html_content: str, output_path: Path, css_path: Path | None = None
) -> None:
    """Generate PDF from HTML content."""
    html = HTML(string=html_content)

    stylesheets = []
    if css_path and css_path.exists():
        stylesheets.append(CSS(filename=str(css_path)))

    output_path.parent.mkdir(parents=True, exist_ok=True)

    html.write_pdf(str(output_path), stylesheets=stylesheets)


def render_incident_report(data: dict[str, Any], env: "Environment") -> str:
    """Render incident report template."""
    template = env.get_template("incident.html")

    context = build_base_context(data, "incident")
    context.update(
        {
            "incident_id": data.get("incident_id", "N/A"),
            "date": data.get("date", datetime.now().strftime("%Y-%m-%d")),
            "time": data.get("time", datetime.now().strftime("%H:%M")),
            "severity": data.get("severity", "Medium"),
            "status": data.get("status", "Open"),
            "reported_by": data.get("reported_by", "Unknown"),
            "description": data.get("description", ""),
            "affected_systems": data.get("affected_systems", []),
            "timeline": data.get("timeline", []),
            "root_cause": data.get("root_cause", "Under investigation"),
            "resolution": data.get("resolution", "Pending"),
            "lessons_learned": data.get("lessons_learned", []),
        }
    )

    return template.render(**context)


def render_meeting_report(data: dict[str, Any], env: "Environment") -> str:
    """Render meeting minutes template."""
    template = env.get_template("meeting.html")

    context = build_base_context(data, "meeting")
    context.update(
        {
            "meeting_id": data.get("meeting_id", "N/A"),
            "date": data.get("date", datetime.now().strftime("%Y-%m-%d")),
            "time": data.get("time", ""),
            "duration": data.get("duration", ""),
            "location": data.get("location", ""),
            "organizer": data.get("organizer", ""),
            "attendees": data.get("attendees", []),
            "absent": data.get("absent", []),
            "agenda": data.get("agenda", []),
            "discussions": data.get("discussions", []),
            "decisions": data.get("decisions", []),
            "action_items": data.get("action_items", []),
            "next_meeting": data.get("next_meeting", "TBD"),
        }
    )

    return template.render(**context)


def render_audit_report(data: dict[str, Any], env: "Environment") -> str:
    """Render audit report template."""
    template = env.get_template("audit.html")

    context = build_base_context(data, "audit")
    context.update(
        {
            "audit_id": data.get("audit_id", "N/A"),
            "audit_type": data.get("audit_type", "General"),
            "period_start": data.get("period_start", ""),
            "period_end": data.get("period_end", ""),
            "auditor": data.get("auditor", ""),
            "department": data.get("department", ""),
            "executive_summary": data.get("executive_summary", ""),
            "scope": data.get("scope", []),
            "methodology": data.get("methodology", ""),
            "findings": data.get("findings", []),
            "recommendations": data.get("recommendations", []),
            "management_response": data.get("management_response", ""),
            "risk_rating": data.get("risk_rating", "Medium"),
        }
    )

    return template.render(**context)


def render_executive_summary_report(data: dict[str, Any], env: "Environment") -> str:
    """Render executive summary report template."""
    template = env.get_template("executive_summary.html")

    context = build_base_context(data, "executive_summary")
    context.update(
        {
            "logo_url": data.get("logo_url"),
            "prepared_by": data.get("prepared_by", ""),
            "reviewed_by": data.get("reviewed_by", ""),
            "period": data.get("period", ""),
            "date": data.get("date", datetime.now().strftime("%Y-%m-%d")),
            "executive_summary": data.get("executive_summary", ""),
            "key_findings": data.get("key_findings", []),
            "recommendations": data.get("recommendations", []),
            "next_steps": data.get("next_steps", []),
            "additional_notes": data.get("additional_notes", ""),
        }
    )

    return template.render(**context)


def render_formal_report(data: dict[str, Any], env: "Environment") -> str:
    """Render formal report with charts template."""
    template = env.get_template("formal_report.html")

    content_markdown = data.get("content", "")
    
    context = build_base_context(data, "formal_report")
    
    if content_markdown:
        content_html = markdown.markdown(
            content_markdown, extensions=["tables", "fenced_code", "nl2br"]
        )
        context.update(
            {
                "logo_url": data.get("logo_url"),
                "report_id": data.get("report_id", ""),
                "author": data.get("author", ""),
                "department": data.get("department", ""),
                "period_start": data.get("period_start", ""),
                "period_end": data.get("period_end", ""),
                "date": data.get("date", datetime.now().strftime("%Y-%m-%d")),
                "classification": data.get("classification", ""),
                "executive_summary": data.get("executive_summary", ""),
                "sections": [],
                "recommendations": [],
                "conclusion": content_html,
                "appendix": [],
                "confidentiality": data.get("confidentiality", "Confidential Document"),
            }
        )
    else:
        context.update(
            {
                "logo_url": data.get("logo_url"),
                "report_id": data.get("report_id", ""),
                "author": data.get("author", ""),
                "department": data.get("department", ""),
                "period_start": data.get("period_start", ""),
                "period_end": data.get("period_end", ""),
                "date": data.get("date", datetime.now().strftime("%Y-%m-%d")),
                "classification": data.get("classification", ""),
                "executive_summary": data.get("executive_summary", ""),
                "sections": data.get("sections", []),
                "recommendations": data.get("recommendations", []),
                "conclusion": data.get("conclusion", ""),
                "appendix": data.get("appendix", []),
                "confidentiality": data.get("confidentiality", "Confidential Document"),
            }
        )

    return template.render(**context)


def render_corporate_email(data: dict[str, Any], env: "Environment") -> str:
    """Render corporate email template."""
    template = env.get_template("corporate_email.html")

    context = build_base_context(data, "corporate_email")
    context.update(
        {
            "logo_url": data.get("logo_url"),
            "from": data.get("from", ""),
            "to": data.get("to", ""),
            "cc": data.get("cc", ""),
            "bcc": data.get("bcc", ""),
            "subject": data.get("subject", "Email Communication"),
            "date": data.get("date", datetime.now().strftime("%Y-%m-%d")),
            "salutation": data.get("salutation", ""),
            "body": data.get("body", ""),
            "body_sections": data.get("body_sections", []),
            "action_required": data.get("action_required", ""),
            "attachments": data.get("attachments", []),
            "closing": data.get("closing", ""),
            "signature": data.get("signature", {}),
            "confidentiality": data.get(
                "confidentiality", "Confidential Email Communication"
            ),
        }
    )

    return template.render(**context)


def render_llm_response(data: dict[str, Any], env: "Environment") -> str:
    """Render LLM response as PDF report with corporate styling."""
    template = env.get_template("llm_response.html")

    content_markdown = data.get("content", "")
    content_html = markdown.markdown(
        content_markdown, extensions=["tables", "fenced_code", "nl2br"]
    )

    context = build_base_context(data, "llm_response")
    context.update(
        {
            "content_html": content_html,
            "author": data.get("author", "AI Assistant"),
            "logo_url": data.get("logo_url"),
            "confidentiality": data.get("confidentiality", "Internal Document"),
        }
    )

    return template.render(**context)


def main() -> None:
    if not DEPENDENCIES_AVAILABLE:
        write_response(
            {
                "success": False,
                "request_id": "",
                "error": {
                    "code": "DEPENDENCY_MISSING",
                    "message": "Required dependencies not available. Install: jinja2, weasyprint",
                },
            }
        )
        return

    try:
        request = read_request()
        request_id = request.get("request_id", "")
        arguments = request.get("arguments", {})

        report_type = arguments.get("report_type")
        data = arguments.get("data", {})
        output_path = arguments.get("output_path")

        if not report_type:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": "report_type is required",
                    },
                }
            )
            return

        if not output_path:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = get_default_output_dir() / f"{report_type}_{timestamp}.pdf"
        else:
            output_path_str = output_path
            # Allow /tmp for temporary reports, /data for persistent ones
            allowed_dir = "/tmp" if output_path_str.startswith("/tmp/") else "/data"
            validate_output_path(output_path_str, allowed_dir)
            output_path = Path(output_path_str)

        env = get_template_env()

        renderers = {
            "incident": render_incident_report,
            "meeting": render_meeting_report,
            "audit": render_audit_report,
            "executive_summary": render_executive_summary_report,
            "formal_report": render_formal_report,
            "corporate_email": render_corporate_email,
            "llm_response": render_llm_response,
        }

        if report_type not in renderers:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": f"Unknown report type: {report_type}. Valid types: {list(renderers.keys())}",
                    },
                }
            )
            return

        html_content = renderers[report_type](data, env)

        templates_dir = Path(os.environ.get("TEMPLATES_DIR", "/app/templates/reports"))
        styles_css_path = templates_dir / "styles.css"

        generate_pdf(
            html_content,
            output_path,
            styles_css_path if styles_css_path.exists() else None,
        )

        try:
            with open(output_path, "rb") as pdf_file:
                pdf_content = pdf_file.read()
        except OSError as read_error:
            logger.error(
                "Generated PDF cannot be read back",
                extra_data={"path": str(output_path), "error": str(read_error)},
            )
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "ARTIFACT_UNREADABLE",
                        "message": (
                            "The report was rendered but the PDF could not be read "
                            "back, so there are no bytes to deliver to the client. "
                            "No local path is returned in place of the file."
                        ),
                    },
                }
            )
            return

        file_size = len(pdf_content)
        if file_size > MAX_RESOURCE_BYTES:
            write_response(
                {
                    "success": False,
                    "request_id": request_id,
                    "error": {
                        "code": "ARTIFACT_TOO_LARGE",
                        "message": (
                            f"The generated PDF is {file_size} bytes and the delivery "
                            f"limit is {MAX_RESOURCE_BYTES} bytes (2 MiB). Reduce the "
                            "report data or split it into several reports; the file is "
                            "not attached because the client would reject it."
                        ),
                    },
                }
            )
            return

        pdf_base64 = base64.b64encode(pdf_content).decode("utf-8")
        # Nombre seguro, sin rutas: el ``uri`` de un resource es el nombre con el
        # que el cliente guarda/descarga el fichero, no la ruta del servidor.
        resource_name = resource_filename(str(output_path), ".pdf")

        response_content = [
            {
                "type": "text",
                "text": (
                    f"Report generated successfully: {resource_name} "
                    f"(application/pdf, {file_size} bytes). The PDF is attached as a "
                    "resource; use the resource blob, not a server path."
                ),
            },
            {
                "type": "resource",
                "resource": {
                    "uri": resource_name,
                    "mimeType": "application/pdf",
                    "blob": pdf_base64,
                },
            },
        ]

        structured_content = {
            "report_type": report_type,
            "filename": resource_name,
            "mime_type": "application/pdf",
            "file_size": file_size,
        }

        write_response(
            {
                "success": True,
                "request_id": request_id,
                "content": response_content,
                "structured_content": structured_content,
            }
        )

    except ValueError as e:
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", "")
                if "request" in dir()
                else "",
                "error": {"code": "INVALID_INPUT", "message": str(e)},
            }
        )
    except FileNotFoundError as e:
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", "")
                if "request" in dir()
                else "",
                "error": {"code": "FILE_NOT_FOUND", "message": str(e)},
            }
        )
    except Exception as e:
        logger.error(
            "Unhandled exception in pdf_reports",
            extra_data={"error": str(e), "traceback": traceback.format_exc()},
        )
        write_response(
            {
                "success": False,
                "request_id": request.get("request_id", "")
                if "request" in dir()
                else "",
                "error": {
                    "code": "EXECUTION_FAILED",
                    "message": str(e),
                },
            }
        )


if __name__ == "__main__":
    main()