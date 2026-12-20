package skills

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"

	"github.com/mark3labs/mcp-go/mcp"
	"github.com/mark3labs/mcp-go/server"

	"github.com/sudebaker/mcp-go/internal/auth"
)

const ExtensionID = "io.modelcontextprotocol/skills"

type ListResult struct {
	mcp.CacheableResult
	Skills     []Entry `json:"skills"`
	NextCursor string  `json:"nextCursor,omitempty"`
}
type GetResult struct {
	mcp.CacheableResult
	Skill Entry `json:"skill"`
}
type protocolError struct {
	code int
	msg  string
}

func (e protocolError) Error() string { return e.msg }
func (e protocolError) JSONRPCError() mcp.JSONRPCError {
	return mcp.JSONRPCError{Error: mcp.JSONRPCErrorDetails{Code: e.code, Message: e.msg}}
}
func invalid() error {
	return server.NewHandlerError(protocolError{mcp.INVALID_PARAMS, ErrInvalid.Error()})
}
func denied() error {
	return server.NewHandlerError(protocolError{mcp.INVALID_REQUEST, "authenticated identity required"})
}

// decodeParams accepts the exact extension fields and SDK metadata, rejecting
// duplicate, case-variant and unknown members rather than guessing.
func decodeParams(raw json.RawMessage, field string) (string, error) {
	d := json.NewDecoder(bytes.NewReader(raw))
	t, err := d.Token()
	if err != nil || t != json.Delim('{') {
		return "", invalid()
	}
	seen := map[string]bool{}
	value := ""
	for d.More() {
		k, err := d.Token()
		if err != nil {
			return "", invalid()
		}
		key, ok := k.(string)
		if !ok || seen[key] || (key != "_meta" && key != field) {
			return "", invalid()
		}
		seen[key] = true
		var b json.RawMessage
		if err := d.Decode(&b); err != nil {
			return "", invalid()
		}
		if key == field {
			if len(b) == 0 || b[0] != '"' || json.Unmarshal(b, &value) != nil {
				return "", invalid()
			}
		}
	}
	if _, err := d.Token(); err != nil {
		return "", invalid()
	}
	if _, err := d.Token(); err != io.EOF {
		return "", invalid()
	}
	return value, nil
}

func (c *Catalog) serverList(ctx context.Context, raw json.RawMessage) (any, error) {
	user := auth.UserIDFromContext(ctx)
	if user == "" {
		return nil, denied()
	}
	cursor, err := decodeParams(raw, "cursor")
	if err != nil {
		return nil, err
	}
	entries, next, err := c.List(ctx, cursor, user)
	if errors.Is(err, ErrInvalid) {
		return nil, invalid()
	}
	if err != nil {
		return nil, err
	}
	r := ListResult{Skills: entries, NextCursor: next}
	r.SetCacheHints(0, mcp.CacheScopePrivate)
	return r, nil
}
func (c *Catalog) serverGet(ctx context.Context, raw json.RawMessage) (any, error) {
	if auth.UserIDFromContext(ctx) == "" {
		return nil, denied()
	}
	uri, err := decodeParams(raw, "uri")
	if err != nil {
		return nil, err
	}
	entry, err := c.Get(uri)
	if err != nil {
		return nil, invalid()
	}
	r := GetResult{Skill: entry}
	r.SetCacheHints(0, mcp.CacheScopePrivate)
	return r, nil
}
func (c *Catalog) Options() []server.ServerOption {
	if c == nil {
		return nil
	}
	return []server.ServerOption{
		server.WithExtensions(map[string]any{ExtensionID: map[string]any{}}),
		server.WithExtensionMethods(map[mcp.MCPMethod]server.ExtensionHandler{"skills/list": c.serverList, "skills/get": c.serverGet}),
	}
}
func (c *Catalog) Register(sdk *server.MCPServer) {
	if c == nil {
		return
	}
	resources := make([]server.ServerResource, 0, len(c.files))
	for _, e := range c.entries {
		for _, f := range e.Resources {
			size := int64(f.Size)
			name := f.URI
			description := ""
			if f.URI == e.URI {
				name = e.Frontmatter["name"].(string)
				description = e.Frontmatter["description"].(string)
			}
			resources = append(resources, server.ServerResource{Resource: mcp.Resource{URI: f.URI, Name: name, Description: description, MIMEType: c.files[f.URI].mime, Size: &size}, Handler: c.readResource})
		}
	}
	sdk.AddResources(resources...)
}
func (c *Catalog) readResource(ctx context.Context, req mcp.ReadResourceRequest) ([]mcp.ResourceContents, error) {
	if auth.UserIDFromContext(ctx) == "" {
		return nil, denied()
	}
	mime, body, err := c.Read(req.Params.URI)
	if err != nil {
		return nil, invalid()
	}
	return []mcp.ResourceContents{mcp.TextResourceContents{URI: req.Params.URI, MIMEType: mime, Text: body}}, nil
}
