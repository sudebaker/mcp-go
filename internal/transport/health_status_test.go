package transport

import (
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/sudebaker/mcp-go/internal/config"
	"github.com/sudebaker/mcp-go/internal/health"
)

// unreachableAddr reserves and closes a local port so the dependency check
// dials an address where nothing is listening.
func unreachableAddr(t *testing.T) string {
	t.Helper()

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("failed to reserve a port: %v", err)
	}
	addr := ln.Addr().String()
	if err := ln.Close(); err != nil {
		t.Fatalf("failed to close the reservation listener: %v", err)
	}
	return addr
}

// healthTestServer builds an MCPServer whose checks target a single dependency.
func healthTestServer(t *testing.T, dep health.DependencyCheck) *MCPServer {
	t.Helper()

	cfg := &config.Config{Tools: []config.ToolConfig{{Name: dep.Tool}}}
	return &MCPServer{
		serverName:    "mcp-orchestrator",
		version:       "test",
		healthChecker: health.NewChecker(cfg, nil, nil, []health.DependencyCheck{dep}),
	}
}

func getHealth(t *testing.T, s *MCPServer) (*httptest.ResponseRecorder, map[string]interface{}) {
	t.Helper()

	req := httptest.NewRequest(http.MethodGet, "/health", nil)
	w := httptest.NewRecorder()
	s.handleHealth(w, req)

	var body map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("invalid /health JSON body %q: %v", w.Body.String(), err)
	}
	return w, body
}

// An unreachable optional dependency must degrade /health without turning it
// into a 503, so the container healthcheck does not fail over a blip.
func TestHandleHealth_NonCriticalDependencyUnreachable(t *testing.T) {
	s := healthTestServer(t, health.DependencyCheck{
		Name:     "searxng",
		URL:      unreachableAddr(t),
		Tool:     "searxng_search",
		Critical: false,
	})

	w, body := getHealth(t, s)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200 for unreachable non-critical dependency, got %d", w.Code)
	}
	if body["status"] != string(health.StatusDegraded) {
		t.Errorf("expected status %q, got %v", health.StatusDegraded, body["status"])
	}
	deps, _ := body["dependencies"].(map[string]interface{})
	if deps["searxng"] != string(health.StatusDegraded) {
		t.Errorf("expected dependencies.searxng=%q, got %v", health.StatusDegraded, deps["searxng"])
	}
}

// A critical dependency failure remains a real 503.
func TestHandleHealth_CriticalDependencyUnreachable(t *testing.T) {
	s := healthTestServer(t, health.DependencyCheck{
		Name:     "critical-dep",
		URL:      unreachableAddr(t),
		Tool:     "searxng_search",
		Critical: true,
	})

	w, body := getHealth(t, s)

	if w.Code != http.StatusServiceUnavailable {
		t.Errorf("expected 503 for unreachable critical dependency, got %d", w.Code)
	}
	if body["status"] != string(health.StatusUnhealthy) {
		t.Errorf("expected status %q, got %v", health.StatusUnhealthy, body["status"])
	}
	deps, _ := body["dependencies"].(map[string]interface{})
	if deps["critical-dep"] != string(health.StatusUnhealthy) {
		t.Errorf("expected dependencies.critical-dep=%q, got %v", health.StatusUnhealthy, deps["critical-dep"])
	}
}
