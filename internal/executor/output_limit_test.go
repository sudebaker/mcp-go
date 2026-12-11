package executor

import (
	"strings"
	"testing"
)

// A tool is untrusted code. Before the ceiling, stdout was captured in a plain
// bytes.Buffer: a tool answering with a huge blob (or a compromised one writing
// forever) would be buffered whole in memory and pushed through the transport.

func TestACappedBufferStopsAtItsLimit(t *testing.T) {
	buffer := &cappedBuffer{max: 8}

	written, err := buffer.Write([]byte("1234"))
	if err != nil || written != 4 {
		t.Fatalf("the first write must pass: %d, %v", written, err)
	}

	if _, err := buffer.Write([]byte("56789")); err == nil {
		t.Fatal("a write over the limit must fail, not grow the buffer")
	}
	if !buffer.exceeded {
		t.Error("the buffer must remember it overflowed")
	}
	if buffer.buf.Len() != 4 {
		t.Errorf("the buffer kept %d bytes, want the 4 it accepted", buffer.buf.Len())
	}
	if buffer.String() != "1234" {
		t.Errorf("the captured output changed: %q", buffer.String())
	}
}

func TestTheOutputCeilingComesFromTheEnvironment(t *testing.T) {
	t.Setenv("MCP_MAX_TOOL_OUTPUT_MB", "4")
	if got := maxToolOutputBytes(); got != 4<<20 {
		t.Errorf("maxToolOutputBytes() = %d, want %d", got, 4<<20)
	}

	t.Setenv("MCP_MAX_TOOL_OUTPUT_MB", "not-a-number")
	if got := maxToolOutputBytes(); got != defaultMaxToolOutputBytes {
		t.Errorf("a bad value must fall back to the default, got %d", got)
	}

	t.Setenv("MCP_MAX_TOOL_OUTPUT_MB", "")
	if got := maxToolOutputBytes(); got != defaultMaxToolOutputBytes {
		t.Errorf("unset must use the default, got %d", got)
	}
}

// The pooled path reads one JSON line per answer. bufio.Scanner stops at 64 KiB
// per line by default, which killed any answer carrying a base64 blob
// ("token too long"); the buffer now follows the same ceiling as the one-shot
// path.
func TestThePoolScannerAcceptsALineLargerThan64KiB(t *testing.T) {
	payload := strings.Repeat("A", 200*1024) + "\n"
	scanner := newPoolScanner(strings.NewReader(payload))

	if !scanner.Scan() {
		t.Fatalf("a 200 KiB line must be readable: %v", scanner.Err())
	}
	if len(scanner.Text()) != 200*1024 {
		t.Errorf("the line was truncated to %d bytes", len(scanner.Text()))
	}
}
