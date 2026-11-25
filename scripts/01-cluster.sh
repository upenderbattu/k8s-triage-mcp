#!/usr/bin/env bash
# Create the kind cluster and install Prometheus + Grafana.
set -euo pipefail
cd "$(dirname "$0")/.."
kind create cluster --config cluster/kind.yaml
kubectl wait --for=condition=Ready nodes --all --timeout=180s
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
helm repo update >/dev/null
helm upgrade --install kps prometheus-community/kube-prometheus-stack \
  -n monitoring --create-namespace --set grafana.adminPassword=admin --wait --timeout 10m
kubectl get nodes
kubectl get pods -n monitoring
echo "Grafana: kubectl port-forward -n monitoring svc/kps-grafana 3000:80  (admin/admin)"
