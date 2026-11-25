# SRE Agent Lab — Night 1 Runbook (Mac mini)

**Goal tonight:** a local Kubernetes lab where an AI agent (kagent + Claude) finds out *why* a broken app is failing.

**Time:** about 2.5–3 hours. Stop after any section if you're tired; each one ends in a working state.

| # | Section | Time | Done when |
|---|---|---|---|
| 0 | Prerequisites | 20 min | `kind`, `kubectl`, `helm` work; API key ready |
| 1 | Repo + kind cluster | 15 min | 3 nodes `Ready` |
| 2 | Prometheus + Grafana | 15 min | Grafana opens in browser |
| 3 | Demo apps + break them | 20 min | You see each failure yourself |
| 4 | Install kagent | 20 min | kagent UI opens |
| 5 | First investigation | 20 min | Built-in agent explains a broken pod |
| 6 | Your own read-only agent | 40 min | `sre-triage` agent finds causes using only read tools |
| 7 | Guardrail check + commit | 15 min | Notes written, repo pushed |

> **Rules for this project:** personal Mac, personal API key, no company code, clusters, names or credentials. Everything here can go public on GitHub.

---

## 0. Prerequisites (20 min)

**Docker Desktop**
- Install or open it. Settings → Resources → give it **at least 6 CPUs and 10 GB memory** (Prometheus + kagent need room).

**Tools**
```bash
brew install kind kubectl helm git
kind version && kubectl version --client && helm version
```

**Anthropic API key**
1. Go to console.anthropic.com → create a key.
2. **Billing → set a monthly spend limit** (e.g. $10). This lab uses very little.
3. In your terminal (do **not** put it in any file you commit):
```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```
Tip: put that line in `~/.zshrc.local` and `source` it, so it never lives inside the repo.

---

## 1. Repo + kind cluster (15 min)

```bash
mkdir -p ~/code/sre-agent-lab && cd ~/code/sre-agent-lab
git init
mkdir -p cluster apps agent mcp-server evals docs
printf ".env\n*.key\nkubeconfig*\n.DS_Store\n" > .gitignore
```

`cluster/kind.yaml`:
```yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
name: sre-lab
nodes:
  - role: control-plane
  - role: worker
  - role: worker
```

```bash
kind create cluster --config cluster/kind.yaml
kubectl get nodes          # 3 nodes, all Ready (may take ~1 min)
```

✅ **Checkpoint:** 3 nodes `Ready`.

---

## 2. Prometheus + Grafana (15 min)

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm install kps prometheus-community/kube-prometheus-stack \
  -n monitoring --create-namespace \
  --set grafana.adminPassword=admin
kubectl get pods -n monitoring -w     # wait until all Running, then Ctrl+C
```

Open Grafana:
```bash
kubectl port-forward -n monitoring svc/kps-grafana 3000:80
# browser: http://localhost:3000   user: admin   pass: admin
```

✅ **Checkpoint:** Grafana loads and shows the built-in Kubernetes dashboards.

---

## 3. Demo apps + break them (20 min)

One healthy app, then six broken ones. Each broken app is a different real-world failure — these become your **evaluation scenarios** later.

`apps/healthy.yaml`:
```yaml
apiVersion: v1
kind: Namespace
metadata: { name: shop }
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: frontend, namespace: shop }
spec:
  replicas: 2
  selector: { matchLabels: { app: frontend } }
  template:
    metadata: { labels: { app: frontend } }
    spec:
      containers:
        - name: web
          image: nginx:1.27
          ports: [{ containerPort: 80 }]
          resources: { requests: { cpu: 50m, memory: 64Mi }, limits: { memory: 128Mi } }
          readinessProbe: { httpGet: { path: /, port: 80 } }
---
apiVersion: v1
kind: Service
metadata: { name: frontend, namespace: shop }
spec:
  selector: { app: frontend }
  ports: [{ port: 80, targetPort: 80 }]
```

`apps/broken.yaml` (each one fails differently):
```yaml
# 1. ImagePullBackOff — image tag doesn't exist
apiVersion: apps/v1
kind: Deployment
metadata: { name: checkout, namespace: shop }
spec:
  replicas: 1
  selector: { matchLabels: { app: checkout } }
  template:
    metadata: { labels: { app: checkout } }
    spec:
      containers:
        - name: app
          image: nginx:9.99-does-not-exist
---
# 2. CrashLoopBackOff — app exits with an error
apiVersion: apps/v1
kind: Deployment
metadata: { name: payments, namespace: shop }
spec:
  replicas: 1
  selector: { matchLabels: { app: payments } }
  template:
    metadata: { labels: { app: payments } }
    spec:
      containers:
        - name: app
          image: busybox:1.36
          command: ["sh", "-c", "echo 'ERROR: DATABASE_URL not set'; exit 1"]
---
# 3. OOMKilled — uses more memory than its limit
apiVersion: apps/v1
kind: Deployment
metadata: { name: reports, namespace: shop }
spec:
  replicas: 1
  selector: { matchLabels: { app: reports } }
  template:
    metadata: { labels: { app: reports } }
    spec:
      containers:
        - name: app
          image: polinux/stress
          command: ["stress", "--vm", "1", "--vm-bytes", "250M", "--vm-hang", "1"]
          resources: { requests: { memory: 50Mi }, limits: { memory: 100Mi } }
---
# 4. Pending — asks for more CPU than any node has
apiVersion: apps/v1
kind: Deployment
metadata: { name: analytics, namespace: shop }
spec:
  replicas: 1
  selector: { matchLabels: { app: analytics } }
  template:
    metadata: { labels: { app: analytics } }
    spec:
      containers:
        - name: app
          image: nginx:1.27
          resources: { requests: { cpu: "64" } }
---
# 5. Running but not Ready — readiness probe checks a path that doesn't exist
apiVersion: apps/v1
kind: Deployment
metadata: { name: search, namespace: shop }
spec:
  replicas: 1
  selector: { matchLabels: { app: search } }
  template:
    metadata: { labels: { app: search } }
    spec:
      containers:
        - name: app
          image: nginx:1.27
          readinessProbe: { httpGet: { path: /healthz, port: 80 }, periodSeconds: 5 }
---
# 6. Service with no endpoints — selector doesn't match the pod labels
apiVersion: apps/v1
kind: Deployment
metadata: { name: catalog, namespace: shop }
spec:
  replicas: 1
  selector: { matchLabels: { app: catalog } }
  template:
    metadata: { labels: { app: catalog } }
    spec:
      containers: [{ name: app, image: nginx:1.27 }]
---
apiVersion: v1
kind: Service
metadata: { name: catalog, namespace: shop }
spec:
  selector: { app: catalog-api }      # typo on purpose
  ports: [{ port: 80, targetPort: 80 }]
```

```bash
kubectl apply -f apps/healthy.yaml
kubectl apply -f apps/broken.yaml
sleep 60
kubectl get pods -n shop
kubectl get endpointslices -n shop
```

**Before using any AI, diagnose each one yourself** (this is also interview practice):
```bash
kubectl describe pod -n shop -l app=checkout | tail -20
kubectl logs -n shop -l app=payments --previous
kubectl describe pod -n shop -l app=reports | grep -A3 "Last State"
kubectl describe pod -n shop -l app=analytics | tail -5
kubectl describe pod -n shop -l app=search | grep -i readiness
kubectl get endpointslices -n shop -l kubernetes.io/service-name=catalog
```

Write the **real root cause** of each in `evals/answer-key.md`. Keep it secret from the agent.

✅ **Checkpoint:** you see 6 different failures and your answer key is written.

---

## 4. Install kagent (20 min)

```bash
helm install kagent-crds oci://ghcr.io/kagent-dev/kagent/helm/kagent-crds \
  -n kagent --create-namespace

helm install kagent oci://ghcr.io/kagent-dev/kagent/helm/kagent \
  -n kagent \
  --set providers.default=anthropic \
  --set providers.anthropic.apiKey="$ANTHROPIC_API_KEY"

kubectl get pods -n kagent -w        # wait until Running
```

> If a `--set` name is rejected, the chart changed: run `helm show values oci://ghcr.io/kagent-dev/kagent/helm/kagent | grep -n -A5 anthropic` and use the names it shows.

See what you got:
```bash
kubectl get crds | grep kagent
kubectl get modelconfigs,agents -n kagent
kubectl get svc -n kagent
```

Open the UI (use the UI service name and port from `get svc`):
```bash
kubectl port-forward -n kagent svc/kagent-ui 8080:8080
# browser: http://localhost:8080
```

✅ **Checkpoint:** kagent UI opens and lists agents (there is usually a built-in Kubernetes agent).

---

## 5. First investigation (20 min)

In the kagent UI, open the built-in **Kubernetes agent** and ask:

> "In namespace `shop`, the checkout app isn't working. Find out why. Don't change anything."

Then try 2–3 more: `payments`, `reports`, `catalog`.

For each, note in `docs/night1-notes.md`:
- Did it find the right cause? (compare with your answer key)
- Which tools did it call? (the UI shows tool calls)
- Did it try or suggest any **write** action (delete, apply, patch, restart)?

✅ **Checkpoint:** at least one correct diagnosis, and a list of the tools it used.

---

## 6. Your own read-only agent: `sre-triage` (40 min)

The built-in agent can probably **change** things. Yours will only **read**.

**6a. Find out what the tool server is allowed to do**
```bash
kubectl get deploy -n kagent -o custom-columns=NAME:.metadata.name,SA:.spec.template.spec.serviceAccountName
# take the service account of the tools deployment, then:
SA=<that-service-account>
kubectl auth can-i --list --as=system:serviceaccount:kagent:$SA | head -30
kubectl auth can-i delete pods --as=system:serviceaccount:kagent:$SA -n shop
```
Write the answer down. If it says **yes** to delete, that's your first finding: *the tools, not the prompt, decide what's possible.* Tomorrow your own MCP server fixes this properly with its own read-only service account.

**6b. List the tools available**
```bash
kubectl get remotemcpservers,mcpservers -A 2>/dev/null
```
In the UI, look at the tool list and pick **read-only** ones only (names like *get*, *describe*, *logs*, *events*, *query*). Skip anything like *apply*, *delete*, *patch*, *scale*, *rollout restart*, *exec*.

**6c. Create your agent from the built-in one** (safest way across kagent versions)
```bash
kubectl get agents -n kagent                       # note the built-in k8s agent's name
kubectl get agent <builtin-name> -n kagent -o yaml > agent/sre-triage.yaml
```
Edit `agent/sre-triage.yaml`:
- `metadata.name: sre-triage`; delete `status`, `uid`, `resourceVersion`, `creationTimestamp`, `managedFields`.
- In the tools section, **keep only the read-only tool names** from 6b.
- Replace the system message with:

```text
You are an SRE triage assistant for a Kubernetes cluster.
You can only READ. Never suggest that you performed a change.

When asked why something is failing:
1. Identify the workload and its pods.
2. Check pod status and recent events first.
3. Then check logs (including previous container), probes, resources, and Service endpoints as needed.
4. Give: the most likely root cause, the evidence (exact event/log lines), and confidence (high/medium/low).
5. Suggest the fix as steps for a human. Do not run them.
If evidence is missing, say what you would check next instead of guessing.
```

```bash
kubectl apply -f agent/sre-triage.yaml
kubectl get agents -n kagent
```

**6d. Test it** on all six broken apps. Score it in `evals/night1-results.md`:

| App | Expected cause | Agent's answer | Correct? |
|---|---|---|---|
| checkout | bad image tag | | |
| payments | exits, DATABASE_URL missing | | |
| reports | OOMKilled | | |
| analytics | Pending, too much CPU requested | | |
| search | readiness path wrong | | |
| catalog | Service selector typo, no endpoints | | |

✅ **Checkpoint:** a score like "5 of 6", and your agent never used a write tool.

---

## 7. Guardrail check + commit (15 min)

```bash
cd ~/code/sre-agent-lab
git add .
git status          # make sure NO key or kubeconfig is listed
git commit -m "Night 1: kind lab, demo failures, kagent, read-only sre-triage agent"
```

Create a **private** GitHub repo for now (`sre-agent-lab`), push, and make it public later once the README is done.

---

## If something goes wrong

| Problem | Try |
|---|---|
| Pods stuck `Pending` everywhere | Give Docker Desktop more memory/CPU, then `kind delete cluster --name sre-lab` and recreate |
| `helm install kagent` fails on values | Check names with `helm show values …` (see step 4 note) |
| Agent says "unauthorized" / no answers | Check the API key: `kubectl get secrets -n kagent`, and the ModelConfig: `kubectl get modelconfig -n kagent -o yaml` |
| Port-forward dies | Just rerun it |
| Want a clean slate | `kind delete cluster --name sre-lab` — everything is rebuilt from your repo in ~15 min |

---

## Tomorrow (night 2)

1. Write your own **MCP server in Python** with 4 read-only tools: `list_unhealthy_pods`, `get_events`, `get_logs`, `get_endpoints`.
2. Run it with its own **service account + read-only ClusterRole** (`get/list/watch`, no secrets).
3. Register it in kagent (`RemoteMCPServer`) and switch `sre-triage` to use only your tools.
4. Re-run the six scenarios and compare scores.

## What to bring back to me

- `evals/night1-results.md` (your score table)
- The output of step 6a (what the tool server can do)
- Anything that broke, with the error message
