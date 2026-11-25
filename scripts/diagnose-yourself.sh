#!/usr/bin/env bash
# Look at each failure yourself BEFORE asking the agent. Write causes in evals/answer-key.md.
set -uo pipefail
for app in checkout payments reports analytics search; do
  echo "================ $app"
  kubectl get pods -n shop -l app=$app
  kubectl describe pod -n shop -l app=$app | sed -n '/State:/,/Ready:/p;/Events:/,$p' | tail -15
done
echo "================ payments (logs: previous container, else current)"
kubectl logs -n shop deploy/payments --previous --tail=5 2>/dev/null || kubectl logs -n shop deploy/payments --tail=5; echo
echo "================ catalog endpoints"; kubectl get endpointslices -n shop -l kubernetes.io/service-name=catalog
