package mcp

import (
	"encoding/base64"
	"fmt"
	"path"
	"strings"

	mcplib "github.com/mark3labs/mcp-go/mcp"
	"github.com/rs/zerolog/log"
)

// MaxResourceBlobBytes caps the base64 payload a single resource may carry
// (8 MiB of base64 is about 6 MiB of file). The tools that generate files keep
// their own 2 MiB limit; this is the server's ceiling, because a tool is
// untrusted code and its output ends up in memory and on the wire.
const MaxResourceBlobBytes = 8 << 20

// allowedBlobMIMETypes is the set of content types a binary resource may
// declare. Anything else is dropped: the client decides what to do with the
// bytes from the mimeType, so an unexpected type is not something to forward
// blindly.
var allowedBlobMIMETypes = map[string]bool{
	"application/pdf":                      true,
	"application/json":                     true,
	"application/vnd.obsidian.canvas+json": true,
	"image/png":                            true,
	"image/jpeg":                           true,
	"image/webp":                           true,
}

// ResourceTooLargeError reports a resource whose payload exceeds the server's
// ceiling. It fails the call on purpose: dropping it silently would leave the
// client with a "success" and no file, which is the bug this path was fixed for.
type ResourceTooLargeError struct {
	URI string
	Got int
	Max int
}

func (e ResourceTooLargeError) Error() string {
	return fmt.Sprintf(
		"resource %q carries %d base64 characters and the server limit is %d; "+
			"reduce the file or split it", e.URI, e.Got, e.Max,
	)
}

// ToMCPContent translates one item of a tool's stdout into the content the MCP
// client receives.
//
// A resource carries its payload in Text (a canvas rendered as text, a short
// note) or in Blob (a generated binary file the tool base64-encoded). The
// binary case has to become mcplib.BlobResourceContents: sending base64 inside a
// TextResourceContents makes the client treat a PDF as text, and while the Blob
// field did not exist the payload was dropped by encoding/json before anyone
// could look at it, so the client got a resource with a uri and nothing behind
// it.
//
// A nil content with a nil error means "skip this item" (unknown type, resource
// without payload, unreadable base64, MIME type outside the allowlist); the
// caller logs it. A non-nil error means the call must fail - today only an
// oversized blob, because answering "success" without the file is exactly the
// bug this path exists to prevent.
func (c ContentItem) ToMCPContent() (mcplib.Content, error) {
	switch c.Type {
	case "text":
		return mcplib.TextContent{
			Type: "text",
			Text: c.Text,
		}, nil
	case "image":
		return mcplib.ImageContent{
			Type:     "image",
			Data:     c.Data,
			MIMEType: c.MIMEType,
		}, nil
	case "resource":
		return c.resourceToMCPContent()
	default:
		return nil, nil
	}
}

func (c ContentItem) resourceToMCPContent() (mcplib.Content, error) {
	resource := c.Resource
	if resource == nil {
		return nil, nil
	}

	if resource.Blob == "" {
		if resource.Text == "" {
			// Neither payload: not a resource. Saying nothing beats handing the
			// client an empty file.
			return nil, nil
		}
		return mcplib.EmbeddedResource{
			Type: "resource",
			Resource: mcplib.TextResourceContents{
				URI:      resource.URI,
				MIMEType: resource.MIMEType,
				Text:     resource.Text,
			},
		}, nil
	}

	if len(resource.Blob) > MaxResourceBlobBytes {
		return nil, ResourceTooLargeError{
			URI: resource.URI,
			Got: len(resource.Blob),
			Max: MaxResourceBlobBytes,
		}
	}
	if _, err := base64.StdEncoding.DecodeString(resource.Blob); err != nil {
		log.Warn().
			Err(err).
			Str("uri", resource.URI).
			Msg("Dropping a resource whose blob is not valid base64")
		return nil, nil
	}
	if !allowedBlobMIMETypes[normaliseMIME(resource.MIMEType)] {
		log.Warn().
			Str("uri", resource.URI).
			Str("mime_type", resource.MIMEType).
			Msg("Dropping a blob resource with a MIME type outside the allowlist")
		return nil, nil
	}

	return mcplib.EmbeddedResource{
		Type: "resource",
		Resource: mcplib.BlobResourceContents{
			URI:      resourceURI(resource.URI),
			MIMEType: resource.MIMEType,
			Blob:     resource.Blob,
		},
	}, nil
}

// resourceURI reduces a server path to the name the client saves.
//
// A URI names the file the client keeps, not a location on the server:
// "../../etc/passwd" or "/data/reports/x.pdf" would either escape the client's
// download directory or leak the server's layout, so only the base name travels.
func resourceURI(uri string) string {
	if !strings.ContainsAny(uri, `/\`) {
		return uri
	}
	base := path.Base(strings.ReplaceAll(uri, `\`, "/"))
	log.Warn().
		Str("uri", uri).
		Str("basename", base).
		Msg("Reducing a resource URI with path components to its base name")
	return base
}

func normaliseMIME(mimeType string) string {
	return strings.ToLower(strings.TrimSpace(strings.Split(mimeType, ";")[0]))
}

// CallToolResult builds the MCP answer for a tool's content items.
//
// It fails the call when nothing usable survives the conversion: the issue this
// path was fixed for is a client told "success" with no file attached, so an
// answer with zero content items is an error, not an empty success.
func CallToolResult(items []ContentItem) (*mcplib.CallToolResult, error) {
	contents := make([]mcplib.Content, 0, len(items))
	for _, item := range items {
		content, err := item.ToMCPContent()
		if err != nil {
			log.Error().
				Err(err).
				Str("content_type", item.Type).
				Msg("Tool content rejected")
			return mcplib.NewToolResultError(err.Error()), nil
		}
		if content == nil {
			log.Warn().
				Str("content_type", item.Type).
				Msg("Content item without a usable payload, skipping")
			continue
		}
		contents = append(contents, content)
	}

	if len(contents) == 0 {
		log.Error().
			Int("items", len(items)).
			Msg("Tool returned no content the client can use")
		return mcplib.NewToolResultError(
			"The tool returned no content the client can use: no text, no image " +
				"and no resource with a readable payload. Nothing was delivered.",
		), nil
	}

	return &mcplib.CallToolResult{Content: contents}, nil
}
