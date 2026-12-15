#!/usr/bin/env bash
# Build and deploy the signal services into the current OpenShift project. Safe to re-run.
# Needs the RabbitMQ cluster first: ./deploy.sh in the repository root.
set -euo pipefail
cd "$(dirname "$0")"

die() { echo "ERROR: $*" >&2; exit 1; }

# Waits for a Job to finish; prints its logs and fails if it failed
wait_job() {
  local job=$1 timeout_s=$2 state
  for _ in $(seq 1 $((timeout_s / 3))); do
    state=$(oc get job "$job" -o jsonpath='{.status.conditions[?(@.status=="True")].type}' 2>/dev/null || true)
    case "$state" in
      *Complete*) return 0 ;;
      *Failed*) oc logs "job/$job" --tail=20 >&2; die "job $job failed" ;;
    esac
    sleep 3
  done
  oc logs "job/$job" --tail=20 >&2
  die "job $job did not finish within ${timeout_s}s"
}

# 0. RabbitMQ must be running, with its TLS certificate
oc get statefulset rabbitmq-node >/dev/null 2>&1 || die "RabbitMQ isn't deployed here. Run ./deploy.sh in the repository root first."
oc get secret rabbitmq-tls >/dev/null 2>&1 || die "RabbitMQ has no TLS certificate yet. Re-run ./deploy.sh in the repository root."
[ "$(oc get statefulset rabbitmq-node -o jsonpath='{.status.readyReplicas}')" = "3" ] \
  || die "RabbitMQ isn't fully up (needs 3 ready nodes). Check: oc get pods -l app=rabbitmq"

# 1. One RabbitMQ login per service, with a random password. Created on the first run only.
for svc in ipflow-exporter netlink-poller sip-event-feed signal-analyzer; do
  if ! oc get secret "amqp-$svc" >/dev/null 2>&1; then
    oc create secret generic "amqp-$svc" \
      --from-literal=username="$svc" \
      --from-literal=password="$(openssl rand -hex 24)"
    oc label secret "amqp-$svc" app.kubernetes.io/part-of=signal-services
  fi
done

# 2. Build the image from this folder (takes 1-2 minutes)
oc apply -f openshift/build.yaml
oc start-build signal-services --from-dir=. --follow --wait

# 3. CA certificate for the services, and the network lockdown
oc apply -f openshift/base.yaml

# 4. Create the vhost, exchanges, queues, policies and logins in RabbitMQ
oc delete job signal-setup --ignore-not-found
oc apply -f openshift/bootstrap-job.yaml
wait_job signal-setup 300
echo "RabbitMQ setup done"

# 5. The processor (always running)
oc apply -f openshift/processor.yaml
oc rollout status deployment/signal-analyzer --timeout=5m

echo
echo "Deployed. Send signals with: services/run-signals.sh"
