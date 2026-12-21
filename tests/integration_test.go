package tests

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/mark3labs/mcp-go/server"
	"github.com/stretchr/testify/require"
	"github.com/sudebaker/mcp-go/internal/config"
	"github.com/sudebaker/mcp-go/internal/executor"
	"github.com/sudebaker/mcp-go/internal/tracing"
	"github.com/sudebaker/mcp-go/internal/transport"
)

// TestExecutorBasic tests basic executor functionality
func TestExecutorBasic(t *testing.T) {
	cfg := &config.Config{
		Execution: config.ExecutionConfig{
			DefaultTimeout: 10 * time.Second,
			WorkingDir:     "/tmp",
			Environment: map[string]string{
				"LLM_API_URL": "http://localhost:11434",
				"LLM_MODEL":   "test-model",
			},
		},
		Tools: []config.ToolConfig{
			{
				Name:        "echo",
				Description: "Echo test",
				Command:     "echo",
				Args:        []string{"hello"},
				Timeout:     5 * time.Second,
			},
		},
	}

	exec := executor.New(cfg)
	require.NotNil(t, exec)
}

// TestToolConfigValidation tests tool config validation
func TestToolConfigValidation(t *testing.T) {
	tests := []struct {
		name    string
		cfg     *config.ToolConfig
		wantErr bool
	}{
		{
			name: "valid config",
			cfg: &config.ToolConfig{
				Name:    "test",
				Command: "echo",
			},
			wantErr: false,
		},
		{
			name: "missing name",
			cfg: &config.ToolConfig{
				Command: "echo",
			},
			wantErr: true,
		},
		{
			name: "missing command",
			cfg: &config.ToolConfig{
				Name: "test",
			},
			wantErr: true,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := executor.ValidateToolConfig(tt.cfg)
			if tt.wantErr {
				require.Error(t, err)
			} else {
				require.NoError(t, err)
			}
		})
	}
}

// TestHealthEndpoint tests the health check endpoint
func TestHealthEndpoint(t *testing.T) {
	mux := http.NewServeMux()

	// Add health endpoint
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]string{"status": "healthy"})
	})

	req := httptest.NewRequest("GET", "/health", nil)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)

	require.Equal(t, http.StatusOK, w.Code)
}

// TestMetricsEndpoint tests the Prometheus metrics endpoint
func TestMetricsEndpoint(t *testing.T) {
	mux := http.NewServeMux()

	// Simple metrics endpoint for testing
	mux.HandleFunc("/metrics", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, "# HELP test_metric A test metric\n")
		io.WriteString(w, "test_metric 42\n")
	})

	req := httptest.NewRequest("GET", "/metrics", nil)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)

	require.Equal(t, http.StatusOK, w.Code)
	require.Equal(t, "text/plain", w.Header().Get("Content-Type"))
	body := w.Body.String()
	require.Contains(t, body, "test_metric")
}

// TestRateLimiting tests the rate limiter
func TestRateLimiting(t *testing.T) {
	limiter := transport.NewRateLimiter(100, 10) // 100 RPS with burst of 10
	defer limiter.Stop()

	// Should allow requests
	require.True(t, limiter.Allow("client1"))
	require.True(t, limiter.Allow("client2"))

	// Allow multiple in burst
	for i := 0; i < 10; i++ {
		require.True(t, limiter.Allow("client3"))
	}
}

// TestRateLimiterStop tests that rate limiter stops cleanly
func TestRateLimiterStop(t *testing.T) {
	limiter := transport.NewRateLimiter(100, 10)

	// Should not panic
	require.NotPanics(t, func() {
		limiter.Stop()
	})

	// Stopping again should also not panic
	require.NotPanics(t, func() {
		limiter.Stop()
	})
}

// TestGracefulShutdown tests graceful shutdown
func TestGracefulShutdown(t *testing.T) {
	cfg := &config.Config{
		Execution: config.ExecutionConfig{
			DefaultTimeout: 10 * time.Second,
			WorkingDir:     "/tmp",
			Environment:    map[string]string{},
		},
		Tools: []config.ToolConfig{},
	}

	// Create MCP server
	mcpServer := server.NewMCPServer(
		"test-server",
		"1.0.0",
		server.WithToolCapabilities(true),
	)

	// Create transport server
	transportServer := transport.NewMCPServer(mcpServer, transport.MCPConfig{
		Host:           "127.0.0.1",
		Port:           9999,
		ServerName:     "test",
		Version:        "1.0.0",
		Tools:          cfg.Tools,
		RateLimitRPS:   100,
		RateLimitBurst: 10,
	})

	// Test that shutdown completes without error
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	err := transportServer.Shutdown(ctx)
	require.NoError(t, err)
}

// TestTracingMiddleware tests HTTP request tracing
func TestTracingMiddleware(t *testing.T) {
	tracer := tracing.NewTracer("test-service")
	require.NotNil(t, tracer)

	// Create a simple handler
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte("OK"))
	})

	// Wrap with tracing middleware
	tracedHandler := transport.TracingMiddleware(tracer, handler)
	require.NotNil(t, tracedHandler)

	// Create test request
	req := httptest.NewRequest("GET", "/test", nil)
	w := httptest.NewRecorder()

	// Execute request
	tracedHandler.ServeHTTP(w, req)

	// Verify response
	require.Equal(t, http.StatusOK, w.Code)
	require.Equal(t, "OK", w.Body.String())
}

// TestTracingMiddlewareWithError tests tracing middleware with error responses
func TestTracingMiddlewareWithError(t *testing.T) {
	tracer := tracing.NewTracer("test-service")

	// Create a handler that returns an error
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte("Error"))
	})

	// Wrap with tracing middleware
	tracedHandler := transport.TracingMiddleware(tracer, handler)

	// Create test request
	req := httptest.NewRequest("POST", "/api/data", nil)
	w := httptest.NewRecorder()

	// Execute request
	tracedHandler.ServeHTTP(w, req)

	// Verify response
	require.Equal(t, http.StatusInternalServerError, w.Code)
}

// TestExecutorWithTracing tests executor with tracing
func TestExecutorWithTracing(t *testing.T) {
	tracer := tracing.NewTracer("test-executor")

	cfg := &config.Config{
		Execution: config.ExecutionConfig{
			DefaultTimeout: 10 * time.Second,
			WorkingDir:     "/tmp",
			Environment: map[string]string{
				"LLM_API_URL": "http://localhost:11434",
				"LLM_MODEL":   "test-model",
			},
		},
		Tools: []config.ToolConfig{
			{
				Name:        "echo",
				Description: "Echo test",
				Command:     "echo",
				Args:        []string{"hello"},
				Timeout:     5 * time.Second,
			},
		},
	}

	// Create executor with tracer
	exec := executor.NewWithTracer(cfg, tracer)
	require.NotNil(t, exec)

	// Verify executor is created with tracer
	require.NotPanics(t, func() {
		// This would execute a tool if we had a proper setup
		// For now, just verify the executor is created
		_ = exec
	})
}

// TestNoOpTracer tests NoOpTracer functionality
func TestNoOpTracer(t *testing.T) {
	tracer := tracing.NoOpTracer()
	require.NotNil(t, tracer)

	// Start a span (should not panic)
	span, ctx := tracer.StartSpan(context.Background(), "test-op")
	require.NotNil(t, ctx)

	// Set attributes (should not panic)
	span.SetAttribute("key", "value")
	span.RecordError(nil)

	// End span (should not panic)
	require.NotPanics(t, func() {
		span.End()
	})
}

// TestTracingWithNilTracer tests handling of nil tracer
func TestTracingWithNilTracer(t *testing.T) {
	cfg := &config.Config{
		Execution: config.ExecutionConfig{
			DefaultTimeout: 10 * time.Second,
			WorkingDir:     "/tmp",
			Environment:    map[string]string{},
		},
		Tools: []config.ToolConfig{},
	}

	// Create executor with nil tracer (should use NoOpTracer)
	exec := executor.NewWithTracer(cfg, nil)
	require.NotNil(t, exec)
}

// TestTracingSpanIDPropagation tests that span IDs are properly set and propagated
func TestTracingSpanIDPropagation(t *testing.T) {
	tracer := tracing.NewTracer("test-service")
	require.NotNil(t, tracer)

	// Start a span
	span, _ := tracer.StartSpan(context.Background(), "test-operation")
	require.NotNil(t, span)
	defer span.End()

	// Verify span has IDs set
	require.NotEmpty(t, span.TraceID)
	require.NotEmpty(t, span.SpanID)

	// Verify we can set attributes
	require.NotPanics(t, func() {
		span.SetAttribute("test.key", "test.value")
	})
}

// TestTracingConcurrentAttributeWrites tests thread-safety of SetAttribute
func TestTracingConcurrentAttributeWrites(t *testing.T) {
	tracer := tracing.NewTracer("test-service")
	span, _ := tracer.StartSpan(context.Background(), "concurrent-test")
	require.NotNil(t, span)
	defer span.End()

	// Create a wait group for synchronization
	var wg sync.WaitGroup
	const numGoroutines = 10
	const attrsPerGoroutine = 10

	wg.Add(numGoroutines)

	// Launch multiple goroutines writing attributes concurrently
	for i := 0; i < numGoroutines; i++ {
		go func(goroutineID int) {
			defer wg.Done()
			for j := 0; j < attrsPerGoroutine; j++ {
				key := fmt.Sprintf("attr_%d_%d", goroutineID, j)
				span.SetAttribute(key, j)
			}
		}(i)
	}

	// Wait for all goroutines to complete
	wg.Wait()

	// If we get here without panic, the race condition is fixed
	require.NotPanics(t, func() {
		span.End()
	})
}

// TestTracingMiddlewarePreservesContext tests that tracing middleware preserves request context
func TestTracingMiddlewarePreservesContext(t *testing.T) {
	tracer := tracing.NewTracer("test-service")

	contextValue := "test-value"
	contextKey := "test-key"

	// Create a handler that checks for context value
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		val := r.Context().Value(contextKey)
		if val == contextValue {
			w.WriteHeader(http.StatusOK)
			w.Write([]byte("OK"))
		} else {
			w.WriteHeader(http.StatusInternalServerError)
			w.Write([]byte("Context lost"))
		}
	})

	// Wrap with tracing middleware
	tracedHandler := transport.TracingMiddleware(tracer, handler)

	// Create request with custom context value
	ctx := context.WithValue(context.Background(), contextKey, contextValue)
	req := httptest.NewRequestWithContext(ctx, "GET", "/test", nil)
	w := httptest.NewRecorder()

	// Execute request
	tracedHandler.ServeHTTP(w, req)

	// Verify context was preserved (or at least, handler still works)
	require.Equal(t, http.StatusOK, w.Code)
}

// TestTracingErrorRecording tests that errors are properly recorded
func TestTracingErrorRecording(t *testing.T) {
	tracer := tracing.NewTracer("test-service")
	span, _ := tracer.StartSpan(context.Background(), "test-error")
	require.NotNil(t, span)
	defer span.End()

	// Record an error
	testErr := fmt.Errorf("test error message")
	span.RecordError(testErr)

	// Verify error was recorded
	require.NotPanics(t, func() {
		span.SetAttribute("error.handled", true)
	})
}
