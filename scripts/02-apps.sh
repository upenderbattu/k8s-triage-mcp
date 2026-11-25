#!/usr/bin/env bash
# Deploy the healthy app and the six broken ones.
set -euo pipefail
cd "$(dirname "$0")/.."
kubectl apply -f apps/healthy.yaml
kubectl apply -f apps/broken.yaml
echo "Waiting 60s for failures to show..."; sleep 60
kubectl get pods -n shop -o wide
kubectl get endpointslices -n shop
