package transport

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/mark3labs/mcp-go/server"
	"github.com/sudebaker/mcp-go/internal/auth"
)

// streamableOnlyTestServer builds a real MCP server behind the production mux
// with the keyring switched off, so the routing is what is under test.
func streamableOnlyTestServer(t *testing.T) *httptest.Server {
	t.Helper()

	mcpServer := server.NewMCPServer(
		"test-streamable",
		"1.0.0",
		server.WithToolCapabilities(true),
	)

	srv := NewMCPServer(mcpServer, MCPConfig{
		Host:       "127.0.0.1",
		Port:       0,
		ServerName: "test-streamable",
		Version:    "1.0.0",
		Auth:       chainTestKeyring(t, auth.ModeOff, ""),
	})

	ts := httptest.NewServer(srv.newMux())
	t.Cleanup(ts.Close)
	return ts
}

// The legacy SSE transport is retired: /sse and /message must not be served.
func TestLegacySSEEndpointsAreNotServed(t *testing.T) {
	ts := streamableOnlyTestServer(t)
	client := &http.Client{Timeout: 2 * time.Second}

	sseResp, err := client.Get(ts.URL + "/sse")
	if err != nil {
		t.Fatalf("GET /sse should answer 404 at once, got error: %v", err)
	}
	sseResp.Body.Close()
	if sseResp.StatusCode != http.StatusNotFound {
		t.Errorf("GET /sse: expected 404, got %d", sseResp.StatusCode)
	}

	messageResp, err := client.Post(ts.URL+"/message", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatalf("POST /message failed: %v", err)
	}
	messageResp.Body.Close()
	if messageResp.StatusCode != http.StatusNotFound {
		t.Errorf("POST /message: expected 404, got %d", messageResp.StatusCode)
	}
}

// Streamable HTTP keeps working at /mcp: initialize answers with a JSON-RPC result.
func TestStreamableHTTPAnswersInitializeAtMcp(t *testing.T) {
	ts := streamableOnlyTestServer(t)

	payload := map[string]interface{}{
		"jsonrpc": "2.0",
		"id":      1,
		"method":  "initialize",
		"params": map[string]interface{}{
			"protocolVersion": "2025-03-26",
			"capabilities":    map[string]interface{}{},
			"clientInfo": map[string]string{
				"name":    "streamable-only-test",
				"version": "1.0",
			},
		},
	}
	body, err := json.Marshal(payload)
	if err != nil {
		t.Fatalf("failed to marshal payload: %v", err)
	}

	req, err := http.NewRequest(http.MethodPost, ts.URL+"/mcp", bytes.NewReader(body))
	if err != nil {
		t.Fatalf("failed to build request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")

	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("POST /mcp failed: %v", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /mcp: expected 200, got %d", resp.StatusCode)
	}
	if resp.Header.Get("Mcp-Session-Id") == "" {
		t.Error("POST /mcp: expected an Mcp-Session-Id header from Streamable HTTP")
	}

	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("failed to read body: %v", err)
	}
	text := string(raw)
	if !strings.Contains(text, `"result"`) && !strings.Contains(text, `"jsonrpc"`) {
		t.Errorf("POST /mcp: expected a JSON-RPC answer, got: %s", text)
	}
}

// /health must stop advertising the SSE transport and its endpoints.
func TestHealthDoesNotAnnounceSSE(t *testing.T) {
	ts := streamableOnlyTestServer(t)

	resp, err := http.Get(ts.URL + "/health")
	if err != nil {
		t.Fatalf("GET /health failed: %v", err)
	}
	defer resp.Body.Close()

	var payload struct {
		Transport string            `json:"transport"`
		Endpoints map[string]string `json:"endpoints"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatalf("failed to decode /health: %v", err)
	}

	if payload.Transport != "streamable-http" {
		t.Errorf("transport: expected streamable-http, got %q", payload.Transport)
	}
	if strings.Contains(strings.ToLower(payload.Transport), "sse") {
		t.Errorf("transport must not mention SSE, got %q", payload.Transport)
	}
	for _, gone := range []string{"sse", "message"} {
		if endpoint, ok := payload.Endpoints[gone]; ok {
			t.Errorf("endpoints still advertises %q: %q", gone, endpoint)
		}
	}
	if payload.Endpoints["mcp"] != "/mcp" {
		t.Errorf("endpoints.mcp: expected /mcp, got %q", payload.Endpoints["mcp"])
	}
}

func TestDetailedHealthDoesNotListSSEEndpoints(t *testing.T) {
	ts := streamableOnlyTestServer(t)

	resp, err := http.Get(ts.URL + "/health/detailed")
	if err != nil {
		t.Fatalf("GET /health/detailed failed: %v", err)
	}
	defer resp.Body.Close()

	var payload struct {
		Components struct {
			HTTP struct {
				Endpoints []string `json:"endpoints"`
			} `json:"http"`
		} `json:"components"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatalf("failed to decode /health/detailed: %v", err)
	}

	for _, endpoint := range payload.Components.HTTP.Endpoints {
		if endpoint == "/sse" || endpoint == "/message" {
			t.Errorf("/health/detailed still lists the legacy endpoint %q", endpoint)
		}
	}
	found := false
	for _, endpoint := range payload.Components.HTTP.Endpoints {
		if endpoint == "/mcp" {
			found = true
		}
	}
	if !found {
		t.Error("/health/detailed must still list /mcp")
	}
}

// The root info page is the server's own capability description: no SSE anywhere.
func TestRootDoesNotAdvertiseSSE(t *testing.T) {
	ts := streamableOnlyTestServer(t)

	resp, err := http.Get(ts.URL + "/")
	if err != nil {
		t.Fatalf("GET / failed: %v", err)
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("failed to read body: %v", err)
	}
	body := string(raw)

	if strings.Contains(body, "/sse") || strings.Contains(body, "/message") {
		t.Errorf("GET / still advertises the legacy SSE endpoints: %s", body)
	}
	if strings.Contains(strings.ToUpper(body), "SSE") {
		t.Errorf("GET / still advertises SSE: %s", body)
	}
	if !strings.Contains(body, "Streamable HTTP") {
		t.Errorf("GET / must still advertise Streamable HTTP: %s", body)
	}
}

func TestOpenAPIDoesNotAdvertiseLegacySSE(t *testing.T) {
	ts := streamableOnlyTestServer(t)

	resp, err := http.Get(ts.URL + "/openapi.json")
	if err != nil {
		t.Fatalf("GET /openapi.json failed: %v", err)
	}
	defer resp.Body.Close()

	var spec map[string]interface{}
	if err := json.NewDecoder(resp.Body).Decode(&spec); err != nil {
		t.Fatalf("failed to decode /openapi.json: %v", err)
	}

	paths, _ := spec["paths"].(map[string]interface{})
	if _, ok := paths["/sse"]; ok {
		t.Error("/openapi.json still documents /sse")
	}
	if _, ok := paths["/message"]; ok {
		t.Error("/openapi.json still documents /message")
	}
	if _, ok := paths["/mcp"]; !ok {
		t.Error("/openapi.json must still document /mcp")
	}
}
