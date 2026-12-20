package auth

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/mark3labs/mcp-go/server"
	"github.com/rs/zerolog/log"
)

// SessionRegistry is the minimal contract needed to bind an authenticated
// identity to an MCP session. *session.Store satisfies it.
type SessionRegistry interface {
	Bind(sessionID, userID string) bool
	Get(sessionID string) (string, bool)
}

// BindSessionUserID binds the authenticated identity of the current request to
// an MCP session.
//
// The identity comes exclusively from the verified bearer token that
// KeyringAuth injected into the context. clientAsserted is the value the client
// sent in capabilities.experimental.user_id: it is deliberately IGNORED and
// accepted only so the attempt can be logged.
//
// It returns (userID, true) when an authenticated identity was bound, and
// ("", false) when the request carried none — in which case the session is left
// untouched, so no downstream tool can observe a client-asserted user_id.
func BindSessionUserID(ctx context.Context, clientAsserted string, store SessionRegistry, sessionID string) (string, bool) {
	authenticated := UserIDFromContext(ctx)

	if clientAsserted != "" && clientAsserted != authenticated {
		log.Warn().
			Str("session_id", sessionID).
			Str("client_asserted_user_id", clientAsserted).
			Msg("ignoring client-asserted user_id: identity is derived from the bearer token")
	}

	if authenticated == "" {
		return "", false
	}

	if store != nil && !store.Bind(sessionID, authenticated) {
		return "", false
	}

	return authenticated, true
}

// AuthorizeSessionRequest claims a legacy session during initialize and
// rejects foreign or unbound authenticated requests before SDK dispatch.
// Modern stateless requests have no session ID and are authenticated separately.
func AuthorizeSessionRequest(ctx context.Context, store interface {
	Bind(string, string) bool
	Authorize(string, string) bool
}, sessionID string, initialize bool) bool {
	if sessionID == "" {
		return true
	}
	userID := UserIDFromContext(ctx)
	if initialize && userID != "" {
		return store.Bind(sessionID, userID)
	}
	return store.Authorize(sessionID, userID)
}

// InstallSessionGuard applies the same ownership gate before SDK request
// dispatch in all transports.
func InstallSessionGuard(hooks *server.Hooks, store interface {
	Bind(string, string) bool
	Authorize(string, string) bool
}) {
	hooks.AddOnRequestInitialization(func(ctx context.Context, _ any, message any) error {
		if sess := server.ClientSessionFromContext(ctx); sess != nil {
			var request struct {
				Method string `json:"method"`
			}
			raw, ok := message.(json.RawMessage)
			initialize := ok && json.Unmarshal(raw, &request) == nil && request.Method == "initialize"
			if !AuthorizeSessionRequest(ctx, store, sess.SessionID(), initialize) {
				return fmt.Errorf("session not authorized")
			}
		}
		return nil
	})
}
