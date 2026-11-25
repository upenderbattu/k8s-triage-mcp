# SRE Agent Lab

A local Kubernetes lab for an AI SRE triage agent that can **read but never change** the cluster.

- `cluster/` – kind cluster (1 control plane, 2 workers)
- `apps/` – one healthy app and six deliberately broken ones (the evaluation scenarios)
- `agent/` – triage prompt, kubernetes-mcp-server config, Claude Desktop MCP config example
- `mcp-server/` – our own read-only triage MCP server in Python (4 tools)
- `evals/` – answer key and results
- `scripts/` – run in order: `01-cluster.sh`, `02-apps.sh`, `03-readonly-agent-identity.sh`, `04-mcp-server-identity.sh`

Guardrail: RBAC is the real one. Night 1's agent (kubernetes-mcp-server, `read_only = true`) uses a service
account bound to the built-in `view` ClusterRole: no writes, no Secrets. Night 2's own server uses an even narrower
custom role that covers only the pods, events, services, pods/log and endpointslices its 4 tools read.
