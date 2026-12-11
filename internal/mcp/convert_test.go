package mcp

import (
	"encoding/base64"
	"testing"

	mcplib "github.com/mark3labs/mcp-go/mcp"
)

// A generated PDF travels from the Python tool as a base64 blob. Before the Blob
// field existed encoding/json dropped the payload, and the server could only
// build a TextResourceContents, so the client received a resource with no file
// behind it. These cases pin every shape a tool can return.

func TestToMCPContentKeepsABinaryResourceAsBlob(t *testing.T) {
	pdf := []byte("%PDF-1.7\n\x00\x01binary\xff")
	encoded := base64.StdEncoding.EncodeToString(pdf)

	content, ok := ContentItem{
		Type: "resource",
		Resource: &ResourceContent{
			URI:      "file:///data/reports/reporte.pdf",
			MIMEType: "application/pdf",
			Blob:     encoded,
		},
	}.ToMCPContent()

	if !ok {
		t.Fatal("a resource with a blob must be representable")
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
	if blob.URI != "file:///data/reports/reporte.pdf" {
		t.Errorf("uri = %q", blob.URI)
	}
	if blob.MIMEType != "application/pdf" {
		t.Errorf("mimeType = %q", blob.MIMEType)
	}
	decoded, err := base64.StdEncoding.DecodeString(blob.Blob)
	if err != nil {
		t.Fatalf("the blob is not valid base64: %v", err)
	}
	if string(decoded) != string(pdf) {
		t.Error("the decoded bytes do not round-trip")
	}
}

func TestToMCPContentKeepsATextResourceAsText(t *testing.T) {
	content, ok := ContentItem{
		Type: "resource",
		Resource: &ResourceContent{
			URI:      "canvas://diagram",
			MIMEType: "text/plain",
			Text:     "graph TD; A-->B;",
		},
	}.ToMCPContent()

	if !ok {
		t.Fatal("a resource with text must be representable")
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
	if text.URI != "canvas://diagram" {
		t.Errorf("uri = %q", text.URI)
	}
}

func TestToMCPContentPrefersTheBlobWhenBothArePresent(t *testing.T) {
	content, ok := ContentItem{
		Type: "resource",
		Resource: &ResourceContent{
			URI:      "file:///data/x.pdf",
			MIMEType: "application/pdf",
			Text:     "a preview that must not be sent as the file",
			Blob:     "JVBERi0=",
		},
	}.ToMCPContent()

	if !ok {
		t.Fatal("expected a content item")
	}
	embedded := content.(mcplib.EmbeddedResource)
	if _, isBlob := embedded.Resource.(mcplib.BlobResourceContents); !isBlob {
		t.Fatalf("the blob must win over the preview text, got %T", embedded.Resource)
	}
}

func TestToMCPContentStillHandlesImages(t *testing.T) {
	content, ok := ContentItem{
		Type:     "image",
		Data:     "iVBORw0KGgo=",
		MIMEType: "image/png",
	}.ToMCPContent()

	if !ok {
		t.Fatal("an image must be representable")
	}
	image, isImage := content.(mcplib.ImageContent)
	if !isImage {
		t.Fatalf("expected ImageContent, got %T", content)
	}
	if image.Data != "iVBORw0KGgo=" || image.MIMEType != "image/png" {
		t.Errorf("image lost its payload: %+v", image)
	}
}

func TestToMCPContentStillHandlesPlainText(t *testing.T) {
	content, ok := ContentItem{Type: "text", Text: "hola"}.ToMCPContent()

	if !ok {
		t.Fatal("text must be representable")
	}
	text, isText := content.(mcplib.TextContent)
	if !isText {
		t.Fatalf("expected TextContent, got %T", content)
	}
	if text.Text != "hola" {
		t.Errorf("text = %q", text.Text)
	}
}

func TestToMCPContentRejectsWhatCannotBeRepresented(t *testing.T) {
	cases := map[string]ContentItem{
		"no resource field": {Type: "resource"},
		"no payload": {Type: "resource", Resource: &ResourceContent{
			URI: "file:///data/empty.pdf", MIMEType: "application/pdf",
		}},
		"unknown type": {Type: "video", Data: "x"},
	}

	for name, item := range cases {
		if _, ok := item.ToMCPContent(); ok {
			t.Errorf("%s: expected the item to be skipped, not rendered", name)
		}
	}
}
