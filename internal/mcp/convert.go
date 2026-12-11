package mcp

import (
	mcplib "github.com/mark3labs/mcp-go/mcp"
)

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
// The boolean is false when the item cannot be represented (unknown type, a
// resource with neither payload), which the caller logs and skips rather than
// handing the client an empty file.
func (c ContentItem) ToMCPContent() (mcplib.Content, bool) {
	switch c.Type {
	case "text":
		return mcplib.TextContent{
			Type: "text",
			Text: c.Text,
		}, true
	case "image":
		return mcplib.ImageContent{
			Type:     "image",
			Data:     c.Data,
			MIMEType: c.MIMEType,
		}, true
	case "resource":
		if c.Resource == nil {
			return nil, false
		}
		if c.Resource.Blob != "" {
			return mcplib.EmbeddedResource{
				Type: "resource",
				Resource: mcplib.BlobResourceContents{
					URI:      c.Resource.URI,
					MIMEType: c.Resource.MIMEType,
					Blob:     c.Resource.Blob,
				},
			}, true
		}
		if c.Resource.Text == "" {
			return nil, false
		}
		return mcplib.EmbeddedResource{
			Type: "resource",
			Resource: mcplib.TextResourceContents{
				URI:      c.Resource.URI,
				MIMEType: c.Resource.MIMEType,
				Text:     c.Resource.Text,
			},
		}, true
	default:
		return nil, false
	}
}
