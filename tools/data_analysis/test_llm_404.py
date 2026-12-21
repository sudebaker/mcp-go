#!/usr/bin/env python3
"""Why analyze_data answered `Permanent error from LLM API: 404`, without a real LLM.

A stub OpenAI-compatible endpoint proves the two halves of the diagnosis:

1. the request path this tool builds is right — an endpoint whose base URL ends in
   `/v1` and that serves the requested model answers 200 and the tool gets text;
2. the 404 comes from the **model**, not from the URL: a model the endpoint does not
   serve gets Ollama's/OpenAI's "model not found" 404, which the retry wrapper turns
   into `Permanent error from LLM API: 404` — the message the operator saw, with the
   reason stripped off.

The tool now explains that case instead of forwarding the bare status code.
"""

import importlib.util
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.dirname(_HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(_HERE))

_spec = importlib.util.spec_from_file_location("data_analysis_main_404", os.path.join(_HERE, "main.py"))
main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(main)

from common.llm_cache import call_llm_with_cache  # noqa: E402
from common.retry import PermanentError  # noqa: E402

SERVED_MODEL = "served-model"


class StubLLM(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - http.server naming
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"message": f"path {self.path} not found"}})
            return
        model = body.get("model")
        if model != SERVED_MODEL:
            self._send(404, {"error": {"message": f"model '{model}' not found, try pulling it first"}})
            return
        self._send(200, {"choices": [{"message": {"content": "```python\nprint(1)\n```"}}]})

    def _send(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args) -> None:  # keep pytest output clean
        return None


@pytest.fixture(scope="module")
def stub_llm():
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubLLM)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def openai_format(monkeypatch):
    """The stub speaks the OpenAI-compatible protocol, as the configured provider does."""

    monkeypatch.setenv("LLM_API_FORMAT", "openai")


def test_a_served_model_answers_so_the_url_and_protocol_are_right(stub_llm):
    answer = call_llm_with_cache(stub_llm, SERVED_MODEL, "write code")

    assert "print(1)" in answer


def test_an_unserved_model_is_a_404_about_the_model_not_the_url(stub_llm):
    with pytest.raises(PermanentError) as excinfo:
        call_llm_with_cache(stub_llm, "llama3", "write code")

    assert "404" in str(excinfo.value)


def test_the_tool_explains_the_404_instead_of_forwarding_the_status():
    described = main.describe_llm_failure(
        PermanentError("Permanent error from LLM API: 404"), "llama3"
    )

    assert "llama3" in described
    assert "LLM_MODEL" in described and "LLM_API_URL" in described
    assert "404" in described


def test_any_other_failure_keeps_its_own_message():
    described = main.describe_llm_failure(RuntimeError("connection reset"), "llama3")

    assert described == "connection reset"
