#!/usr/bin/env bash
# Proves the security rules on the live cluster, using a temporary pod that removes itself:
#   1. netlink-poller can't publish call signals          (expect: PASS ... 403 ACCESS_REFUSED)
#   2. netlink-poller can't pretend to be sip-event-feed   (expect: PASS ... 406 PRECONDITION_FAILED)
#   3. an invalid message ends up in signals.dead-letter   (expect: dead-letter count goes up by 1)
set -euo pipefail
cd "$(dirname "$0")"

NS=$(oc project -q)
IMG="image-registry.openshift-image-registry.svc:5000/$NS/signal-services:latest"

# Runs tests/security_check.py in a throwaway pod with the given login secret mounted
run_check() {
  local check=$1 secret=$2 items=$3
  oc delete pod security-check --ignore-not-found --wait=true >/dev/null
  oc run security-check --rm -i --restart=Never --quiet --pod-running-timeout=3m --image="$IMG" --overrides='{
    "spec": {"automountServiceAccountToken": false,
      "containers": [{"name": "security-check", "image": "'"$IMG"'", "stdin": true, "stdinOnce": true,
        "command": ["python", "-"],
        "env": [{"name": "AMQP_HOST", "value": "rabbitmq-cluster.'"$NS"'.svc"}, {"name": "CHECK", "value": "'"$check"'"}],
        "securityContext": {"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true, "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "creds", "mountPath": "/var/run/secrets/amqp", "readOnly": true},
                         {"name": "ca", "mountPath": "/var/run/secrets/rabbitmq-ca", "readOnly": true}]}],
      "volumes": [{"name": "creds", "secret": {"secretName": "'"$secret"'"'"$items"'}},
                  {"name": "ca", "configMap": {"name": "signals-service-ca"}}]}}' \
    < tests/security_check.py 2>&1 | grep -v '^{'
}

dead_letters() {
  oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_queues -p signals name messages \
    | awk '$1=="signals.dead-letter"{print $2}'
}

echo "== Checks 1 and 2: logged in as netlink-poller"
run_check spoof amqp-netlink-poller ""

echo
echo "== Check 3: an invalid message (sent as admin)"
before=$(dead_letters)
run_check invalid rabbitmq-secret ', "items": [{"key": "username", "path": "username"}, {"key": "password", "path": "password"}]'
sleep 5   # give signal-analyzer a moment to reject it
after=$(dead_letters)
echo "signals.dead-letter: $before -> $after messages"
if [ "$after" -gt "$before" ]; then
  echo "PASS  invalid message was rejected into the dead-letter queue"
else
  echo "FAIL  dead-letter count did not go up (is signal-analyzer running?)"; exit 1
fi
echo
echo "Reason logged by the analyzer:"
oc logs deploy/signal-analyzer --tail=50 | grep 'security-check-invalid' | tail -1 | grep -o '"reason": "[^"]*"' || true
