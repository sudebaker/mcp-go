// Package executor provides tool execution functionality for the MCP orchestrator.
//
// This package is responsible for spawning subprocesses to execute Python tools,
// managing their lifecycles, handling timeouts, and parsing their JSON responses.
// It integrates with the tracing package for observability and the config package
// for tool definitions.
//
// # Tool Execution Protocol
//
// Tools communicate via JSON over stdin/stdout:
//
//  1. Server sends SubprocessRequest as JSON on stdin
//  2. Tool processes request and writes SubprocessResponse to stdout
//  3. Optional: Tools can stream chunks prefixed with "__CHUNK__:" or "__RESULT__:"
//  4. Stderr is captured and logged separately
//
// # Timeout Behavior
//
// Each tool has a configurable timeout (default: 60s). If execution exceeds
// the timeout, the subprocess is terminated via context cancellation and an
// error is returned with ErrorCodeTimeout.
package executor

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/rs/zerolog/log"
	"github.com/sudebaker/mcp-go/internal/config"
	mcptypes "github.com/sudebaker/mcp-go/internal/mcp"
	"github.com/sudebaker/mcp-go/internal/tracing"
)

// Prefixes for streaming output parsing
const (
	chunkPrefix  = "__CHUNK__:"  // Prefix for streaming chunks
	resultPrefix = "__RESULT__:" // Prefix for final result
)

// Executor manages the execution of tools as subprocesses.
// It validates inputs, spawns processes, handles timeouts, and parses responses.
type Executor struct {
	config       *config.Config  // Server configuration including tool definitions
	tracer       *tracing.Tracer // For distributed tracing of tool executions
	sem          chan struct{}   // Semaphore limiting concurrent subprocess executions
	sessionStore interface {     // Session store for user_id lookup
		Get(sessionID string) (string, bool)
	}
	pool        *ProcessPool // Pool of persistent processes for KB tools
	schemaCache sync.Map     // Cached compiled ToolProperty schemas by tool name
	// requireUserIdentity makes user-scoped tools fail closed when the request
	// carries no authenticated identity. It mirrors MCP_AUTH_MODE=required and
	// is set by the server once the keyring is known.
	requireUserIdentity bool
}

// defaultMaxToolOutputBytes caps what one tool run may write to stdout (32 MiB).
// A tool is untrusted code: without a ceiling a single answer can buffer
// hundreds of megabytes in memory and push them through the transport. The
// largest legitimate answer today is a 2 MiB file base64-encoded inside JSON.
const defaultMaxToolOutputBytes = 32 << 20

// errToolOutputTooLarge is returned by the capture buffer once the ceiling is
// reached, which aborts the command and surfaces as a tool error.
var errToolOutputTooLarge = errors.New("tool output exceeded the server limit")

// cappedBuffer captures subprocess output up to a limit and refuses the rest.
//
// bytes.Buffer grows without bound: a tool answering with a huge blob (or a
// compromised one writing forever) would be buffered whole before anything looks
// at it. The writer stops accepting bytes at max, which makes cmd.Run fail and
// lets the caller answer with a clear error instead of dying with the process.
type cappedBuffer struct {
	buf      bytes.Buffer
	max      int
	exceeded bool
}

func (c *cappedBuffer) Write(data []byte) (int, error) {
	if c.buf.Len()+len(data) > c.max {
		c.exceeded = true
		return 0, errToolOutputTooLarge
	}
	return c.buf.Write(data)
}

func (c *cappedBuffer) String() string { return c.buf.String() }

// maxToolOutputBytes is the ceiling from MCP_MAX_TOOL_OUTPUT_MB, or the default.
func maxToolOutputBytes() int {
	if raw := os.Getenv("MCP_MAX_TOOL_OUTPUT_MB"); raw != "" {
		if megabytes, err := strconv.Atoi(raw); err == nil && megabytes > 0 {
			return megabytes << 20
		}
		log.Warn().Str("value", raw).Msg("Ignoring MCP_MAX_TOOL_OUTPUT_MB, not a number")
	}
	return defaultMaxToolOutputBytes
}

// New creates a new Executor with no-op tracing enabled.
//
// This constructor is suitable for production use where tracing is handled
// at a higher level or not required.
//
// Parameters:
//   - cfg: the parsed configuration containing tool definitions
//
// Returns:
//
//	a new Executor instance with no-op tracer
func New(cfg *config.Config) *Executor {
	return &Executor{
		config: cfg,
		tracer: tracing.NoOpTracer(),
		sem:    make(chan struct{}, cfg.Execution.MaxConcurrency),
	}
}

// NewWithTracer creates a new Executor with custom tracing.
//
// Use this constructor when you need to trace tool executions as part of
// a distributed tracing system.
//
// Parameters:
//   - cfg: the parsed configuration containing tool definitions
//   - tracer: the tracer instance (if nil, a no-op tracer is used)
//
// Returns:
//
//	a new Executor instance with the provided or no-op tracer
func NewWithTracer(cfg *config.Config, tracer *tracing.Tracer) *Executor {
	if tracer == nil {
		tracer = tracing.NoOpTracer()
	}
	return &Executor{
		config: cfg,
		tracer: tracer,
		sem:    make(chan struct{}, cfg.Execution.MaxConcurrency),
	}
}

// NewWithTracerAndSessionStore creates a new Executor with custom tracing and session store.
//
// Use this constructor when you need to trace tool executions and provide user isolation
// via session-based user_id lookup.
//
// Parameters:
//   - cfg: the parsed configuration containing tool definitions
//   - tracer: the tracer instance (if nil, a no-op tracer is used)
//   - sessionStore: the session store for user_id lookup (if nil, user_id injection is skipped)
//
// Returns:
//
//	a new Executor instance with the provided tracer and session store
func NewWithTracerAndSessionStore(cfg *config.Config, tracer *tracing.Tracer, sessionStore interface {
	Get(sessionID string) (string, bool)
}) *Executor {
	if tracer == nil {
		tracer = tracing.NoOpTracer()
	}
	return &Executor{
		config:       cfg,
		tracer:       tracer,
		sem:          make(chan struct{}, cfg.Execution.MaxConcurrency),
		sessionStore: sessionStore,
	}
}

// NewWithTracerSessionStoreAndPool creates an executor with tracing, session store, and process pool.
// KB tools (kb_ingest, kb_search) use the persistent process pool to avoid reloading
// embedding models and database connections between invocations.
func NewWithTracerSessionStoreAndPool(cfg *config.Config, tracer *tracing.Tracer, sessionStore interface {
	Get(sessionID string) (string, bool)
}, poolMaxPerTool int) *Executor {
	if tracer == nil {
		tracer = tracing.NoOpTracer()
	}
	return &Executor{
		config:       cfg,
		tracer:       tracer,
		sem:          make(chan struct{}, cfg.Execution.MaxConcurrency),
		sessionStore: sessionStore,
		pool:         NewProcessPool(cfg, tracer, sessionStore, poolMaxPerTool),
	}
}

// SetRequireUserIdentity decides whether user-scoped tools (kb_ingest,
// kb_search) must fail closed when a request carries no authenticated
// identity. The server sets it to true whenever the transport enforces auth
// (MCP_AUTH_MODE=required), so a request that somehow reaches a KB tool
// without a resolved user_id is rejected instead of running against the shared
// "anonymous" namespace.
func (e *Executor) SetRequireUserIdentity(required bool) {
	e.requireUserIdentity = required
	if e.pool != nil {
		e.pool.requireUserIdentity = required
	}
}

// ExecuteResult contains the outcome of a tool execution.
// It wraps the tool's response with additional metadata.
type ExecuteResult struct {
	// Success indicates whether the tool executed without errors
	Success bool
	// Content is the list of content items returned by the tool
	Content []mcptypes.ContentItem
	// StructuredContent contains parsed tool-specific data
	StructuredContent map[string]interface{}
	// Error contains error information if Success is false
	Error *mcptypes.SubprocessError
	// Stderr captures the tool's standard error output
	Stderr string
	// Chunks contains streaming data if the tool used chunked output
	Chunks []map[string]interface{}
}

// Execute runs a tool by name with the provided arguments.
//
// This is the main entry point for tool execution. It performs the following:
//
//  1. Looks up the tool configuration by name
//  2. Validates arguments against the tool's input schema
//  3. Creates a timeout context based on tool configuration
//  4. Spawns the subprocess with serialized request on stdin
//  5. Captures stdout/stderr
//  6. Parses the JSON response
//  7. Handles streaming output if present
//  8. Records execution metrics and tracing spans
//
// Parameters:
//   - ctx: context for cancellation and tracing
//   - toolName: the unique name of the tool to execute
//   - arguments: the tool-specific arguments (must match input schema)
//
// Returns:
//   - *ExecuteResult: the execution outcome including content or error
//   - error: only if tool lookup or validation fails (not for tool errors)
//
// Possible ExecuteResult.Error codes:
//   - ErrorCodeTimeout: execution exceeded the configured timeout
//   - ErrorCodeExecutionFailed: subprocess error, parsing error, or tool error
func (e *Executor) Execute(ctx context.Context, toolName string, arguments map[string]interface{}) (*ExecuteResult, error) {
	// Resolve the caller identity before any execution path forks. The bearer
	// token is authoritative; a missing identity on a user-scoped tool fails
	// closed when auth is enforced (see resolveToolIdentity).
	userID, err := resolveToolIdentity(ctx, e.sessionStore, toolName, e.requireUserIdentity)
	if err != nil {
		return nil, err
	}

	// Route KB tools through the persistent process pool
	if e.pool != nil && requiresIdentity(toolName) {
		return e.pool.Execute(ctx, toolName, arguments)
	}

	// Acquire semaphore slot for concurrent subprocess execution
	// Blocks if max concurrency reached (prevents fork-bomb under load)
	log.Debug().
		Str("tool", toolName).
		Int("max_concurrency", cap(e.sem)).
		Int("available_slots", cap(e.sem)-len(e.sem)).
		Msg("Acquiring semaphore slot")
	select {
	case e.sem <- struct{}{}:
	case <-ctx.Done():
		return nil, fmt.Errorf("execution cancelled while waiting for concurrency slot: %w", ctx.Err())
	}
	defer func() { <-e.sem }()

	// Start tracing span for tool execution
	span, _ := e.tracer.StartSpan(ctx, fmt.Sprintf("execute_tool:%s", toolName))
	defer span.End()

	toolCfg := e.config.GetToolByName(toolName)
	if toolCfg == nil {
		span.RecordError(fmt.Errorf("tool not found"))
		return nil, fmt.Errorf("tool '%s' not found in configuration", toolName)
	}

	// Validate arguments against the tool's input schema
	if err := e.validateArguments(toolCfg, arguments); err != nil {
		span.RecordError(err)
		return nil, fmt.Errorf("invalid arguments: %w", err)
	}

	timeout := toolCfg.Timeout
	if timeout == 0 {
		timeout = e.config.Execution.DefaultTimeout
	}
	execCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	requestID := uuid.New().String()
	span.SetAttribute("request_id", requestID)
	span.SetAttribute("tool_name", toolName)
	span.SetAttribute("timeout_seconds", timeout.Seconds())

	if userID != "" {
		span.SetAttribute("user_id", userID)
	}

	subprocReq := mcptypes.SubprocessRequest{
		RequestID: requestID,
		ToolName:  toolName,
		Arguments: arguments,
		Context: mcptypes.SubprocessContext{
			LLMAPIURL:   e.config.Execution.Environment["LLM_API_URL"],
			LLMModel:    e.config.Execution.Environment["LLM_MODEL"],
			DatabaseURL: e.config.Execution.Environment["DATABASE_URL"],
			WorkingDir:  e.config.Execution.WorkingDir,
			UserID:      userID,
			RequestID:   requestID,
		},
	}

	inputJSON, err := json.Marshal(subprocReq)
	if err != nil {
		return nil, fmt.Errorf("failed to marshal request: %w", err)
	}

	cmd := exec.CommandContext(execCtx, toolCfg.Command, toolCfg.Args...)
	cmd.Dir = e.config.Execution.WorkingDir
	cmd.Env = buildEnvironment(e.config.Execution.Environment)

	capped := &cappedBuffer{max: maxToolOutputBytes()}
	var stderr bytes.Buffer
	cmd.Stdin = bytes.NewReader(inputJSON)
	cmd.Stdout = capped
	cmd.Stderr = &stderr

	log.Debug().
		Str("tool", toolName).
		Str("request_id", requestID).
		Str("command", toolCfg.Command).
		Strs("args", toolCfg.Args).
		Msg("Executing subprocess")

	startTime := time.Now()
	err = cmd.Run()
	duration := time.Since(startTime)

	span.SetAttribute("duration_ms", duration.Milliseconds())
	if cmd.ProcessState != nil {
		span.SetAttribute("exit_code", cmd.ProcessState.ExitCode())
	}

	log.Debug().
		Str("tool", toolName).
		Str("request_id", requestID).
		Dur("duration", duration).
		Msg("Subprocess completed")

	stderrStr := stderr.String()
	if stderrStr != "" {
		log.Warn().
			Str("tool", toolName).
			Str("request_id", requestID).
			Str("stderr", stderrStr).
			Msg("Subprocess stderr output")
	}

	if execCtx.Err() == context.DeadlineExceeded {
		timeoutErr := fmt.Errorf("tool '%s' execution timed out after %v", toolName, timeout)
		span.RecordError(timeoutErr)
		span.SetAttribute("error_code", mcptypes.ErrorCodeTimeout)
		return &ExecuteResult{
			Success: false,
			Error: &mcptypes.SubprocessError{
				Code:    mcptypes.ErrorCodeTimeout,
				Message: timeoutErr.Error(),
			},
			Stderr: stderrStr,
		}, nil
	}

	if execCtx.Err() == context.Canceled {
		cancelErr := fmt.Errorf("execution was cancelled")
		span.RecordError(cancelErr)
		span.SetAttribute("error_code", mcptypes.ErrorCodeExecutionFailed)
		return &ExecuteResult{
			Success: false,
			Error: &mcptypes.SubprocessError{
				Code:    mcptypes.ErrorCodeExecutionFailed,
				Message: cancelErr.Error(),
			},
			Stderr: stderrStr,
		}, nil
	}

	if capped.exceeded {
		tooLargeErr := fmt.Errorf(
			"tool '%s' wrote more than %d bytes to stdout, which is the server limit; "+
				"the answer was discarded instead of buffered",
			toolName, capped.max,
		)
		span.RecordError(tooLargeErr)
		span.SetAttribute("error_code", mcptypes.ErrorCodeExecutionFailed)
		log.Error().
			Str("tool", toolName).
			Int("limit_bytes", capped.max).
			Msg("Tool output exceeded the server limit")
		return &ExecuteResult{
			Success: false,
			Error: &mcptypes.SubprocessError{
				Code:    mcptypes.ErrorCodeExecutionFailed,
				Message: tooLargeErr.Error(),
				Details: stderrStr,
			},
			Stderr: stderrStr,
		}, nil
	}

	if err != nil {
		span.RecordError(err)
		span.SetAttribute("error_code", mcptypes.ErrorCodeExecutionFailed)
		return &ExecuteResult{
			Success: false,
			Error: &mcptypes.SubprocessError{
				Code:    mcptypes.ErrorCodeExecutionFailed,
				Message: fmt.Sprintf("command execution failed: %v", err),
				Details: stderrStr,
			},
			Stderr: stderrStr,
		}, nil
	}

	stdoutStr := strings.TrimSpace(capped.String())
	if stdoutStr == "" {
		noOutputErr := fmt.Errorf("subprocess produced no output")
		span.RecordError(noOutputErr)
		span.SetAttribute("error_code", mcptypes.ErrorCodeExecutionFailed)
		return &ExecuteResult{
			Success: false,
			Error: &mcptypes.SubprocessError{
				Code:    mcptypes.ErrorCodeExecutionFailed,
				Message: "subprocess produced no output",
				Details: stderrStr,
			},
			Stderr: stderrStr,
		}, nil
	}

	var subprocResp mcptypes.SubprocessResponse
	chunks := []map[string]interface{}{}

	if strings.HasPrefix(stdoutStr, chunkPrefix) || strings.HasPrefix(stdoutStr, resultPrefix) {
		chunks, subprocResp = parseStreamingOutput(stdoutStr, requestID)
	} else {
		if err := json.Unmarshal([]byte(stdoutStr), &subprocResp); err != nil {
			span.RecordError(err)
			span.SetAttribute("error_code", mcptypes.ErrorCodeExecutionFailed)
			return &ExecuteResult{
				Success: false,
				Error: &mcptypes.SubprocessError{
					Code:    mcptypes.ErrorCodeExecutionFailed,
					Message: fmt.Sprintf("failed to parse subprocess response: %v", err),
					Details: stdoutStr,
				},
				Stderr: stderrStr,
			}, nil
		}
	}

	if subprocResp.RequestID != requestID {
		log.Warn().
			Str("expected", requestID).
			Str("got", subprocResp.RequestID).
			Msg("Request ID mismatch in subprocess response")
		span.SetAttribute("request_id_mismatch", true)
	}

	result := &ExecuteResult{
		Success:           subprocResp.Success,
		Content:           subprocResp.Content,
		StructuredContent: subprocResp.StructuredContent,
		Error:             subprocResp.Error,
		Stderr:            stderrStr,
		Chunks:            chunks,
	}

	// Record final result in span
	span.SetAttribute("success", result.Success)
	span.SetAttribute("content_count", len(result.Content))
	span.SetAttribute("chunks_count", len(chunks))

	if result.Error != nil {
		span.RecordError(fmt.Errorf("execution error: %s", result.Error.Message))
		span.SetAttribute("error_code", result.Error.Code)
	}

	if subprocResp.StructuredContent == nil {
		result.StructuredContent = make(map[string]interface{})
	}
	if len(chunks) > 0 {
		result.StructuredContent["streaming_chunks"] = chunks
	}

	return result, nil
}

// parseStreamingOutput handles chunked output from long-running tools.
//
// Some tools emit progress updates or partial results before completing.
// This function parses lines prefixed with "__CHUNK__:" as intermediate
// results and "__RESULT__:" as the final response.
//
// Parameters:
//   - output: the raw stdout string from the subprocess
//   - requestID: the original request ID for validation
//
// Returns:
//   - chunks: any parsed streaming chunks
//   - SubprocessResponse: the final response (from __RESULT__ line or last resort)
func parseStreamingOutput(output string, requestID string) ([]map[string]interface{}, mcptypes.SubprocessResponse) {
	chunks := []map[string]interface{}{}
	var finalResp mcptypes.SubprocessResponse

	if !strings.HasPrefix(output, chunkPrefix) && !strings.HasPrefix(output, resultPrefix) {
		var resp mcptypes.SubprocessResponse
		err := json.Unmarshal([]byte(output), &resp)
		if err == nil {
			resp.RequestID = requestID
			return chunks, resp
		}
		return chunks, mcptypes.SubprocessResponse{
			RequestID: requestID,
			Success:   false,
			Error: &mcptypes.SubprocessError{
				Code:    mcptypes.ErrorCodeExecutionFailed,
				Message: fmt.Sprintf("failed to parse subprocess response: %v", err),
			},
		}
	}

	scanner := bufio.NewScanner(bytes.NewBufferString(output))
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())

		if strings.HasPrefix(line, chunkPrefix) {
			jsonStr := line[len(chunkPrefix):]
			var chunk map[string]interface{}
			if jsonErr := json.Unmarshal([]byte(jsonStr), &chunk); jsonErr == nil {
				chunks = append(chunks, chunk)
			}
		} else if strings.HasPrefix(line, resultPrefix) {
			jsonStr := line[len(resultPrefix):]
			if jsonErr := json.Unmarshal([]byte(jsonStr), &finalResp); jsonErr == nil {
				finalResp.RequestID = requestID
			}
		}
	}

	if err := scanner.Err(); err != nil {
		log.Warn().Err(err).Msg("Scanner error while parsing streaming output")
	}

	if finalResp.RequestID == "" {
		finalResp.RequestID = requestID
		finalResp.Success = false
		finalResp.Error = &mcptypes.SubprocessError{
			Code:    mcptypes.ErrorCodeExecutionFailed,
			Message: "no result found in streaming output",
		}
	}

	return chunks, finalResp
}

// buildEnvironment converts a string map to a slice of "KEY=value" strings.
//
// This format is required by os/exec.Cmd.Env. The function preserves
// the order of environment variables.
//
// Parameters:
//   - envMap: a map of environment variable names to values
//
// Returns:
//
//	a slice of "KEY=value" strings suitable for cmd.Env
func buildEnvironment(envMap map[string]string) []string {
	merged := make(map[string]string)

	// Inherit all env vars from the parent process
	for _, pair := range os.Environ() {
		if k, v, ok := strings.Cut(pair, "="); ok {
			merged[k] = v
		}
	}

	// Override with configured env vars
	for k, v := range envMap {
		merged[k] = v
	}

	env := make([]string, 0, len(merged))
	for k, v := range merged {
		env = append(env, fmt.Sprintf("%s=%s", k, v))
	}
	return env
}

// validateArguments validates arguments against a tool's input schema using the
// compiled schema cache. Schemas are compiled once per tool to avoid ReDoS and
// redundant regex compilation on every request.
func (e *Executor) validateArguments(toolCfg *config.ToolConfig, args map[string]interface{}) error {
	if toolCfg.InputSchema == nil {
		return nil
	}

	if cached, ok := e.schemaCache.Load(toolCfg.Name); ok {
		if schema, ok := cached.(ToolProperty); ok {
			return ValidateArguments(&schema, args)
		}
	}

	schema, err := inputSchemaToRootProperty(toolCfg.InputSchema)
	if err != nil {
		return fmt.Errorf("invalid schema for tool %q: %w", toolCfg.Name, err)
	}

	e.schemaCache.Store(toolCfg.Name, schema)
	return ValidateArguments(&schema, args)
}

// Close shuts down the process pool if it exists.
func (e *Executor) Close() {
	if e.pool != nil {
		e.pool.Close()
	}
}

// ValidateToolConfig performs static validation on a tool configuration.
//
// This is useful for CI/CD pipelines or configuration editors to catch
// errors before runtime.
//
// Parameters:
//   - toolCfg: the tool configuration to validate
//
// Returns:
//
//	error: if validation fails (missing name or command)
func ValidateToolConfig(toolCfg *config.ToolConfig) error {
	if toolCfg.Name == "" {
		return fmt.Errorf("tool name is required")
	}
	if toolCfg.Command == "" {
		return fmt.Errorf("tool command is required")
	}
	return nil
}
