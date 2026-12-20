package skills

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/mark3labs/mcp-go/mcp"
	"github.com/mark3labs/mcp-go/server"

	"github.com/sudebaker/mcp-go/internal/auth"
)

func TestNativeProtocol(t *testing.T) {
	o, _ := fixture(t)
	c, err := Load(o, []string{"kb_search"})
	if err != nil {
		t.Fatal(err)
	}
	opts := []server.ServerOption{server.WithResourceCapabilities(true, false)}
	opts = append(opts, c.Options()...)
	sdk := server.NewMCPServer("test", "1", opts...)
	c.Register(sdk)
	keyring, err := auth.BuildKeyring(func(k string) (string, bool) {
		m := map[string]string{"MCP_AUTH_MODE": "required", "TEST_A": "synthetic-alice-token-123456", "TEST_B": "synthetic-bob-token-123456"}
		v, ok := m[k]
		return v, ok
	}, []auth.Entry{{UserID: "alice", KeyEnv: "TEST_A"}, {UserID: "bob", KeyEnv: "TEST_B"}})
	if err != nil {
		t.Fatal(err)
	}
	h := auth.KeyringAuth(keyring, server.NewStreamableHTTPServer(sdk, server.WithDisableStreaming(true)))
	rpc := func(method string, params map[string]any, token, header string, modern bool) (int, map[string]any) {
		t.Helper()
		if params == nil {
			params = map[string]any{}
		}
		if modern {
			params["_meta"] = map[string]any{"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientInfo": map[string]string{"name": "test", "version": "1"}, "io.modelcontextprotocol/clientCapabilities": map[string]any{"extensions": map[string]any{ExtensionID: map[string]any{}}}}
		}
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
		req := httptest.NewRequest(http.MethodPost, "http://localhost/mcp", bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		if modern {
			req.Header.Set("MCP-Protocol-Version", "2026-07-28")
			req.Header.Set("Mcp-Method", header)
			if method == "resources/read" {
				req.Header.Set("Mcp-Name", params["uri"].(string))
			}
		}
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		var out map[string]any
		_ = json.Unmarshal(rec.Body.Bytes(), &out)
		return rec.Code, out
	}
	a := "synthetic-alice-token-123456"
	b := "synthetic-bob-token-123456"
	result := func(response map[string]any) map[string]any {
		t.Helper()
		r, ok := response["result"].(map[string]any)
		if !ok {
			t.Fatalf("RPC result missing: %v", response)
		}
		return r
	}
	_, resp := rpc("server/discover", nil, a, "server/discover", true)
	r := result(resp)
	caps := r["capabilities"].(map[string]any)
	if caps["extensions"].(map[string]any)[ExtensionID] == nil {
		t.Fatal(r)
	}
	_, resp = rpc("skills/list", nil, a, "skills/list", true)
	r = result(resp)
	if r["resultType"] != "complete" || r["cacheScope"] != "private" || r["ttlMs"] != float64(0) || r["_meta"] == nil {
		t.Fatal(r)
	}
	cursor := r["nextCursor"].(string)
	entry := r["skills"].([]any)[0].(map[string]any)
	_, resp = rpc("skills/get", map[string]any{"uri": entry["uri"]}, a, "skills/get", true)
	got, _ := json.Marshal(result(resp)["skill"])
	want, _ := json.Marshal(entry)
	if !bytes.Equal(got, want) {
		t.Fatal("get != list")
	}
	_, resp = rpc("skills/list", map[string]any{"cursor": cursor}, b, "skills/list", true)
	if resp["error"].(map[string]any)["code"] != float64(-32602) {
		t.Fatal(resp)
	}
	_, resp = rpc("resources/read", map[string]any{"uri": "skill://alpha/references/notes.md"}, a, "resources/read", true)
	r = result(resp)
	if r["contents"].([]any)[0].(map[string]any)["text"] != "line\r\nEspaña\n" || r["cacheScope"] != "private" || r["ttlMs"] != float64(0) {
		t.Fatal(r)
	}
	_, resp = rpc("skills/get", map[string]any{"uri": "skill://alpha/../beta/SKILL.md"}, a, "skills/get", true)
	if resp["error"].(map[string]any)["code"] != float64(-32602) {
		t.Fatal(resp)
	}
	_, resp = rpc("skills/list", nil, a, "ping", true)
	if resp["error"] == nil {
		t.Fatal("header mismatch accepted")
	}
	status, _ := rpc("skills/list", nil, "", "skills/list", true)
	if status != 401 {
		t.Fatal(status)
	}
	_, resp = rpc("initialize", map[string]any{"protocolVersion": "2025-11-25", "capabilities": map[string]any{}, "clientInfo": map[string]string{"name": "legacy", "version": "1"}}, a, "", false)
	legacyCaps := result(resp)["capabilities"].(map[string]any)
	if ext, ok := legacyCaps["extensions"].(map[string]any); ok && ext[ExtensionID] != nil {
		t.Fatal("legacy advertised skills")
	}
	// Legacy discovery must not mutate modern capabilities.
	_, resp = rpc("server/discover", nil, a, "server/discover", true)
	if result(resp)["capabilities"].(map[string]any)["extensions"].(map[string]any)[ExtensionID] == nil {
		t.Fatal("modern capability lost")
	}
}

func TestExtensionRegistrationRejectsReservedMethods(t *testing.T) {
	defer func() {
		if recover() == nil {
			t.Fatal("core method registration did not fail")
		}
	}()
	server.NewMCPServer("test", "1", server.WithExtensionMethods(map[mcp.MCPMethod]server.ExtensionHandler{
		mcp.MethodPing: func(_ context.Context, _ json.RawMessage) (any, error) { return nil, nil },
	}))
}

func TestDisabledCatalogDoesNotAdvertise(t *testing.T) {
	var disabled *Catalog
	sdk := server.NewMCPServer("test", "1", disabled.Options()...)
	disabled.Register(sdk)
	req := json.RawMessage(`{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}`)
	body, _ := json.Marshal(sdk.HandleMessage(context.Background(), req))
	if bytes.Contains(body, []byte(ExtensionID)) || !bytes.Contains(body, []byte(`"result"`)) {
		t.Fatalf("invalid disabled discovery: %s", body)
	}
	req = json.RawMessage(`{"jsonrpc":"2.0","id":1,"method":"skills/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}`)
	body, _ = json.Marshal(sdk.HandleMessage(context.Background(), req))
	if !bytes.Contains(body, []byte(`"code":-32601`)) {
		t.Fatalf("disabled method: %s", body)
	}
}
