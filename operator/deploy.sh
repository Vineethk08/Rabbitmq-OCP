#!/usr/bin/env bash
# Deploy or update the operator-managed RabbitMQ cluster in the current OpenShift project.
# Safe to re-run. Run install-operators.sh first (once per cluster, as cluster-admin).
set -euo pipefail
cd "$(dirname "$0")"

if ! oc get crd rabbitmqclusters.rabbitmq.com >/dev/null 2>&1; then
  echo "The RabbitMQ Cluster Operator isn't installed. Run operator/install-operators.sh as cluster-admin first." >&2
  exit 1
fi
if oc get statefulset rabbitmq-node >/dev/null 2>&1; then
  echo "This project already runs the plain setup (../deploy.sh). Both use the name rabbitmq-cluster." >&2
  echo "Use another project (oc new-project <name>) or remove the plain setup first." >&2
  exit 1
fi

# 1. The cluster. The operator creates the pods, disks, services, Erlang cookie and admin login.
oc apply -f cluster.yaml
echo "Waiting for 3 nodes (first time: a few minutes)..."
oc wait rabbitmqcluster/rabbitmq-cluster --for=condition=AllReplicasReady --timeout=15m

# 2. Queues, users and policies (only if the Topology Operator is installed)
if oc get crd queues.rabbitmq.com >/dev/null 2>&1; then
  oc apply -f topology.yaml
else
  echo "Messaging Topology Operator not installed: skipping topology.yaml"
fi

# 3. The always-on signal generator
oc apply -f load-generator.yaml

echo
echo "UI:       https://$(oc get route rabbitmq-cluster -o jsonpath='{.spec.host}')"
echo "Username: $(oc get secret rabbitmq-cluster-default-user -o jsonpath='{.data.username}' | base64 -d)"
echo "Password: $(oc get secret rabbitmq-cluster-default-user -o jsonpath='{.data.password}' | base64 -d)"
