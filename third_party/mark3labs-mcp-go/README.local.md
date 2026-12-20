# Locally pinned mark3labs/mcp-go server SDK

Source: https://github.com/mark3labs/mcp-go/tree/v1.7.0, Go module
`github.com/mark3labs/mcp-go@v1.7.0`.
Verified module checksum (root go.sum):
`h1:CiFxjbX4ePrNlKlvY1aQMYZF7hh3Mt9LWkOrm/kjnqA=`.

This nested module contains the original production Go files of the **mcp**,
**server** and **tracing** packages, the request generator, go.mod/go.sum
and original LICENSE. The orchestrator uses those three packages only.
No upstream test fixtures, client packages, images or unrelated examples
are copied. The upstream copyright and license remain in LICENSE.

The only source differences are in
`../../experiments/skills-sdk/production-dispatcher.patch`:
a construction-time, modern-only extension dispatcher (core/reserved
methods and duplicate registration rejected), legacy masking of the
Skills capability on a cloned map, and offline deterministic code
generation using the Go toolchain's formatter. No orchestrator policy is
implemented here. The original feasibility spike remains in experiments.

The replace in the root go.mod pins this snapshot to the orchestrator
commit rather than a mutable external branch. Both Docker builds copy
this module before go mod download. No dynamic module fetch is needed for
the SDK itself. Upgrade by verifying upstream's module checksum, copying
the same package sources and applying/reviewing the patch; remove the
replacement when upstream provides a supported server extension API.

Verify generated files from this module (Go 1.26):
```sh
tmp=$(mktemp -d)
(cd server/internal/gen && GOPROXY=off GOSUMDB=off go run . "$tmp")
cmp server/hooks.go "$tmp/hooks.go"
cmp server/request_handler.go "$tmp/request_handler.go"
rm -r "$tmp"
```
For full upstream regressions apply production-dispatcher.patch to a
writable full copy of the exact module, then run its upstream tests.
