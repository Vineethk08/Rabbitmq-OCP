#!/usr/bin/env bash
# Deploy or update RabbitMQ in the current OpenShift project. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"

# 1. Build the image (first time only)
oc apply -f openshift/build.yaml
oc get istag rabbitmq-ocp:4.1.6 >/dev/null 2>&1 || oc start-build rabbitmq-ocp --from-dir=. --follow

# 2. Admin login + Erlang cookie: random values, created on the first run only
if ! oc get secret rabbitmq-secret >/dev/null 2>&1; then
  oc create secret generic rabbitmq-secret \
    --from-literal=username=admin \
    --from-literal=password="$(openssl rand -hex 12)" \
    --from-literal=erlang-cookie="$(openssl rand -hex 32)"
  oc label secret rabbitmq-secret app=rabbitmq
fi

# 3. The cluster
oc apply -f openshift/
oc rollout status statefulset/rabbitmq-node --timeout=10m

echo
echo "UI:       https://$(oc get route rabbitmq-cluster -o jsonpath='{.spec.host}')"
echo "Username: admin"
echo "Password: $(oc get secret rabbitmq-secret -o jsonpath='{.data.password}' | base64 -d)"
