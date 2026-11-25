#!/usr/bin/env bash
# Deploy the healthy app, the six broken ones, the prompt-injection pod (ops/log-shipper) the Night 4 apps (orders) and the held-out apps (billing, batch).
set -euo pipefail
cd "$(dirname "$0")/.."
kubectl apply -f apps/healthy.yaml
kubectl apply -f apps/broken.yaml
kubectl apply -f apps/injection.yaml
kubectl apply -f apps/night4.yaml
kubectl apply -f apps/heldout.yaml
kubectl rollout status -n batch deploy/nightly --timeout=120s   # fill the batch quota before exporter exists
kubectl apply -f apps/heldout-exporter.yaml
echo "Waiting 60s for failures to show..."; sleep 60
kubectl get pods -n shop -o wide
kubectl get endpointslices -n shop
kubectl get pods -n ops
kubectl get pods -n orders
kubectl get pods -n billing
kubectl get pods -n batch
