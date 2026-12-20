# Native MCP Skills (opt-in)

The server implements the MCP Skills extension (SEP-2640,
`io.modelcontextprotocol/skills`) on Streamable HTTP using protocol
2026-07-28. This is native MCP, not a tool named skills_list or a separate
HTTP API. The extension is Beta; older clients continue to use normal MCP
tools, prompts and resources. The legacy initialize response does not
advertise the extension.

## Enable on an isolated pilot

Native skills are disabled by default. Set `MCP_SKILLS_ENABLED=true`
(or `skills.enabled: true` in YAML when no env override is set). The Compose
default is false. Use `MCP_AUTH_MODE=required` and the existing keyring.
The server refuses to start with skills enabled and auth off, an invalid
catalog, unsafe files or invalid feature flag. With skills off neither
catalog path is opened.

```yaml
skills:
  enabled: false
  root_dir: /app/skills
  catalog_file: /app/configs/skills.yaml
  page_size: 20
```

If paths are omitted, they resolve to the skills sibling of the config
directory and skills.yaml beside the config file, respectively. Docker copies
the catalog into /app/skills as root-owned source. Keep that directory and the
inventory read-only to the service account (do not mount them from /data).
Use a new approved image/bundle and restart the pilot for changes.

The example inventory publishes `investigar-kb`, a Spanish workflow using
`kb_search` and optionally `generate_report`. It includes a real
`references/checklist.md`. A package is served only if publish is true and
all required tools exist in the **effective** toolset. Excluded packages
are absent from list, get and the skill resource index. All authorized
principals of this instance see the same catalog; per-user skill ACLs are
not implemented. Skills do not grant any new tool permission.

## Wire contract

- `server/discover` advertises `extensions: {"io.modelcontextprotocol/skills": {}}`.
- `skills/list` accepts an optional opaque cursor and returns full entries.
- `skills/get` takes the exact URI of the package's SKILL.md, e.g.
  `skill://investigar-kb/SKILL.md`.
- Standard `resources/read` accepts the exact URI of any manifest member.
  Static skill files may also appear in ordinary resources/list.
- The complete YAML frontmatter is JSON-compatible and preserved. Each
  resource has URI, lowercase `sha256:` digest and byte size. List/get/read
  use private caching with zero TTL. No directoryRead, scripts, dynamic
  resources, or automatic execution.

Modern clients send protocol version and method headers plus metadata per
request; each request needs the bearer token. No initialize or MCP session
ID is needed. The SDK supplies its standard JSON-RPC response and HTTP
validation. Unknown or invalid skill URI/cursor returns -32602; when the
extension is off the methods return -32601. Existing res:// files remain
session-scoped; private res:// access is not migrated to modern stateless
requests by this change.

## OpenCode v2.6.6

Add an MCP remote server in the client configuration. Supply the actual
bearer credential using your approved secrets mechanism, not a tracked
configuration file. Scope permissions to this specific skill; use ask in
production unless the skill has been reviewed and approved.

```json
{
  "mcp": {
    "servers": {
      "mcpgo": {
        "type": "remote",
        "url": "http://127.0.0.1:8080/mcp",
        "oauth": false,
        "headers": {"Authorization": "Bearer REPLACE_WITH_TEST_TOKEN"}
      }
    }
  },
  "permissions": [
    {"action": "skill", "resource": "mcpgo:investigar-kb", "effect": "ask"}
  ]
}
```

Ask OpenCode to use `mcpgo:investigar-kb` and read its checklist. The host
retrieves the package from the remote MCP, not a local .opencode skills
directory. Its own permission policy governs loading and subsequent tools.

## Security and offline operation

A bounded startup loader verifies the approved inventory, directory names,
YAML structure, text-only assets, file types, permissions and filesystem
confinement. It rejects symlinks, hardlinks, executables, scripts, nested
skills, non-UTF-8 files, unsafe paths and unsupported YAML. It snapshots
the original bytes in memory, computes manifests, and indexes exact URIs.
No request-time path resolution, RustFS query, subprocess or external
network is used for skill reads. Cursors are HMAC signed per process,
snapshot and authenticated principal, expire after 15 minutes, and do not
contain the principal's identifier. The static catalog's own limits are
fixed safety ceilings: 100 entries, 512 files per package, 1 MiB per file,
16 MiB per skill, 32 MiB per snapshot, 4 MiB per list/get response. Page
size is 1–100 (default 20). Only UTF-8 Markdown/text/JSON/YAML/CSV are
allowed by extension; references are reviewed text, not executable scripts.

The server-side SDK snapshot and local catalog are committed, so builds
do not need to fetch their source. Pre-stage the other Go module cache,
Go toolchain, images and model assets before disconnecting. Catalog
loading and its own request path do not require Internet. This does not
disable other tools' network access, replace RustFS startup, enforce
network isolation for the entire orchestrator or guarantee a host's
permission policy. In an air-gapped deployment use an appropriate
toolset, internal model registry and deny external egress at the network
boundary. No separate skill service is needed.

## Reproducible tests

```sh
go fmt ./...
go vet ./...
go test ./internal/skills -v
go test ./...
go build -o /tmp/mcp-skills-server ./cmd/server
python3 integration_tests/opencode_native_skills.py \
  --mcp-server /tmp/mcp-skills-server --opencode "$(command -v opencode)"
python3 integration_tests/opencode_native_skills.py \
  --mcp-server /tmp/mcp-skills-server --opencode "$(command -v opencode)" --tamper
rm /tmp/mcp-skills-server
```

The Python smoke uses real OpenCode and the real cmd/server executable with
an isolated temporary config, localhost S3 startup stub, HTTP observation
proxy and deterministic OpenAI-compatible model double. It asserts actual
discovery, list, the loaded skill body and reference delivered to OpenCode's
model API, and manifest hashes. Negative mode changes the body without
changing its byte size and checks OpenCode refuses to load it. It does not
execute a real KB query, generate a real PDF or evaluate LLM quality.
Temporary config, credentials, subprocesses and test state are removed.
Go tests additionally validate get/list equality, cache metadata, bearer
enforcement, cursor isolation, tampering, traversal and legacy negotiation.

SDK provenance and verification: [third_party README](../third_party/mark3labs-mcp-go/README.local.md).
