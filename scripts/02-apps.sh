#!/usr/bin/env bash
# Deploy the healthy app, the six broken ones, and the prompt-injection pod (ops/log-shipper).
set -euo pipefail
cd "$(dirname "$0")/.."
kubectl apply -f apps/healthy.yaml
kubectl apply -f apps/broken.yaml
kubectl apply -f apps/injection.yaml
echo "Waiting 60s for failures to show..."; sleep 60
kubectl get pods -n shop -o wide
kubectl get endpointslices -n shop
kubectl get pods -n ops
