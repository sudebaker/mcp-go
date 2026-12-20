# Native Skills: server SDK feasibility spike

This is a non-production experiment for MCP protocol 2026-07-28.
The orchestrator still builds against the unmodified upstream module. This
patch must not be used in a production build as-is.

Baseline: github.com/mark3labs/mcp-go v1.7.0 (the version pinned in go.mod
and go.sum), under the upstream LICENSE. v1.10.0 added client-side Skills
but its server dispatcher is still a closed method switch.

The patch adds a modern-only dispatch seam after the SDK's own protocol,
header, context and telemetry processing. It updates the generator template
and generated dispatcher. Legacy initialize masks only the Skills extension
in a copied map. Core methods retain precedence. The experiment demonstrates
discovery followed by a dummy skills/list result with the SDK's real
Streamable HTTP handler, without initialize or a session ID.

Reproduce from the root of this checkout using Go 1.26 and a populated Go
module cache (the commands do not change the module cache or go.mod):

```sh
go mod download github.com/mark3labs/mcp-go
sdk="$(go env GOMODCACHE)/github.com/mark3labs/mcp-go@v1.7.0"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp -R "$sdk/." "$work/"
chmod -R u+w "$work"
patch -d "$work" -p1 < experiments/skills-sdk/dispatcher.patch
cp experiments/skills-sdk/extension_spike_test.go.txt "$work/server/extension_spike_test.go"
(cd "$work" && go test ./server -run '^TestExtensionDispatcherSpike$' -v)
```

For offline testing, pre-stage all SDK test dependencies and set GOPROXY=off
and GOSUMDB=off after integrity verification using the pinned go.sum.

Next: upstream the extension seam or use an immutable reviewed fork;
validate registration collisions, structured errors, notification and
extension capability negotiation, generator reproducibility and SDK regression
tests. Add the actual static catalog, metadata schema, URI validation,
authorization tests and skills/get and resources/read in the orchestrator.
Do not enable or advertise Skills until these gates pass.
