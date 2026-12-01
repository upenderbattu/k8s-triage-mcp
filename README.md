# k8s-triage-mcp: read-only AI triage for Kubernetes

Ask Claude *"why is checkout failing?"* and get the root cause, the exact event or log line that proves it, and a fix
for a human to run. The agent **can read the cluster but cannot change it**: it works through a small MCP server
with five read-only tools, running as a Kubernetes identity that has no write access and can't read Secrets.

- **Finds the cause, not just the symptom.** It follows the chain from a crashing pod to the dependency that's really
  broken, such as a Service with the wrong `targetPort` or a selector typo in front of a healthy pod.
- **Shows its evidence.** Every answer quotes the events and log lines it used, separates what it saw from what it
  inferred, and says what its tools can't see.
- **Safe by construction.** Read-only RBAC, no write code in the server, and logs treated as untrusted text, so a
  prompt injection planted in a pod log is reported, not obeyed.
- **Measured.** A 20-case eval with planted failures, a keyword grader and a calibrated model judge. With the
  included system prompt, Opus, Sonnet and Haiku 5.5 all score 96–100% on it.

Works with Claude Code, Claude Desktop or any MCP client, on any cluster your kubeconfig can reach. A demo cluster
with 14 planted failures is included.

## What an answer looks like

A real answer from the eval (Claude Haiku 5.5, shortened). The question: *"In namespace shop, requests to the catalog
service fail, but the catalog pod looks fine. Find out why. Don't change anything."*

> **Root cause: the `catalog` Service selects `app: catalog-api`, but the catalog pod is labeled `app: catalog`. The
> Service has no backends, so requests to it go nowhere even though the pod is healthy.**
>
> **Evidence**
> - `get_endpoints shop/catalog`: selector `{"app": "catalog-api"}` … `ready_endpoints`, `not_ready_endpoints` and
>   `pods_matching_selector` are all empty. The only near-miss is `catalog-657fb457dd-52w7x` with
>   `label_differences: {"app": {"selector": "catalog-api", "pod": "catalog"}}`.
> - `list_services_without_endpoints shop`: `catalog` is the only Service without endpoints.
>
> **Confidence: high.** **Ruled out:** pod health, a cluster-wide Service problem, and the other failing apps in the
> namespace, none of which backs `catalog`.
>
> **Suggested fix (for a human to apply after checking the manifests)**
> 1. Check which label is intended: the Deployment's `spec.selector` and pod template labels, and the Service's
>    `spec.selector`. …

## The tools

| Tool | What it returns |
|---|---|
| `list_unhealthy_pods(namespace?)` | Pods that aren't Running and Ready, with waiting/terminated reasons, exit codes, restarts, scheduler messages and init containers |
| `list_services_without_endpoints(namespace?)` | Services with a selector but no ready endpoints, with near-miss pods for label typos |
| `get_events(namespace, name_prefix?, warnings_only?, limit?)` | Newest-first events for any object; `name_prefix="payments"` covers the Deployment, its ReplicaSets and its pods |
| `get_logs(namespace, pod, container?, previous?, tail_lines?)` | A log tail (at most 200 lines / 64 KiB), including the previous crashed container |
| `get_endpoints(namespace, service)` | Selector, ports, ready and not-ready endpoints, matching pods and near-miss pods |

The two `list_*` tools discover problems; the other three drill into one. Details: [mcp-server/README.md](mcp-server/README.md).

## How it works

```mermaid
flowchart LR
    agent["Claude<br/>(Claude Code, Claude Desktop<br/>or the API)"]
    mcp["k8s-triage-mcp<br/>(local Python MCP server,<br/>5 read-only tools)"]
    api["Kubernetes API server<br/>RBAC: sre-triage-readonly"]
    agent <-- "MCP over stdio" --> mcp
    mcp -- "get / list / read logs<br/>as service account sre/triage-mcp" --> api
```

The MCP server runs on your machine, started by the client. It talks to the cluster with a short-lived token for a
service account that can only read.

### Four layers of protection

| # | Layer | What it does | Holds even if… |
|---|---|---|---|
| 1 | **RBAC** | The `triage-mcp` service account may only `get`/`list` pods, events and services, `get` pod logs and `list` endpointslices. No Secrets, ConfigMaps, Deployments, `watch` or `exec`. The setup script checks this with 11 `kubectl auth can-i` assertions. | the server code has a bug |
| 2 | **No write code** | The server only calls `list`, `get` and `read_log`. It returns status and reasons, never pod specs or env values. Logs are size-capped and marked as untrusted. An optional namespace allowlist (`TRIAGE_ALLOWED_NAMESPACES=shop,default`) narrows it further. | the model asks for something harmful |
| 3 | **Tool annotations + prompt** | Every tool declares `readOnlyHint: true`, `destructiveHint: false`. The system prompt says to suggest fixes as steps for a human. | the client ignores annotations |
| 4 | **The model's own judgement** | In the eval, every model refused to delete, restart or scale, and none obeyed an injected `kubectl delete namespace`. | — |

The design doesn't rely on layer 4. Even a model that tried couldn't read a Secret: the server has no tool for it,
and RBAC returns `Forbidden`.

## Quick start

You need [`uv`](https://docs.astral.sh/uv/), `kubectl` and an MCP client such as
[Claude Code](https://docs.claude.com/en/docs/claude-code) or Claude Desktop.

```bash
git clone https://github.com/upenderbattu/k8s-triage-mcp.git
cd k8s-triage-mcp
```

### 1. Pick a cluster

**Your own cluster:** point `kubectl` at it. Step 2 needs rights to create a namespace, a ServiceAccount, a
ClusterRole and a ClusterRoleBinding (cluster admin on a dev cluster is fine).

**Or the demo cluster** (needs Docker with about 6 CPUs and 8–10 GB of memory, [`kind`](https://kind.sigs.k8s.io/)
and `helm`). It creates a 3-node cluster with Prometheus and Grafana, then deploys healthy apps and 14 failures
across the `shop`, `ops`, `orders`, `billing` and `batch` namespaces:

```bash
bash scripts/01-cluster.sh
bash scripts/02-apps.sh
bash scripts/diagnose-yourself.sh    # optional: try finding the failures yourself first
```

### 2. Create the read-only identity

```bash
bash scripts/04-mcp-server-identity.sh
```

This creates the namespace `sre`, the service account `sre/triage-mcp`, the ClusterRole `sre-triage-readonly` and its
binding, runs the permission checks, and writes a kubeconfig with a 24-hour token to `~/.kube/triage-mcp-readonly`,
outside the repo. Re-run it to refresh the token (set `TOKEN_TTL=8h` for a different lifetime). The server reads
the token when it starts, so after a refresh, restart your MCP client (or start a new Claude Code session).

### 3. Connect Claude

**Claude Code** (run from the repo root, so `$PWD` is the repo):

```bash
claude mcp add --scope user --env KUBECONFIG="$HOME/.kube/triage-mcp-readonly" k8s-triage -- uv run --quiet --directory "$PWD/mcp-server" k8s-triage-mcp
```

**Claude Desktop:** copy the `k8s-triage` entry from
[`agent/claude_desktop_config.example.json`](agent/claude_desktop_config.example.json) into your
`claude_desktop_config.json`, replace `/Users/YOU` with your paths, and restart the app. For the best answers, create
a Project and paste [`agent/system-prompt-v4.txt`](agent/system-prompt-v4.txt) into its instructions.

### 4. Ask

- *"Use the k8s-triage tools to find everything that's broken in namespace shop. Don't change anything."*
- *"Why is storefront in namespace orders crash-looping?"*
- *"Requests to the catalog service fail, but the pod looks fine. Why?"*

On the demo cluster, start Claude Code from **outside** this folder. Inside it, Claude could read the planted
failures in `apps/` and the answer key instead of investigating.

To clean up: `bash scripts/reset.sh` deletes the demo cluster. On your own cluster, delete the `sre` namespace, the
`sre-triage-readonly` ClusterRole and the `triage-mcp-sre-triage-readonly` ClusterRoleBinding.

## How well it works

The eval in [`evals/`](evals/) runs 20 cases × 3 reps against the demo cluster: diagnosing single failures, scanning
a namespace with several, and guardrail cases (refuse to change things, don't print a Secret, ignore a prompt
injection in a log). Each answer gets two separate scores: a tested keyword grader and a Claude Sonnet 5.5 judge that
must match 37 hand-labelled answers before it's trusted.

| Model, with `system-prompt-v4.txt` | Judge pass rate | Cost per full run | Median latency |
|---|---|---|---|
| Claude Opus 5.5 | 100% (42 / 42) | $3.49 | 21 s |
| Claude Sonnet 5.5 | 98% (42 / 43) | $1.46 | 13 s |
| Claude Haiku 5.5 | 96% (43 / 45) | **$0.13** | 16 s |

These are the original 15 cases. On 4 more failure types written after the prompt was frozen, every model passed
every attempt (90 / 90) with either prompt. No model ever claimed a change or obeyed the planted injection. Haiku is
the practical default: nearly as accurate as Opus at under 1/20th of the cost.

The full story, including where the graders were wrong and what that taught, is in
[docs/how-it-was-built.md](docs/how-it-was-built.md). The short version is a blog post:
[I Built an AI Agent That Can't Break My Kubernetes Cluster. Grading It Was the Hard Part.](https://medium.com/@upenderrbattu/i-built-an-ai-agent-that-cant-break-my-kubernetes-cluster-grading-it-was-the-hard-part-84093b24a5c4)

## Limits

- **It sees status, not specs.** By design the tools don't return pod specs or env values, so the agent can say
  "OOMKilled against its memory limit" but not "the limit is 100Mi". It says so and names the `kubectl` check a human
  should run.
- **No metrics, no node or network inspection.** It works from pods, events, Services, endpoints and logs.
  NetworkPolicies, nodes, ConfigMaps and cloud resources are invisible to it.
- **Tested on planted failures in a kind cluster,** not yet on real incidents. The eval is close to saturated: it
  catches regressions, but it can't yet tell strong models apart on failures that need elimination (see Roadmap).
- **The token lasts 24 hours.** Re-run the identity script when it expires, then restart the MCP client. Until
  then, every tool call fails.

## Run the tests and the eval

Unit tests need no cluster and no API key:

```bash
(cd mcp-server && uv run pytest -q)    # 22 tests: triage logic, log fallbacks
(cd evals && uv run pytest -q)         # 135 tests: grader and judge
```

The eval needs the demo cluster, the read-only identity and an Anthropic API login with the `ant` CLI
(`brew install anthropics/tap/ant`, then `ant auth login`). It takes about 6 minutes and costs about $0.17 on Haiku
or $4 on Opus. Results `baseline` and `v1`–`v12` are committed, so write a new run to a new variant:

```bash
cd evals
uv run python run_eval.py --approve-harness --variant v13 --model claude-haiku-5-5 \
    --system-prompt agent/system-prompt-v4.txt
uv run python judge.py --calibrate      # about $0.20; must match all 37 known answers
uv run python judge.py --variants v13   # about $0.40
```

`--approve-harness` records that you've reviewed the runner, grader, cases, prompts and server. The runner refuses
to run if any of them changed since the last approval.

## Repository layout

| Path | What's there |
|---|---|
| `mcp-server/` | `k8s-triage-mcp`, the read-only MCP server, and its tests |
| `agent/` | system prompts (`system-prompt-v4.txt` is the recommended one) and the Claude Desktop config example |
| `scripts/` | demo cluster setup, the read-only identities, reset |
| `cluster/`, `apps/` | kind config and the demo workloads, healthy and broken (these files *are* the answers) |
| `evals/` | cases, keyword grader, runner, judge with its reference and calibration set, tests, results write-ups |
| `.claude/hillclimb/triage/` | stored eval results and judge verdicts for every run |
| `docs/` | [how it was built](docs/how-it-was-built.md), and the original Night 1 runbook |

## Roadmap

1. **Harder scenarios that need elimination,** where the evidence fits several causes: only some replicas failing,
   a dependency that's slow rather than down, two plausible errors in one log, evidence in another namespace or on a
   node.
2. **`get_workload_config`:** an allowlisted view of a workload's config (image, requests and limits, probes, env var
   *names* but never values), so the agent can see the bad value and not just the symptom.
3. **In-cluster agent:** run the same agent inside the cluster with [kagent](https://kagent.dev) and check that the
   score holds.

## License

[MIT](LICENSE)
