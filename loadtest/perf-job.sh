#!/usr/bin/env bash
# Start a PerfTest Job in OpenShift with any PerfTest arguments.
#
#   loadtest/perf-job.sh <job-name> [perf-test args...]
#   e.g. loadtest/perf-job.sh max-1node --producers 6 --consumers 6 --time 60
#
# Connection URI and credentials come from rabbitmq-secret.
# Needs the perf-test image (see loadtest/Dockerfile).
set -euo pipefail
name=$1; shift

args_yaml=""
for a in "$@"; do
  args_yaml+="$(printf '            - "%s"' "$a")"$'\n'
done

oc delete job "$name" --ignore-not-found --wait=true >/dev/null
oc apply -f - <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: $name
  labels: {app: rabbitmq-perf-test}
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 3600
  template:
    metadata:
      labels: {app: rabbitmq-perf-test, job: $name}
    spec:
      restartPolicy: Never
      containers:
        - name: perf-test
          image: perf-test:latest
          env:
            - name: RMQ_USER
              valueFrom: {secretKeyRef: {name: rabbitmq-secret, key: username}}
            - name: RMQ_PASS
              valueFrom: {secretKeyRef: {name: rabbitmq-secret, key: password}}
          args:
            - "--uri"
            - "amqp://\$(RMQ_USER):\$(RMQ_PASS)@rabbitmq:5672/%2F"
${args_yaml}
          resources:
            requests: {cpu: 500m, memory: 512Mi}
            limits: {cpu: "2", memory: 1Gi}
          securityContext:
            allowPrivilegeEscalation: false
            runAsNonRoot: true
            capabilities: {drop: ["ALL"]}
            seccompProfile: {type: RuntimeDefault}
EOF
