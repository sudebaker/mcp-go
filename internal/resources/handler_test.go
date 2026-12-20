package resources

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"

	"github.com/mark3labs/mcp-go/mcp"
	"github.com/mark3labs/mcp-go/server"
	"github.com/sudebaker/mcp-go/internal/session"
)

func TestResourceHandler_ReadHandler_Text(t *testing.T) {
	store := session.New()
	store.Set("sess1", "user-abc")
	mgr := NewResourceManager(newFakeStorage(), store)
	mcpServer := server.NewMCPServer("test", "1.0.0")
	handler := NewResourceHandler(mgr, mcpServer)

	res, err := mgr.PutForUser(context.Background(), "sess1", "notes.txt", strings.NewReader("hello world"), 11, "text/plain")
	if err != nil {
		t.Fatal(err)
	}

	ctx := mcpServer.WithContext(context.Background(), newTestSession("sess1"))
	contents, err := handler.ReadHandler(ctx, mcp.ReadResourceRequest{
		Params: mcp.ReadResourceParams{URI: res.URI},
	})
	if err != nil {
		t.Fatal(err)
	}

	if len(contents) != 1 {
		t.Fatalf("expected 1 content, got %d", len(contents))
	}

	tc, ok := contents[0].(mcp.TextResourceContents)
	if !ok {
		t.Fatalf("expected TextResourceContents, got %T", contents[0])
	}
	if tc.Text != "hello world" {
		t.Fatalf("expected 'hello world', got %q", tc.Text)
	}
	if tc.MIMEType != "text/plain" {
		t.Fatalf("expected text/plain, got %q", tc.MIMEType)
	}
}

func TestResourceHandler_ReadHandler_JSON(t *testing.T) {
	store := session.New()
	store.Set("sess1", "user-abc")
	mgr := NewResourceManager(newFakeStorage(), store)
	mcpServer := server.NewMCPServer("test", "1.0.0")
	handler := NewResourceHandler(mgr, mcpServer)

	res, err := mgr.PutForUser(context.Background(), "sess1", "data.json", strings.NewReader(`{"key":"value"}`), 15, "application/json")
	if err != nil {
		t.Fatal(err)
	}

	ctx := mcpServer.WithContext(context.Background(), newTestSession("sess1"))
	contents, err := handler.ReadHandler(ctx, mcp.ReadResourceRequest{
		Params: mcp.ReadResourceParams{URI: res.URI},
	})
	if err != nil {
		t.Fatal(err)
	}

	tc, ok := contents[0].(mcp.TextResourceContents)
	if !ok {
		t.Fatalf("expected TextResourceContents for JSON, got %T", contents[0])
	}
	if tc.Text != `{"key":"value"}` {
		t.Fatalf("unexpected text: %q", tc.Text)
	}
}

func TestResourceHandler_ReadHandler_Binary(t *testing.T) {
	store := session.New()
	store.Set("sess1", "user-abc")
	mgr := NewResourceManager(newFakeStorage(), store)
	mcpServer := server.NewMCPServer("test", "1.0.0")
	handler := NewResourceHandler(mgr, mcpServer)

	binaryData := []byte{0x89, 0x50, 0x4E, 0x47}
	res, err := mgr.PutForUser(context.Background(), "sess1", "image.png", strings.NewReader(string(binaryData)), 4, "image/png")
	if err != nil {
		t.Fatal(err)
	}

	ctx := mcpServer.WithContext(context.Background(), newTestSession("sess1"))
	contents, err := handler.ReadHandler(ctx, mcp.ReadResourceRequest{
		Params: mcp.ReadResourceParams{URI: res.URI},
	})
	if err != nil {
		t.Fatal(err)
	}

	bc, ok := contents[0].(mcp.BlobResourceContents)
	if !ok {
		t.Fatalf("expected BlobResourceContents for image/png, got %T", contents[0])
	}
	decoded, err := base64.StdEncoding.DecodeString(bc.Blob)
	if err != nil {
		t.Fatal(err)
	}
	if string(decoded) != string(binaryData) {
		t.Fatalf("binary data mismatch")
	}
}

func TestResourceHandler_RegisterForSession(t *testing.T) {
	store := session.New()
	store.Set("sess1", "user-abc")
	storage := newFakeStorage()
	storage.Put(context.Background(), "users", "user-abc/a.txt", strings.NewReader("a"), 1, "text/plain")
	storage.Put(context.Background(), "users", "user-abc/b.txt", strings.NewReader("b"), 1, "text/plain")

	mgr := NewResourceManager(storage, store)
	mcpServer := server.NewMCPServer("test", "1.0.0")
	handler := NewResourceHandler(mgr, mcpServer)

	// Register resources for the session
	sess := newTestSession("sess1")
	ctx := mcpServer.WithContext(context.Background(), sess)
	resources, err := handler.RegisterForSession(ctx, "sess1")
	if err != nil {
		t.Fatal(err)
	}

	if len(resources) != 2 {
		t.Fatalf("expected 2 resources, got %d", len(resources))
	}

	// Now read one of them via the read handler
	contents, err := handler.ReadHandler(ctx, mcp.ReadResourceRequest{
		Params: mcp.ReadResourceParams{URI: resources[0].URI},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(contents) != 1 {
		t.Fatalf("expected 1 content, got %d", len(contents))
	}
}

// testSession implements server.ClientSession for testing.
type testSession struct {
	id        string
	ch        chan mcp.JSONRPCNotification
	resources map[string]server.ServerResource
}

func newTestSession(id string) *testSession {
	return &testSession{id: id, ch: make(chan mcp.JSONRPCNotification, 10)}
}

func (s *testSession) SessionID() string                                   { return s.id }
func (s *testSession) Initialize()                                         {}
func (s *testSession) Initialized() bool                                   { return true }
func (s *testSession) NotificationChannel() chan<- mcp.JSONRPCNotification { return s.ch }
func (s *testSession) Close() error                                        { return nil }

func (s *testSession) GetSessionResources() map[string]server.ServerResource { return s.resources }
func (s *testSession) SetSessionResources(resources map[string]server.ServerResource) {
	s.resources = resources
}

func TestRegisterForSessionPreservesGlobalAndOtherUsers(t *testing.T) {
	store := session.New()
	mgr := NewResourceManager(newFakeStorage(), store)
	sdk := server.NewMCPServer("test", "1.0", server.WithResourceCapabilities(false, false))
	handler := NewResourceHandler(mgr, sdk)
	const staticURI = "skill://test/example/SKILL.md"
	sdk.AddResource(mcp.Resource{URI: staticURI, Name: "static"}, func(_ context.Context, req mcp.ReadResourceRequest) ([]mcp.ResourceContents, error) {
		return []mcp.ResourceContents{mcp.TextResourceContents{URI: req.Params.URI, Text: "static"}}, nil
	})
	handler.RegisterHandler()
	alice, bob := newTestSession("a"), newTestSession("b")
	ctxA, ctxB := sdk.WithContext(context.Background(), alice), sdk.WithContext(context.Background(), bob)
	store.Set("a", "alice")
	store.Set("b", "bob")
	_, err := mgr.PutForUser(ctxA, "a", "alice.txt", strings.NewReader("a"), 1, "text/plain")
	if err != nil {
		t.Fatal(err)
	}
	_, err = mgr.PutForUser(ctxB, "b", "bob.txt", strings.NewReader("b"), 1, "text/plain")
	if err != nil {
		t.Fatal(err)
	}
	a, err := handler.RegisterForSession(ctxA, "a")
	if err != nil || len(a) != 1 {
		t.Fatalf("alice registry: %v, %v", a, err)
	}
	b, err := handler.RegisterForSession(ctxB, "b")
	if err != nil || len(b) != 1 {
		t.Fatalf("bob registry: %v, %v", b, err)
	}
	// Call the actual SDK dispatcher, not a reconstruction of its merge logic.
	assert := func(ctx context.Context, own, other string) {
		t.Helper()
		response := sdk.HandleMessage(ctx, json.RawMessage(`{"jsonrpc":"2.0","id":1,"method":"resources/list","params":{}}`))
		body, _ := json.Marshal(response)
		if !strings.Contains(string(body), own) || !strings.Contains(string(body), staticURI) || strings.Contains(string(body), other) {
			t.Fatalf("bad list: %s", body)
		}
		response = sdk.HandleMessage(ctx, json.RawMessage(`{"jsonrpc":"2.0","id":2,"method":"resources/read","params":{"uri":"`+other+`"}}`))
		body, _ = json.Marshal(response)
		if !strings.Contains(string(body), `"error"`) {
			t.Fatalf("foreign read accepted: %s", body)
		}
	}
	assert(ctxA, a[0].URI, b[0].URI)
	assert(ctxB, b[0].URI, a[0].URI)
	if _, err := handler.RegisterForSession(ctxA, "b"); err == nil {
		t.Fatal("mismatched context accepted")
	}
}
