# 6. Operations and troubleshooting

## Start, stop, pause

| Task | Command |
|---|---|
| Bring everything back after the sandbox paused it | `./deploy.sh` then `services/deploy.sh` |
| Stop the analyzer (messages wait in the queue) | `oc scale deploy/signal-analyzer --replicas=0` |
| Start it again | `oc scale deploy/signal-analyzer --replicas=1` |
| Stop the load generator | `oc scale deployment load-generator --replicas=0` |
| Start it again | `oc scale deployment load-generator --replicas=1` |
| Stop RabbitMQ (data stays on the disks) | `oc scale statefulset rabbitmq-node --replicas=0` |
| Start RabbitMQ | `oc scale statefulset rabbitmq-node --replicas=3` then `oc rollout status statefulset/rabbitmq-node` |
| Stop a run that's in progress | `oc delete job ipflow-exporter netlink-poller sip-event-feed` |

The Developer Sandbox scales everything to 0 after about 12 hours. `oc get pods` then shows only
your workspace pod, or `No resources found`. Nothing is lost.

## Change things

| What | Where | Then |
|---|---|---|
| Signals per run | `services/run-signals.sh <number>` | Nothing else |
| Producer sending speed | `SIGNAL_RATE` in `services/openshift/producers.yaml` (0 = as fast as possible) | The next run uses it |
| What counts as internal network | `INTERNAL_NETWORKS` in `services/openshift/processor.yaml` | `oc apply -f services/openshift/processor.yaml` |
| Alert thresholds | Constants at the top of `RuleEngine` in `services/signalkit/rules.py` | `services/deploy.sh` |
| Generated data | `services/signalkit/generators.py` | `services/deploy.sh` |
| Message format | `services/signalkit/schema.py` (change producers and analyzer together) | `services/deploy.sh` |
| Queue limits, permissions, users | `services/signalkit/bootstrap.py` | `services/deploy.sh` (re-runs signal-setup) |
| Load generator rate | `--rate` in `openshift/load-generator.yaml` | `oc apply -f openshift/load-generator.yaml` |
| RabbitMQ settings | `openshift/configmap.yaml` | `./deploy.sh`, then `oc rollout restart statefulset/rabbitmq-node` (settings are only read at start) |
| CPU or memory | `resources` in the YAML of that component | Apply that file |

**After any code change, run the unit tests first:**
```bash
cd services
podman build -t signal-services:dev .
podman run --rm -v "$PWD/tests":/opt/app-root/src/tests:Z signal-services:dev python -m unittest discover -s tests -v
cd ..
```
All 14 tests should end in `ok`. They check that 5,000 messages from each producer pass the
schema, that every detection rule fires on generated data, and that the analyzer rejects each
kind of bad message.

## Rebuild and redeploy

`services/deploy.sh` always rebuilds the image from your current `services/` folder. The analyzer
restarts with the new image automatically (an image trigger), and the next `run-signals.sh` uses it
for the producers. To check which build is running:
```bash
oc get builds
oc get istag signal-services:latest
```

## Rotate a password

```bash
oc delete secret amqp-netlink-poller        # or any service's secret
services/deploy.sh                          # creates a new random password and updates RabbitMQ
oc rollout restart deploy/signal-analyzer   # only if you rotated signal-analyzer's password
```
A running service keeps its open connection, and reads the password file again only when it
starts. Producers get the new password on their next run.

## Remove

**Only the microservices** (RabbitMQ stays):
```bash
oc delete -f services/openshift/
oc delete secret -l app.kubernetes.io/part-of=signal-services
for u in ipflow-exporter netlink-poller sip-event-feed signal-analyzer; do
  oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl delete_user "$u"; done
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl delete_vhost signals     # deletes the queues and their messages
```

**Everything** (cannot be undone):
```bash
oc delete -f services/openshift/
oc delete secret -l app.kubernetes.io/part-of=signal-services
oc delete -f openshift/
oc delete pvc,secret -l app=rabbitmq       # the disks and the admin password
```

## Troubleshooting

Start with these three commands. They show most problems:
```bash
oc get pods                                          # STATUS and RESTARTS
oc get events --sort-by=.lastTimestamp | tail -20    # what OpenShift did recently
oc logs <pod> --tail=30                              # what the program said
```

| What you see | Cause | Fix |
|---|---|---|
| `Unauthorized` on any `oc` command | The login token expired | Copy a new login command from the web console |
| `No resources found`, or everything `0/0` | The sandbox paused the project | `./deploy.sh` then `services/deploy.sh` |
| `services/deploy.sh`: "RabbitMQ isn't fully up" | Fewer than 3 nodes are ready | `oc get pods -l app=rabbitmq`. Wait, or run `./deploy.sh`. |
| `services/deploy.sh`: "job signal-setup failed" | It couldn't reach or log in to RabbitMQ | It prints the job's log. A `401` means the admin password in `rabbitmq-secret` doesn't match RabbitMQ's (was it changed in the web UI?). A timeout means RabbitMQ isn't ready. |
| Analyzer `0/1 Ready` | Not connected to RabbitMQ | `oc logs deploy/signal-analyzer`. `connection to RabbitMQ failed` gives the reason. |
| Producer Job `Failed`, `delivery failed` with `403` | Its permissions don't allow that routing key | Re-run `services/deploy.sh` so signal-setup recreates the permissions |
| `delivery failed`: "no queue is bound for routing key" | signal-setup hasn't run in this vhost | `services/deploy.sh` |
| `connection to RabbitMQ failed` with `CERTIFICATE_VERIFY_FAILED` | The CA or certificate doesn't match the hostname | `oc get secret rabbitmq-tls` and `oc get cm signals-service-ca -o yaml` (it must contain `service-ca.crt`) |
| `connection to RabbitMQ failed` with `ACCESS_REFUSED` or `401`-type login errors | The password in the service's secret differs from RabbitMQ's | `services/deploy.sh` (signal-setup re-syncs every password) |
| `connection to RabbitMQ failed` repeatedly with timeouts | NetworkPolicy, or RabbitMQ isn't listening on 5671 | `oc get networkpolicy signal-services`, and check 3c in [chapter 2](02-setup.md#check-3c-tls-is-on) |
| `invalid configuration` and exit code 2 | A missing or invalid setting or secret file | The `reason` names it |
| `signals.ingest` keeps growing | The analyzer is down or too slow | `oc get pods`, then `oc logs deploy/signal-analyzer` |
| `signals.dead-letter` above 0 | Messages were rejected | `oc logs deploy/signal-analyzer \| grep rejected` gives the reasons |
| Pod `Pending` | Project quota is used up | `oc describe pod <name>` and `oc describe quota` |
| Build fails | Network or registry problem during the image build | `oc logs build/signal-services-<n>`, then run `services/deploy.sh` again |
| `security-check.sh`: "timed out waiting for the condition" | The temporary pod took too long to pull the image | Run it again; the image is cached by then |

For RabbitMQ-level problems (alarms, nodes not joining, crashes), see "When something's wrong" in
the [main README](../README.md#when-somethings-wrong).
