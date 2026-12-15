# Signal microservices

Three Python microservices send IP and communication signals to RabbitMQ. A fourth one reads,
checks and analyses them.

```
 ipflow-exporter ────┐ signal.flow.<site>
 netlink-poller ─┼ signal.interface.<site> ──► exchange "signals" ──► queue signals.ingest ──► signal-analyzer
 sip-event-feed ────┘ signal.call.<site>            (topic, TLS)          (quorum, 3 copies)      (validates, detects,
                                                                                  │                logs alerts)
                                                         rejected messages ──► queue signals.dead-letter
```

| Service | Kind | What it sends or does |
|---|---|---|
| `ipflow-exporter` | Job, 5,000 per run | IP flow records as routers export them (NetFlow/IPFIX style): source and destination IP and port, protocol, bytes, packets, TCP flags |
| `netlink-poller` | Job, 5,000 per run | Router and switch interface counters (SNMP style): up/down status, traffic, errors, discards, utilisation |
| `sip-event-feed` | Job, 5,000 per run | SIP call events from session border controllers: INVITE, Ringing, OK, BYE, failures, and voice quality (MOS, jitter, loss) |
| `signal-analyzer` | Deployment, always on | Validates every message, drops duplicates, runs the detection rules, logs alerts |

The data is simulated but realistic. It includes anomalies for the processor to find: port scans,
internet access to telnet/SMB/RDP, large uploads, links going down, error bursts, congestion, SBC
outages and poor-quality calls. Internet-side addresses use the documentation ranges
(192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24), so no real host is named.

## Run it

**1. Make sure RabbitMQ is up, with TLS.** This also restarts the 3 nodes one at a time to switch TLS on:
```bash
./deploy.sh
oc get secret rabbitmq-tls
```
The secret should exist. OpenShift creates it within seconds of the service being applied.

**2. Build and deploy the services.** This builds the image, creates the logins and the RabbitMQ setup, and starts the processor:
```bash
services/deploy.sh
```
It ends with `Deployed. Send signals with: services/run-signals.sh`.

**3. In a second terminal, watch the processor:**
```bash
oc logs -f deploy/signal-analyzer
```

**4. Send a run of 5,000 signals from each service:**
```bash
services/run-signals.sh          # or: services/run-signals.sh 1000
```
It ends with one line per service:
```
ipflow-exporter: {... "message": "finished", "sent": 5000, "retries": 0, "seconds": 41.2, ...}
netlink-poller: {... "message": "finished", "sent": 5000, ...}
sip-event-feed: {... "message": "finished", "sent": 5000, ...}
```
Meanwhile the processor shows alerts and, every 30 seconds, its totals:
```
{"level": "warning", "message": "ALERT 203.0.113.41 probed 20 ports on 10.4.18.7 within 60 s", "alert": "flow.port_scan", ...}
{"level": "info", "message": "stats", "processed": 15000, "flows": 5000, "interface_samples": 5000, "call_events": 5000, "alerts": 61, "duplicates": 0, "rejected": 0, ...}
```

**Just the alerts:**
```bash
oc logs deploy/signal-analyzer | grep ALERT
```

**In the web UI:** switch the virtual host to `signals` (top right), then open *Queues and Streams*
to see `signals.ingest` and `signals.dead-letter`.

## Security

| Measure | How |
|---|---|
| **Encrypted connections** | All services use TLS (AMQP on 5671, management API on 15671), TLS 1.2 or 1.3 only. The certificate comes from OpenShift's service CA and is renewed automatically. |
| **Server identity checked** | Before sending a password, each service verifies RabbitMQ's certificate against the service CA and checks the hostname. |
| **One login per service** | 4 users, each with a random 48-character password created on first deploy. Passwords live only in OpenShift Secrets. |
| **Least privilege** | Producers can publish only to the exchange `signals`, and only with their own routing keys. `ipflow-exporter` can't send `signal.call.*`. The processor can only read `signals.ingest`. Nobody can create or delete anything or open the web UI. |
| **Isolation** | Everything lives in its own vhost, `signals`, separate from `/`. |
| **Sender can't be faked** | Each message carries `user_id`. RabbitMQ refuses a message whose `user_id` isn't the login that sent it, and the processor rejects a message whose `source` doesn't match. |
| **Connection limits** | Each user may open at most 2 connections and 4 channels. |
| **Strict input validation** | Unknown fields, wrong types, bad IPs, out-of-range values, oversized messages (>16 KB) and control characters are all rejected and moved to `signals.dead-letter`. |
| **Secrets as files** | Credentials are mounted as files readable only by the pod's user and group (mode 0440), not as environment variables. Each pod gets only its own login. The bootstrap job doesn't get the Erlang cookie. |
| **Hardened pods** | Non-root, read-only filesystem, all Linux capabilities dropped, no privilege escalation, seccomp, no OpenShift API token, CPU and memory limits. |
| **Network lockdown** | A NetworkPolicy blocks all traffic into the service pods. Out of them it allows only RabbitMQ's TLS ports and DNS. |
| **Supply chain** | Base image pinned to an exact build. Python packages pinned and checked by hash. |

## Reliability

- **No lost messages:** every message is persistent and waits for a publisher confirm, which
  means it's stored on 2 of the 3 nodes. Unroutable messages are errors, not silently dropped.
- **At-least-once with de-duplication:** after a connection drop, a producer resends the
  unconfirmed message. Message IDs are deterministic per run, so the processor drops the duplicate.
- **Reconnects** with exponential backoff and jitter, and heartbeats to detect dead connections.
- **Backpressure:** `signals.ingest` holds at most 512 MiB. Beyond that, producers get a nack,
  back off and retry instead of filling the disk.
- **Poison messages:** a message that fails 5 deliveries is dead-lettered (at-least-once dead-lettering).
- **Graceful shutdown:** on SIGTERM, producers stop after the current message, and the processor
  stops consuming and returns unacknowledged messages to the queue.
- **Health probes:** the processor's liveness probe restarts it if its loop hangs. Its readiness
  probe shows whether it's connected.

## Change things

| What | Where |
|---|---|
| Signals per run | `services/run-signals.sh 20000` |
| Sending speed | `SIGNAL_RATE` in [openshift/producers.yaml](openshift/producers.yaml) (messages per second, 0 = maximum) |
| Your internal networks (for the flow rules) | `INTERNAL_NETWORKS` in [openshift/processor.yaml](openshift/processor.yaml) |
| Alert thresholds | the constants at the top of `RuleEngine` in [signalkit/rules.py](signalkit/rules.py) |
| Message format | [signalkit/schema.py](signalkit/schema.py) (change producers and processor together) |

After changing code, run `services/deploy.sh` again. It rebuilds the image and the processor restarts with it.

## Code

| File | What it does |
|---|---|
| [signalkit/producer.py](signalkit/producer.py) | Producer main loop: generate, validate, publish with confirms, retry |
| [signalkit/processor.py](signalkit/processor.py) | Processor: consume, validate, de-duplicate, run rules, ack or reject |
| [signalkit/generators.py](signalkit/generators.py) | The simulated flow, interface and SIP data |
| [signalkit/rules.py](signalkit/rules.py) | The 8 detection rules |
| [signalkit/schema.py](signalkit/schema.py) | Message format and strict validation |
| [signalkit/bootstrap.py](signalkit/bootstrap.py) | Creates the vhost, exchanges, queues, policies, users and permissions |
| [signalkit/amqp.py](signalkit/amqp.py) | TLS connection settings, retries, shutdown handling |
| [tests/test_signals.py](tests/test_signals.py) | Unit tests (no RabbitMQ needed) |

Run the unit tests with podman, in the same image the services use:
```bash
cd services
podman build -t signal-services:dev .
podman run --rm -v "$PWD/tests":/opt/app-root/src/tests:Z signal-services:dev python -m unittest discover -s tests -v
```
All 14 should end in `ok`.

## Known limits

- **De-duplication lives in the processor's memory.** It remembers the last 200,000 message IDs,
  but a processor restart forgets them. Running more than one processor would need a shared
  store, such as Redis or a database unique key.
- **The plain ports 5672 and 15672 are still open** for the perf-test `load-generator` and the
  web UI route. In production you'd close them and move everything to TLS.
- **Certificate renewal:** OpenShift renews the certificate about every 2 years, but RabbitMQ
  only loads it at start. Restart the nodes after a renewal: `oc rollout restart statefulset/rabbitmq-node`.
- **Alerts go to the log only.** In production they'd also go to a queue or a paging system.
- **Developer Sandbox idles workloads** after about 12 hours. Run `./deploy.sh`, then `services/deploy.sh`, to bring everything back.

## Remove

```bash
oc delete -f services/openshift/
oc delete secret -l app.kubernetes.io/part-of=signal-services
```
This doesn't touch RabbitMQ itself. The `signals` vhost stays until you delete it in the web UI (Admin > Virtual Hosts).
