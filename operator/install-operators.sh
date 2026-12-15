#!/usr/bin/env bash
# One-time install of the RabbitMQ operators, for the whole cluster. Needs cluster-admin.
# Safe to re-run. Versions are pinned: change them here to upgrade.
set -euo pipefail

CERT_MANAGER=v1.21.3          # required by both operators for their webhooks
CLUSTER_OPERATOR=v2.23.3      # creates and runs RabbitMQ clusters (RabbitmqCluster)
TOPOLOGY_OPERATOR=v1.20.6     # manages queues, users, policies as YAML (Queue, User, Policy...)

if ! oc auth can-i create customresourcedefinitions >/dev/null 2>&1; then
  echo "You need cluster-admin to install operators. This doesn't work on the Developer Sandbox." >&2
  exit 1
fi

# 1. cert-manager (skipped if the cluster already has it, e.g. Red Hat's cert-manager operator)
if oc get crd certificates.cert-manager.io >/dev/null 2>&1; then
  echo "cert-manager is already installed"
else
  oc apply -f "https://github.com/cert-manager/cert-manager/releases/download/$CERT_MANAGER/cert-manager.yaml"
  oc -n cert-manager wait deployment --all --for=condition=Available --timeout=5m
fi

# 2. Cluster Operator (namespace rabbitmq-system)
oc apply -f "https://github.com/rabbitmq/cluster-operator/releases/download/$CLUSTER_OPERATOR/cluster-operator.yml"
oc -n rabbitmq-system rollout status deployment/rabbitmq-cluster-operator --timeout=5m

# 3. Messaging Topology Operator (same namespace)
oc apply -f "https://github.com/rabbitmq/messaging-topology-operator/releases/download/$TOPOLOGY_OPERATOR/messaging-topology-operator-with-certmanager.yaml"
oc -n rabbitmq-system rollout status deployment/messaging-topology-operator --timeout=5m

echo
echo "Operators installed. Next, in the project you want the cluster in: operator/deploy.sh"
