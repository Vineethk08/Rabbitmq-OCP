#!/usr/bin/env bash
# Start a run: the 3 producer microservices each send COUNT signals (default 5000), in parallel.
# Usage: services/run-signals.sh [COUNT]
set -euo pipefail
cd "$(dirname "$0")"

COUNT=${1:-5000}
[[ "$COUNT" =~ ^[1-9][0-9]{0,6}$ ]] || { echo "COUNT must be a number from 1 to 9999999" >&2; exit 1; }
SERVICES=(ipflow-exporter netlink-poller sip-event-feed)

oc get deployment signal-analyzer >/dev/null 2>&1 || { echo "Deploy first: services/deploy.sh" >&2; exit 1; }

# A Job can't be changed once created, so the previous run's Jobs are removed first
oc delete job "${SERVICES[@]}" --ignore-not-found --wait=true
sed "s/value: \"5000\"/value: \"$COUNT\"/" openshift/producers.yaml | oc apply -f -

echo "Sending $COUNT signals from each of: ${SERVICES[*]}"
echo "Watch the processor in another terminal: oc logs -f deploy/signal-analyzer"
echo

# Wait until every Job has finished (Complete or Failed), checking every 3 seconds, up to 30 minutes
failed=0
pending=("${SERVICES[@]}")
for _ in $(seq 1 600); do
  still=()
  for svc in "${pending[@]}"; do
    state=$(oc get job "$svc" -o jsonpath='{.status.conditions[?(@.status=="True")].type}' 2>/dev/null || true)
    case "$state" in
      *Complete*) echo "$svc: $(oc logs "job/$svc" --tail=1)" ;;
      *Failed*) echo "$svc FAILED:" >&2; oc logs "job/$svc" --tail=10 >&2 || true; failed=1 ;;
      *) still+=("$svc") ;;
    esac
  done
  pending=("${still[@]+"${still[@]}"}")
  [ ${#pending[@]} -eq 0 ] && exit $failed
  sleep 3
done
echo "Timed out waiting for: ${pending[*]}" >&2
exit 1
