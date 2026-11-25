# SRE Agent Lab

A local Kubernetes lab for an AI SRE triage agent that can **read but never change** the cluster.

- `cluster/` – kind cluster (1 control plane, 2 workers)
- `apps/` – one healthy app and six deliberately broken ones (the evaluation scenarios)
- `agent/` – triage prompt and Claude Desktop MCP config example
- `evals/` – answer key and results
- `scripts/` – run in order: `01-cluster.sh`, `02-apps.sh`, `03-readonly-agent-identity.sh`

Guardrail: the agent uses a service account bound to the built-in `view` ClusterRole
(no writes, no Secrets). The MCP server's `--read-only` flag is a second layer; RBAC is the real one.
