# Forge and Codex

Use the native CLI for bounded candidate operations. The executable accepts
register, evaluate, verify-receipt and refresh. See the repository workflow
for exact argument order and sample records.

Live MCP clients need a separately provisioned stdio server. The old wrapper
invoked a deleted server module. Existing registrations pointing to that wrapper
need an external server with an initialize and tools/list probe before use.
The native CLI handles one invocation and does not implement streaming MCP.
