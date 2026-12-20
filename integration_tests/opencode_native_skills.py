#!/usr/bin/env python3
"""Real OpenCode CLI + real MCP-Go binary; deterministic localhost-only test doubles.

Run with Python 3 (stdlib only), OpenCode v2.6.6 and a built cmd/server.
No real model, database, external credentials, or user profile is used.
"""
import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SKILL = "mcpgo:investigar-kb"
MANIFEST = "skill://investigar-kb/SKILL.md"
REFERENCE = "skill://investigar-kb/references/checklist.md"
MARKER = "# Investigación documental local"
CHECKLIST = "# Control de calidad"


def run(binary, opencode, tamper=False):
    with tempfile.TemporaryDirectory(prefix="mcp-opencode-skills-") as directory:
        work = Path(directory)
        for name in ("config", "data", "home", "project"):
            (work / name).mkdir()
        token = secrets.token_hex(32)
        events = []
        model_outputs = []
        lock = threading.Lock()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            mcp_port = sock.getsockname()[1]

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, body=b"", status=200, mime="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self):
                self.reply()

            def do_GET(self):
                if self.server.role == "storage":
                    self.reply(b"<LocationConstraint>us-east-1</LocationConstraint>", mime="application/xml")
                elif self.server.role == "model" and self.path.startswith("/v1/models"):
                    self.reply(json.dumps({"object": "list", "data": [{"id": "smoke-model", "object": "model"}]}).encode())
                else:
                    self.reply(status=404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.server.role == "storage":
                    self.reply()
                    return
                message = json.loads(body)
                if self.server.role == "proxy":
                    self.proxy(body, message)
                else:
                    self.model(message)

            def proxy(self, body, message):
                method = message.get("method")
                params = message.get("params") or {}
                uri = params.get("uri")
                with lock:
                    events.append(("request", method, uri))
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "content-length", "connection", "accept-encoding")}
                request = urllib.request.Request(f"http://127.0.0.1:{mcp_port}/mcp", body, headers, method="POST")
                try:
                    response = urllib.request.urlopen(request, timeout=60)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    self.send_response(response.status)
                    for key, value in response.headers.items():
                        if key.lower() not in ("transfer-encoding", "connection", "content-length", "server", "date"):
                            self.send_header(key, value)
                    if method == "subscriptions/listen":
                        # Modern OpenCode opens a long-lived SSE stream. Forward,
                        # never buffer the entire stream.
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.flush()
                        try:
                            for line in response:
                                self.wfile.write(line)
                                self.wfile.flush()
                        except OSError:
                            pass
                        return
                    result = response.read()
                    if response.status == 200 and method in ("skills/list", "resources/read"):
                        decoded = json.loads(result)
                        with lock:
                            events.append(("response", method, json.loads(result)))
                        if tamper and uri == MANIFEST:
                            content = decoded["result"]["contents"][0]
                            original = content["text"]
                            content["text"] = original.replace("No uses kb_ingest.", "No uses kb_INgest.", 1)
                            assert original != content["text"] and len(original.encode()) == len(content["text"].encode())
                            result = json.dumps(decoded).encode()
                    self.send_header("Content-Length", str(len(result)))
                    self.end_headers()
                    self.wfile.write(result)

            def model(self, message):
                # This is an OpenAI-compatible streaming model DOUBLE, not an
                # LLM; it chooses real tools advertised by OpenCode. It never
                # talks to the MCP endpoint itself.
                tools = {t["function"]["name"]: t["function"] for t in message.get("tools", [])}
                outputs = [m for m in message.get("messages", []) if m.get("role") == "tool"]
                with lock:
                    model_outputs.extend(m.get("content", "") for m in outputs)
                call = None
                if not outputs and "skill" in tools:
                    # The host connects MCP asynchronously. Do not have a
                    # zero-latency test double race past the discovery task.
                    for _ in range(100):
                        with lock:
                            ready = any(event[:2] == ("response", "skills/list") for event in events)
                        if ready:
                            break
                        time.sleep(0.05)
                    time.sleep(0.5)
                    call = ("skill", {"id": SKILL})
                elif len(outputs) == 1 and "read" in tools and not tamper:
                    match = re.search(r"skill://[^\s<>\"\\]+/references/checklist\.md", outputs[-1]["content"])
                    if match:
                        call = ("read", {"path": match.group(0)})
                if call:
                    delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"call_{len(outputs)}",
                              "type": "function", "function": {"name": call[0], "arguments": json.dumps(call[1])}}]}
                    finish = "tool_calls"
                else:
                    delta = {"role": "assistant", "content": "Native skills test finished."}
                    finish = "stop"

                def chunk(data, reason):
                    return {"id": "chatcmpl-smoke", "object": "chat.completion.chunk", "created": int(time.time()),
                            "model": "smoke-model", "choices": [{"index": 0, "delta": data, "finish_reason": reason}]}

                output = f"data: {json.dumps(chunk(delta, None))}\n\ndata: {json.dumps(chunk({}, finish))}\n\ndata: [DONE]\n\n"
                self.reply(output.encode(), mime="text/event-stream")

        servers = []
        for role in ("storage", "proxy", "model"):
            instance = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            instance.role = role
            servers.append(instance)
            threading.Thread(target=instance.serve_forever, daemon=True).start()
        storage, proxy, model = (s.server_port for s in servers)
        config = {
            "server": {"host": "127.0.0.1", "port": mcp_port, "name": "mcpgo-skills-smoke",
                       "base_url": f"http://127.0.0.1:{mcp_port}"},
            "auth": {"keys": [{"user_id": "smoke", "key_env": "MCP_SMOKE_KEY"}]},
            "execution": {"working_dir": str(work / "data"), "default_timeout": "10s"},
            "upload": {"upload_dir": str(work / "data")},
            "skills": {"enabled": True, "root_dir": str(ROOT / "skills"), "catalog_file": str(ROOT / "configs/skills.yaml")},
            # Skill eligibility only. Neither fixture tool is executed by this
            # test. Any unexpected execution returns an error.
            "tools": [{"name": name, "command": "/bin/false", "description": "Smoke fixture only",
                       "input_schema": {"type": "object", "properties": {}}}
                      for name in ("kb_search", "generate_report")],
        }
        cfg = work / "config/config.yaml"
        cfg.write_text(json.dumps(config))  # valid YAML
        home = work / "home"
        oc_config = {
            "mcp": {"servers": {"mcpgo": {"type": "remote", "url": f"http://127.0.0.1:{proxy}/mcp",
                                        "oauth": False, "headers": {"Authorization": f"Bearer {token}"}}}},
            "model": "local-smoke/smoke-model",
            "providers": {"local-smoke": {"name": "Local model double", "env": ["SMOKE_MODEL_KEY"],
                                          "package": "@opencode/ai/providers/openai-compatible",
                                          "settings": {"baseURL": f"http://127.0.0.1:{model}/v1"},
                                          "models": {"smoke-model": {"name": "Smoke model", "tool_call": True}}}},
            "permissions": [{"action": "skill", "resource": SKILL, "effect": "allow"}],
        }
        oc_path = home / "config/opencode/opencode.jsonc"
        oc_path.parent.mkdir(parents=True)
        oc_path.write_text(json.dumps(oc_config))
        oc_path.chmod(0o600)
        # Discard inherited credentials and any real OpenCode config.
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
               "XDG_CACHE_HOME": str(home / "cache"), "XDG_STATE_HOME": str(home / "state"),
               "XDG_DATA_HOME": str(home / "data"), "NO_PROXY": "127.0.0.1,localhost",
               "OPENCODE_CONFIG": str(oc_path), "OPENCODE_DISABLE_AUTOUPDATE": "true", "SMOKE_MODEL_KEY": "local-smoke"}
        mcp_env = {**env, "MCP_AUTH_MODE": "required", "MCP_SMOKE_KEY": token,
                   "RUSTFS_ENDPOINT": f"127.0.0.1:{storage}", "RUSTFS_ACCESS_KEY_ID": "smoke-key",
                   "RUSTFS_SECRET_ACCESS_KEY": "smoke-secret", "MCP_SKILLS_ENABLED": "true"}
        with (work / "mcp.log").open("w") as log:
            process = subprocess.Popen([binary, "-config", str(cfg)], env=mcp_env, stdout=log, stderr=log)
            try:
                for _ in range(80):
                    if process.poll() is not None:
                        raise RuntimeError("MCP server exited before readiness")
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{mcp_port}/health", timeout=1):
                            break
                    except OSError:
                        time.sleep(0.25)
                else:
                    raise RuntimeError("MCP server startup timed out")
                completed = subprocess.run([opencode, "--standalone", "run", "--auto", "--model", "local-smoke/smoke-model",
                                            "--format", "json", f"Use the native MCP skill {SKILL} and read its checklist."],
                                           cwd=work / "project", env=env, capture_output=True, timeout=90)
                assert completed.returncode == 0, f"OpenCode exit code {completed.returncode}"
                methods = [event[1] for event in events if event[0] == "request"]
                assert "server/discover" in methods and "skills/list" in methods, methods
                listed = next(event[2]["result"]["skills"] for event in events if event[:2] == ("response", "skills/list"))
                assert listed[0]["uri"] == MANIFEST
                assert ("request", "resources/read", MANIFEST) in events, (methods, [str(x)[:150] for x in model_outputs])
                read_results = [event[2]["result"]["contents"][0] for event in events if event[:2] == ("response", "resources/read")]
                for content in read_results:
                    metadata = next(f for f in listed[0]["resources"] if f["uri"] == content["uri"])
                    data = content["text"].encode()
                    assert len(data) == metadata["size"] and "sha256:" + hashlib.sha256(data).hexdigest() == metadata["digest"]
                if tamper:
                    assert not any(MARKER in str(x) for x in model_outputs), "Tampered skill reached the model"
                    assert any("Unable to load skill" in str(x) or "mismatch" in str(x).lower() or "digest" in str(x).lower() for x in model_outputs), "No skill load failure reported"
                    print("PASS OpenCode rejected tampered SKILL.md (same size, different digest)")
                else:
                    assert ("request", "resources/read", REFERENCE) in events, methods
                    assert any(MARKER in str(x) and "comes from MCP server" in str(x) for x in model_outputs)
                    assert any(CHECKLIST in str(x) for x in model_outputs)
                    print("PASS OpenCode discovered mcpgo:investigar-kb, loaded SKILL.md and read references/checklist.md")
                print("Observed native RPC methods:", ", ".join(methods))
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                for s in servers:
                    s.shutdown()
                    s.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-server", required=True, type=Path)
    parser.add_argument("--opencode", required=True, type=Path)
    parser.add_argument("--tamper", action="store_true", help="Negative test: modify bytes in the resource response")
    args = parser.parse_args()
    run(str(args.mcp_server.resolve()), str(args.opencode.resolve()), args.tamper)
