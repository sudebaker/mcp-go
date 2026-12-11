package tests

import (
	"context"
	"testing"
	"time"

	mcplib "github.com/mark3labs/mcp-go/mcp"
	"github.com/stretchr/testify/require"

	"github.com/sudebaker/mcp-go/internal/config"
	"github.com/sudebaker/mcp-go/internal/executor"
)

// End to end inside the server: a tool writes a resource with a base64 blob on
// stdout, the executor's real subprocess path parses it and the conversion
// produces mcp.BlobResourceContents. This is the chain that was broken in two
// places - ResourceContent had no Blob field, so encoding/json dropped the
// payload, and the handler could only emit TextResourceContents.
func TestAResourceWithABlobSurvivesTheWholeServerPath(t *testing.T) {
	// No request_id on purpose: the executor stamps its own, and repeating a
	// fixed one only makes the run log a mismatch warning. The URI carries a
	// server path on purpose: the server must hand the client the base name.
	payload := `{"success":true,"content":[{"type":"resource","resource":{"uri":"file:///data/reports/reporte.pdf","mimeType":"application/pdf","blob":"JVBERi0xLjcgZnJvbSBhIHRvb2w="}}]}`

	cfg := &config.Config{
		Execution: config.ExecutionConfig{
			DefaultTimeout: 10 * time.Second,
			WorkingDir:     t.TempDir(),
			// A zero semaphore blocks forever: the executor takes a slot before
			// running anything.
			MaxConcurrency: 2,
		},
		Tools: []config.ToolConfig{
			{
				Name:        "fake_pdf_tool",
				Description: "Emits a resource whose payload is a base64 blob",
				Command:     "printf",
				Args:        []string{"%s", payload},
				Timeout:     5 * time.Second,
			},
		},
	}
	exec := executor.New(cfg)

	result, err := exec.Execute(context.Background(), "fake_pdf_tool", map[string]interface{}{})
	require.NoError(t, err)
	require.True(t, result.Success)
	require.Len(t, result.Content, 1)

	require.NotNil(t, result.Content[0].Resource, "the blob was dropped on the way in")
	require.Equal(t, "JVBERi0xLjcgZnJvbSBhIHRvb2w=", result.Content[0].Resource.Blob)

	content, err := result.Content[0].ToMCPContent()
	require.NoError(t, err)
	require.NotNil(t, content)

	embedded, isEmbedded := content.(mcplib.EmbeddedResource)
	require.True(t, isEmbedded, "got %T", content)
	blob, isBlob := embedded.Resource.(mcplib.BlobResourceContents)
	require.True(t, isBlob, "a base64 resource must reach the client as a blob, got %T", embedded.Resource)
	require.Equal(t, "JVBERi0xLjcgZnJvbSBhIHRvb2w=", blob.Blob)
	require.Equal(t, "application/pdf", blob.MIMEType)
	require.Equal(t, "reporte.pdf", blob.URI, "a server path must never reach the client")
}
