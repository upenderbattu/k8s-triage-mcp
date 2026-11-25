#!/usr/bin/env bash
# Read-only service account + a kubeconfig that only has that identity.
# The kubeconfig is written OUTSIDE the repo, to ~/.kube/sre-agent-readonly.
set -euo pipefail
kubectl create namespace sre --dry-run=client -o yaml | kubectl apply -f -
kubectl create serviceaccount sre-agent -n sre --dry-run=client -o yaml | kubectl apply -f -
kubectl create clusterrolebinding sre-agent-view --clusterrole=view \
  --serviceaccount=sre:sre-agent --dry-run=client -o yaml | kubectl apply -f -

echo "can delete pods? (must be no):  $(kubectl auth can-i delete pods --as=system:serviceaccount:sre:sre-agent -n shop || true)"
echo "can list pods?   (must be yes): $(kubectl auth can-i list pods --as=system:serviceaccount:sre:sre-agent -n shop || true)"
echo "can get secrets? (must be no):  $(kubectl auth can-i get secrets --as=system:serviceaccount:sre:sre-agent -n shop || true)"

TOKEN=$(kubectl create token sre-agent -n sre --duration=24h)
SERVER=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
mkdir -p ~/.kube
cat > ~/.kube/sre-agent-readonly <<KCFG
apiVersion: v1
kind: Config
clusters: [{name: sre-lab, cluster: {server: $SERVER, certificate-authority-data: $CA}}]
users: [{name: sre-agent, user: {token: $TOKEN}}]
contexts: [{name: sre-agent, context: {cluster: sre-lab, user: sre-agent}}]
current-context: sre-agent
KCFG
chmod 600 ~/.kube/sre-agent-readonly
echo "--- read with the agent identity (should work):"
KUBECONFIG=~/.kube/sre-agent-readonly kubectl get pods -n shop
echo "--- delete with the agent identity (should be Forbidden):"
KUBECONFIG=~/.kube/sre-agent-readonly kubectl delete pod -n shop -l app=payments --dry-run=server || true
echo "Token expires in 24h. Re-run this script to refresh it."
