# k8s-triage-mcp

A small, read-only Kubernetes triage MCP server in Python (MCP SDK 2.x, `MCPServer`).

| Tool | What it returns |
|---|---|
| `list_unhealthy_pods(namespace?)` | Pods that aren't Running+Ready, with waiting/terminated reasons, exit codes, restarts and scheduler messages |
| `list_services_without_endpoints(namespace?)` | Services with a selector but no ready endpoints, with near-miss pods for typos. It catches Service failures in front of healthy pods |
| `get_events(namespace, name_prefix?, warnings_only?, limit?)` | Newest-first events; `name_prefix="payments"` covers the Deployment, its ReplicaSets and its pods |
| `get_logs(namespace, pod, container?, previous?, tail_lines?)` | Log tail (max 200 lines / 64 KiB); falls back to the current container if the previous one is gone |
| `get_endpoints(namespace, service)` | Selector, ports, ready/not-ready endpoints, matching pods, and near-miss pods for selector typos |

The two `list_*` tools are for discovery; the other three are for drilling into a problem. Every tool is annotated `readOnlyHint: true, destructiveHint: false`.

## Guardrails, weakest to strongest

1. **No write code.** The server only calls `list`, `get` and `read_log`. It never returns pod specs or env vars.
2. **Optional namespace allowlist.** Set `TRIAGE_ALLOWED_NAMESPACES=shop,default`.
3. **RBAC.** `scripts/04-mcp-server-identity.sh` creates the `triage-mcp` service account with a ClusterRole that grants
   only `get/list` on pods, events and services, `get` on `pods/log`, and `list` on endpointslices. It gets no Secrets, ConfigMaps,
   Deployments, `watch` or `exec`. This layer holds even if the code has a bug.

Log and event text comes from workloads and is untrusted, so the server tells the model to treat it as data.

## Run

```bash
bash ../scripts/04-mcp-server-identity.sh          # identity + ~/.kube/triage-mcp-readonly (24h token)
uv run pytest -q                                   # unit tests, no cluster needed
KUBECONFIG=~/.kube/triage-mcp-readonly uv run k8s-triage-mcp   # stdio server
```

For Claude Desktop, see the `k8s-triage` entry in `../agent/claude_desktop_config.example.json`.
