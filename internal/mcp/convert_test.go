package mcp

import (
	"encoding/base64"
	"errors"
	"strings"
	"testing"

	mcplib "github.com/mark3labs/mcp-go/mcp"
)

// A generated PDF travels from the Python tool as a base64 blob. Before the Blob
// field existed encoding/json dropped the payload, and the server could only
// build a TextResourceContents, so the client received a resource with no file
// behind it. These cases pin every shape a tool can return, plus the limits the
// server enforces on what a tool sends.

func blobItem(uri, mimeType, payload string) ContentItem {
	return ContentItem{
		Type: "resource",
		Resource: &ResourceContent{
			URI:      uri,
			MIMEType: mimeType,
			Blob:     payload,
		},
	}
}

func TestToMCPContentKeepsABinaryResourceAsBlob(t *testing.T) {
	pdf := []byte("%PDF-1.7\n\x00\x01binary\xff")
	encoded := base64.StdEncoding.EncodeToString(pdf)

	content, err := blobItem("reporte.pdf", "application/pdf", encoded).ToMCPContent()
	if err != nil {
		t.Fatalf("a resource with a blob must be representable: %v", err)
	}

	embedded, isEmbedded := content.(mcplib.EmbeddedResource)
	if !isEmbedded {
		t.Fatalf("expected EmbeddedResource, got %T", content)
	}
	blob, isBlob := embedded.Resource.(mcplib.BlobResourceContents)
	if !isBlob {
		t.Fatalf("expected BlobResourceContents for a PDF, got %T", embedded.Resource)
	}
	if blob.Blob != encoded {
		t.Errorf("the base64 payload changed: got %q, want %q", blob.Blob, encoded)
	}
	if blob.MIMEType != "application/pdf" {
		t.Errorf("mimeType = %q", blob.MIMEType)
	}
	decoded, decodeErr := base64.StdEncoding.DecodeString(blob.Blob)
	if decodeErr != nil {
		t.Fatalf("the blob is not valid base64: %v", decodeErr)
	}
	if string(decoded) != string(pdf) {
		t.Error("the decoded bytes do not round-trip")
	}
}

func TestToMCPContentKeepsATextResourceAsText(t *testing.T) {
	content, err := ContentItem{
		Type: "resource",
		Resource: &ResourceContent{
			URI:      "diagram.canvas",
			MIMEType: "text/plain",
			Text:     "graph TD; A-->B;",
		},
	}.ToMCPContent()
	if err != nil {
		t.Fatalf("a resource with text must be representable: %v", err)
	}

	embedded, isEmbedded := content.(mcplib.EmbeddedResource)
	if !isEmbedded {
		t.Fatalf("expected EmbeddedResource, got %T", content)
	}
	text, isText := embedded.Resource.(mcplib.TextResourceContents)
	if !isText {
		t.Fatalf("expected TextResourceContents for a canvas, got %T", embedded.Resource)
	}
	if text.Text != "graph TD; A-->B;" {
		t.Errorf("text = %q", text.Text)
	}
}

func TestToMCPContentPrefersTheBlobWhenBothArePresent(t *testing.T) {
	content, err := ContentItem{
		Type: "resource",
		Resource: &ResourceContent{
			URI:      "x.pdf",
			MIMEType: "application/pdf",
			Text:     "a preview that must not be sent as the file",
			Blob:     "JVBERi0=",
		},
	}.ToMCPContent()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	embedded := content.(mcplib.EmbeddedResource)
	if _, isBlob := embedded.Resource.(mcplib.BlobResourceContents); !isBlob {
		t.Fatalf("the blob must win over the preview text, got %T", embedded.Resource)
	}
}

func TestToMCPContentStillHandlesImagesAndText(t *testing.T) {
	content, err := ContentItem{
		Type:     "image",
		Data:     "iVBORw0KGgo=",
		MIMEType: "image/png",
	}.ToMCPContent()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	image, isImage := content.(mcplib.ImageContent)
	if !isImage || image.Data != "iVBORw0KGgo=" || image.MIMEType != "image/png" {
		t.Fatalf("image lost its payload: %+v", content)
	}

	plain, err := ContentItem{Type: "text", Text: "hola"}.ToMCPContent()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if text, isText := plain.(mcplib.TextContent); !isText || text.Text != "hola" {
		t.Fatalf("text content lost its payload: %+v", plain)
	}
}

func TestToMCPContentSkipsWhatCannotBeRepresented(t *testing.T) {
	cases := map[string]ContentItem{
		"no resource field": {Type: "resource"},
		"no payload": {Type: "resource", Resource: &ResourceContent{
			URI: "empty.pdf", MIMEType: "application/pdf",
		}},
		"unknown type":         {Type: "video", Data: "x"},
		"blob not base64":      blobItem("x.pdf", "application/pdf", "esto no es base64!!"),
		"mime not in the list": blobItem("x.bin", "application/octet-stream", "JVBERi0="),
	}

	for name, item := range cases {
		content, err := item.ToMCPContent()
		if err != nil {
			t.Errorf("%s: expected a skip, got error %v", name, err)
		}
		if content != nil {
			t.Errorf("%s: expected the item to be skipped, got %T", name, content)
		}
	}
}

func TestToMCPContentRejectsABlobOverTheServerLimit(t *testing.T) {
	huge := strings.Repeat("A", MaxResourceBlobBytes+4)

	content, err := blobItem("huge.pdf", "application/pdf", huge).ToMCPContent()

	if content != nil {
		t.Fatalf("an oversized blob must not be forwarded, got %T", content)
	}
	var tooLarge ResourceTooLargeError
	if !errors.As(err, &tooLarge) {
		t.Fatalf("expected ResourceTooLargeError, got %T (%v)", err, err)
	}
	if tooLarge.Got != len(huge) || tooLarge.Max != MaxResourceBlobBytes {
		t.Errorf("the error does not report the sizes: %+v", tooLarge)
	}
	if !strings.Contains(err.Error(), "server limit") {
		t.Errorf("the message must say what limit was hit: %v", err)
	}
}

func TestToMCPContentReducesAPathToItsBaseName(t *testing.T) {
	content, err := blobItem("/data/reports/reporte.pdf", "application/pdf", "JVBERi0=").ToMCPContent()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	embedded := content.(mcplib.EmbeddedResource)
	blob := embedded.Resource.(mcplib.BlobResourceContents)
	if blob.URI != "reporte.pdf" {
		t.Errorf("uri = %q, want the base name", blob.URI)
	}

	// A traversal attempt must not survive either.
	traversal, err := blobItem("../../etc/passwd", "application/pdf", "JVBERi0=").ToMCPContent()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	traversalBlob := traversal.(mcplib.EmbeddedResource).Resource.(mcplib.BlobResourceContents)
	if traversalBlob.URI != "passwd" {
		t.Errorf("uri = %q, want the base name only", traversalBlob.URI)
	}
}

func TestToMCPContentAcceptsAMIMEWithParameters(t *testing.T) {
	content, err := blobItem("x.pdf", "Application/PDF; charset=binary", "JVBERi0=").ToMCPContent()
	if err != nil || content == nil {
		t.Fatalf("a well-known type with parameters must pass: %v", err)
	}
}

// ---------------------------------------------------------------------------
// The whole answer: an empty success is not a success
// ---------------------------------------------------------------------------

func TestCallToolResultFailsWhenNothingUsableSurvives(t *testing.T) {
	result, err := CallToolResult([]ContentItem{
		{Type: "video", Data: "x"},
		{Type: "resource", Resource: &ResourceContent{URI: "empty.pdf"}},
		blobItem("x.pdf", "application/pdf", "no es base64"),
	})

	if err != nil {
		t.Fatalf("a rejected content must be answered, not raised: %v", err)
	}
	if !result.IsError {
		t.Fatal("an answer with no content items must be a tool error, not a success")
	}
	text := result.Content[0].(mcplib.TextContent).Text
	if !strings.Contains(text, "no content the client can use") {
		t.Errorf("the error must say what happened: %q", text)
	}
}

func TestCallToolResultFailsForAnEmptyItemList(t *testing.T) {
	result, err := CallToolResult(nil)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !result.IsError {
		t.Fatal("a tool that returned nothing must not look like a success")
	}
}

func TestCallToolResultFailsWhenTheBlobIsTooLarge(t *testing.T) {
	result, err := CallToolResult([]ContentItem{
		blobItem("huge.pdf", "application/pdf", strings.Repeat("A", MaxResourceBlobBytes+4)),
	})

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !result.IsError {
		t.Fatal("an oversized payload must fail the call, not answer success")
	}
	if !strings.Contains(result.Content[0].(mcplib.TextContent).Text, "server limit") {
		t.Error("the error must name the limit")
	}
}

func TestCallToolResultKeepsWhatSurvivesAlongsideADroppedItem(t *testing.T) {
	result, err := CallToolResult([]ContentItem{
		{Type: "text", Text: "Report generated: reporte.pdf"},
		{Type: "video", Data: "x"},
		blobItem("reporte.pdf", "application/pdf", "JVBERi0="),
	})

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result.IsError {
		t.Fatal("one dropped item must not fail a call that carries a file")
	}
	if len(result.Content) != 2 {
		t.Fatalf("expected the text and the resource, got %d items", len(result.Content))
	}
}
