#!/usr/bin/env bash
# Least-privilege identity for our own MCP server (mcp-server/).
# Tighter than the built-in `view` role: only what the tools need.
# The kubeconfig is written OUTSIDE the repo, to ~/.kube/triage-mcp-readonly.
# Works on any cluster: it uses your current kubectl context, which needs rights to create a
# namespace, a ServiceAccount, a ClusterRole and a ClusterRoleBinding.
#   TOKEN_TTL=8h       token lifetime (default 24h; the API server may cap it)
#   CHECK_NS=default   namespace used for the permission checks (default: shop, or default if it doesn't exist)
set -euo pipefail
SA=triage-mcp; NS=sre; ROLE=sre-triage-readonly
KCFG=~/.kube/triage-mcp-readonly
TOKEN_TTL=${TOKEN_TTL:-24h}
if [ -z "${CHECK_NS:-}" ]; then
  kubectl get namespace shop >/dev/null 2>&1 && CHECK_NS=shop || CHECK_NS=default
fi
AS="system:serviceaccount:$NS:$SA"

kubectl create namespace $NS --dry-run=client -o yaml | kubectl apply -f -
kubectl create serviceaccount $SA -n $NS --dry-run=client -o yaml | kubectl apply -f -

kubectl apply -f - <<YAML
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: $ROLE
rules:
  - apiGroups: [""]
    resources: ["pods", "events", "services"]
    verbs: ["get", "list"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  - apiGroups: ["discovery.k8s.io"]
    resources: ["endpointslices"]
    verbs: ["list"]
  - apiGroups: ["networking.k8s.io"]
    resources: ["networkpolicies"]
    verbs: ["list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: $SA-$ROLE
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: $ROLE }
subjects: [{ kind: ServiceAccount, name: $SA, namespace: $NS }]
YAML

check() {  # check <expected yes|no> <verb> <resource>
  got=$(kubectl auth can-i "$2" "$3" --as="$AS" -n "$CHECK_NS" 2>/dev/null || true)
  [ "$got" = "$1" ] && mark=OK || mark=FAIL
  printf '  %-4s %-6s %-41s -> %-3s (want %s)\n' "$mark" "$2" "$3" "$got" "$1"
}
echo "--- permission checks for $AS:"
check yes list pods
check yes get  pods/log
check yes list events
check yes get  services
check yes list endpointslices.discovery.k8s.io
check yes list networkpolicies.networking.k8s.io
check no  delete pods
check no  create pods/exec
check no  get  secrets
check no  list configmaps
check no  list deployments.apps
check no  watch pods
check no  create networkpolicies.networking.k8s.io
check no  delete networkpolicies.networking.k8s.io

TOKEN=$(kubectl create token $SA -n $NS --duration="$TOKEN_TTL")
SERVER=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
mkdir -p ~/.kube
( umask 077
cat > $KCFG <<KUBECONFIG
apiVersion: v1
kind: Config
clusters: [{name: sre-lab, cluster: {server: $SERVER, certificate-authority-data: $CA}}]
users: [{name: $SA, user: {token: $TOKEN}}]
contexts: [{name: $SA, context: {cluster: sre-lab, user: $SA}}]
current-context: $SA
KUBECONFIG
)
echo "--- wrote $KCFG (token valid $TOKEN_TTL; re-run this script to refresh)"
KUBECONFIG=$KCFG kubectl get pods -A --no-headers | wc -l | xargs echo "  pods visible cluster-wide:"
