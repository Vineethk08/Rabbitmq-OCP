# 4. Workflows

## Workflow A: deployment

```
 ./deploy.sh                                   services/deploy.sh                        services/run-signals.sh
 ───────────                                   ──────────────────                        ───────────────────────
 build RabbitMQ image (first time)             check RabbitMQ is up with TLS             delete last run's Jobs
 create admin login (first time)               create 4 logins (first time)              create 3 producer Jobs
 apply openshift/*.yaml                        build signal-services image               wait for all 3
 OpenShift issues TLS certificate              apply CA ConfigMap + NetworkPolicy        print each "finished" line
 start nodes 1 → 2 → 3, form cluster           run signal-setup (vhost, queues, users)
 start load-generator                          start signal-analyzer
```

Order matters. The services need RabbitMQ's TLS certificate and 3 ready nodes, and the producers
need the queues and logins that `signal-setup` creates.

## Workflow B: the life of one signal

This follows one flow record from `ipflow-exporter` until it's analysed. It takes about 10 ms.

| # | Where | What happens | Why |
|---|---|---|---|
| 1 | ipflow-exporter | Generates a flow record, wraps it in the `signals.v1` envelope and **validates it against the schema** before sending | Never send a bad message |
| 2 | ipflow-exporter | Gives it a **deterministic message ID**, calculated from the run ID and the sequence number | A resend gets the same ID, so duplicates can be recognised |
| 3 | Network | Connects to `rabbitmq-cluster.<project>.svc:5671` with **TLS**, verifies RabbitMQ's certificate and hostname against OpenShift's service CA, then logs in as `ipflow-exporter` | Nobody can read the traffic or impersonate RabbitMQ |
| 4 | RabbitMQ | Checks the login may **write to exchange `signals`** with a key matching `^signal\.flow\.` | A service can only send its own kind of signal |
| 5 | RabbitMQ | Checks the message's **`user_id` equals the login** | A service can't claim to be another |
| 6 | Exchange `signals` | Matches routing key `signal.flow.nyc2` against binding `signal.#` and puts it on `signals.ingest`. If nothing matched, it would be returned as an error (`mandatory`). | Routing decoupled from producers |
| 7 | Queue `signals.ingest` | The leader node writes it to disk and **copies it to the other 2 nodes** | Survives a node failure |
| 8 | RabbitMQ → producer | Once 2 of 3 nodes have it, a **publisher confirm** goes back. Only then does the producer count it as sent and move on. | No silent loss |
| 9 | Queue → signal-analyzer | Delivered. The analyzer holds up to 100 unacknowledged messages at once (prefetch), and the message stays in the queue until it's acknowledged. | A crash mid-processing loses nothing |
| 10 | signal-analyzer | **Checks:** size ≤ 16 KB, JSON content type, valid JSON, **strict schema**, `user_id` = `source`, `message_id` property = body. Any failure: reject (go to 13). | Never trust the wire |
| 11 | signal-analyzer | **Duplicate?** If the ID is among the last 200,000 seen, acknowledge it and skip it | At-least-once delivery without double alerts |
| 12 | signal-analyzer | Runs the **8 detection rules**, logs any ALERT, then **acknowledges**. RabbitMQ deletes the message from all 3 nodes. | Done |
| 13 | Rejected path | `basic.reject` → `signals.dlx` → `signals.dead-letter`, with a warning in the log giving the reason | Bad messages are kept for inspection and don't block the queue |

## Workflow C: what each producer generates

| Producer | One message is | Realistic details | Anomalies injected |
|---|---|---|---|
| **ipflow-exporter** | One flow: src/dst IP and port, protocol, packets, bytes, TCP flags, start/end, interfaces, DSCP | 6 routers across 3 sites (fra1, nyc2, sgp1). A realistic service mix (HTTPS 52%, DNS 14%, voice RTP 9%...). 85% of traffic goes to the internet. | Port scans (24-32 probes in a row), internet → telnet/SMB/RDP/RPC, uploads over 1 GB |
| **netlink-poller** | One sample of one interface: up/down, octet/error/discard counters, utilisation | 36 interfaces on 6 devices, polled in turn every 30 s of simulated time. Counters only increase, as with real SNMP. | Links down for 1-3 polls, error bursts (bad optic), congestion over 90% |
| **sip-event-feed** | One SIP event: INVITE, 100 Trying, 180 Ringing, 200 OK, ACK, BYE... | Up to 16 overlapping calls, correct SIP ordering. 82% answered; the rest busy, cancelled, not found or failed. BYE carries MOS, jitter, loss and RTT. | Poor-quality calls (about 5%), SBC outages where most calls fail with 503 |

Internet-side addresses come from the documentation ranges 192.0.2.0/24, 198.51.100.0/24 and
203.0.113.0/24, and phone numbers use +1 555, so no real host or person appears in the data.

## Workflow D: the detection rules

| Rule | Fires when | Severity |
|---|---|---|
| `flow.port_scan` | One source sends SYN-only probes to ≥ 20 different ports on one host within 60 s | high |
| `flow.exposed_service` | An internet host completes a connection to telnet (23), MS-RPC (135), NetBIOS (139), SMB (445) or RDP (3389) on an internal host | high |
| `flow.large_upload` | An internal host sends ≥ 1 GB to the internet in one flow | medium |
| `interface.down` | An interface is administratively up but operationally down | high |
| `interface.errors` | ≥ 50 new errors on an interface since its previous sample | medium |
| `interface.congestion` | Utilisation ≥ 90% in either direction | medium |
| `call.failure_rate` | ≥ 20% of the last 50 calls on one SBC failed with a server error (5xx or 408) | high |
| `call.poor_quality` | A finished call had MOS < 3.5 or packet loss > 3% | low |

"Internal" means inside `INTERNAL_NETWORKS` (default 10/8, 172.16/12 and 192.168/16).

Repeats of the same incident (same rule, same host or interface or SBC) are suppressed for 5
minutes, so one incident gives one alert. All rule memory is bounded, so the analyzer's memory
stays flat.

## Workflow E: failure scenarios you can try

Each scenario says how to trigger it, what to observe, and what it proves.

### E1. A node dies

**Trigger.** Find the queue's leader, then kill that pod during a run:
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_queues -p signals name leader
services/run-signals.sh 20000 &          # a longer run, in the background
oc delete pod rabbitmq-node-2             # use the leader the first command showed
```
**Observe:**
- `oc get pods -l app=rabbitmq -w` (Ctrl+C to stop): the pod goes `Terminating`, then comes back
  `Running` in about 20 s.
- Run `list_queues ... name leader` again: within seconds another node is leader.
- The producer logs may show `publish failed, retrying` or `connection to RabbitMQ failed,
  retrying` and then `connected`. They recover by themselves.
- At the end: every producer `"sent": 20000`, and the analyzer's `processed` went up by 60,000,
  with possibly a few `duplicates`.

**Proves:** quorum queues keep working with 2 of 3 nodes, and the clients reconnect and resend without losing anything.

### E2. The analyzer is down: messages wait safely

**Trigger:**
```bash
oc scale deploy/signal-analyzer --replicas=0
services/run-signals.sh 2000
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_queues -p signals name messages consumers
```
**Observe:** the producers finish normally, and `signals.ingest` shows `6000` messages with `0` consumers.

**Then:**
```bash
oc scale deploy/signal-analyzer --replicas=1
```
**Observe:** within seconds the queue drains to 0, and the next stats line shows `processed` up by 6,000.

**Proves:** producers and consumer are decoupled, and messages wait on disk until someone reads them.

### E3. The queue is full: backpressure

If the analyzer stays down long enough for `signals.ingest` to reach **512 MiB** (roughly
a million signals), RabbitMQ starts refusing new messages instead of filling the disks. Producers
log `publish failed, retrying` with reason `RabbitMQ refused the message`, back off, and retry
the same message up to 20 times. Nothing already stored is lost. To see this quickly you'd lower
the limit in `services/signalkit/bootstrap.py` (`max-length-bytes`), redeploy, and repeat E2.

**Proves:** a slow consumer can't crash the cluster by filling its disks.

### E4. A duplicate is recognised

This happens on its own when a connection drops after RabbitMQ stored a message but before the
producer got the confirm (E1 often causes it). The producer resends with the same message ID, and the
analyzer acknowledges the second copy without analysing it again.
**Observe:** `"duplicates"` above 0 in a stats line after E1, with no extra alerts.

**Proves:** at-least-once delivery without double processing.

### E5. An invalid message, a wrong routing key, a fake sender

```bash
services/security-check.sh
```
**Observe:** 3 × `PASS`. [Chapter 5](05-security.md#prove-it-servicessecurity-checksh) explains
the output line by line.

**Proves:** RabbitMQ enforces who may send what, and the analyzer quarantines anything malformed.

### E6. A producer crashes mid-run

**Trigger:** start a run and delete one producer's pod while it's sending:
```bash
services/run-signals.sh &
oc delete pod -l app.kubernetes.io/name=sip-event-feed
```
**Observe:** the Job starts a new pod (`oc get pods`). The new pod has the **same run ID**, so it
regenerates the same message IDs from the start. The analyzer counts the ones that already
arrived under `duplicates`, and only the new ones are processed.

**Proves:** a Job retry doesn't double-count.

## Workflow F: a normal working day

```bash
oc whoami && oc project -q                          # logged in?
oc get pods                                         # paused? if so: ./deploy.sh && services/deploy.sh
oc logs -f deploy/signal-analyzer                   # terminal 1
services/run-signals.sh                             # terminal 2
oc logs deploy/signal-analyzer | grep ALERT         # review what was found
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_queues -p signals name messages   # both 0?
```
After changing code: `services/deploy.sh`. It rebuilds the image and restarts the analyzer, and the
next `run-signals.sh` uses the new image.
