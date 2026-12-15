# 7. Reference

## Files

```
Rabbitmq-OCP/
├── README.md                 RabbitMQ cluster: deploy, checks, tests, metrics
├── Dockerfile                RabbitMQ 4.1.6 image, pinned by digest, plugins enabled
├── deploy.sh                 Deploys RabbitMQ (step 3 of chapter 2)
├── openshift/
│   ├── build.yaml            Builds the RabbitMQ image on OpenShift
│   ├── statefulset.yaml      The 3 nodes, each with a 5 GiB disk
│   ├── services.yaml         rabbitmq-cluster (apps, TLS certificate) and rabbitmq-nodes (node DNS)
│   ├── configmap.yaml        RabbitMQ settings, including TLS listeners
│   ├── route.yaml            Public HTTPS link to the web UI
│   ├── podmonitor.yaml       Prometheus scraping, every 5 s
│   └── load-generator.yaml   PerfTest load generator (vhost /)
├── services/
│   ├── README.md             Summary of the microservices
│   ├── Dockerfile            One image for all four services (UBI 9, Python 3.12)
│   ├── requirements.txt      pika, pinned with a hash
│   ├── deploy.sh             Builds and deploys the services (step 4 of chapter 2)
│   ├── run-signals.sh        Starts a run of the 3 producers
│   ├── security-check.sh     Live security checks (chapter 5)
│   ├── signalkit/            The Python code (below)
│   ├── tests/                Unit tests, and the script security-check.sh runs
│   └── openshift/            build, base (CA + NetworkPolicy), bootstrap-job, processor, producers
├── operator/                 Alternative: the same cluster run by the RabbitMQ operators (needs cluster-admin)
└── docs/                     This documentation
```

### The Python package: services/signalkit/

| Module | Run as | Purpose |
|---|---|---|
| `producer.py` | `python -m signalkit.producer` | The 3 producers' main loop: generate, validate, publish with confirms, retry |
| `processor.py` | `python -m signalkit.processor` | signal-analyzer: consume, validate, de-duplicate, run rules, ack or reject |
| `bootstrap.py` | `python -m signalkit.bootstrap` | signal-setup: creates vhost, exchanges, queues, policies, users, permissions |
| `generators.py` | (library) | The simulated flow, interface and SIP data |
| `rules.py` | (library) | The 8 detection rules |
| `schema.py` | (library) | The `signals.v1` format and strict validation |
| `amqp.py` | (library) | TLS connection settings, retry with backoff, shutdown on SIGTERM |
| `config.py` | (library) | Reads settings from environment variables and passwords from files |
| `logs.py` | (library) | JSON logging to stdout |

In log lines, the `service` field is the role (`producer`, `processor` or `bootstrap`). Which
producer it is shows in the pod name and the `source` field.

## Settings (environment variables)

### Producers

| Variable | Default | Meaning |
|---|---|---|
| `SIGNAL_SOURCE` | (required) | `ipflow-exporter`, `netlink-poller` or `sip-event-feed` |
| `SIGNAL_COUNT` | 5000 | Signals to send, then exit |
| `SIGNAL_RATE` | 0 | Messages per second; 0 = as fast as confirms allow |
| `RUN_ID` | the Job's UID | Seeds the data and message IDs; the same for retries of one Job |
| `AMQP_CONNECT_ATTEMPTS` | 10 | Connection attempts before giving up |
| `AMQP_EXCHANGE` | signals | Exchange to publish to |

Exit codes: `0` all sent, `1` delivery failed, `2` bad configuration, `130` stopped by a signal.

### signal-analyzer

| Variable | Default | Meaning |
|---|---|---|
| `AMQP_QUEUE` | signals.ingest | Queue to consume |
| `AMQP_PREFETCH` | 100 | Unacknowledged messages it may hold at once |
| `DEDUPE_CACHE_SIZE` | 200000 | Message IDs remembered for duplicate detection |
| `INTERNAL_NETWORKS` | 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16 | What counts as inside the network for the flow rules |
| `STATS_INTERVAL_S` | 30 | Seconds between stats lines |
| `HEALTH_DIR` | /tmp/health | Where the probe files `alive` and `ready` are written |

### Shared by all services

| Variable | Default | Meaning |
|---|---|---|
| `AMQP_HOST` | (required) | `rabbitmq-cluster.<project>.svc` (must match the certificate) |
| `AMQP_PORT` | 5671 | TLS port |
| `AMQP_VHOST` | signals | Vhost |
| `AMQP_TLS` | true | Set to false only for local tests |
| `AMQP_CA_FILE` | /var/run/secrets/rabbitmq-ca/service-ca.crt | CA used to verify RabbitMQ |
| `AMQP_CREDENTIALS_DIR` | /var/run/secrets/amqp | Folder with the files `username` and `password` |
| `AMQP_HEARTBEAT_S` | 30 | Heartbeat interval, to detect dead connections |
| `LOG_LEVEL` | INFO | DEBUG, INFO, WARNING or ERROR |

## Message format: signals.v1

The envelope (every message):

| Field | Type | Example |
|---|---|---|
| `schema` | always `signals.v1` | `signals.v1` |
| `message_id` | UUID, deterministic | `1a503a33-99a5-54cb-95c8-052ef9a08851` |
| `source` | producer name | `ipflow-exporter` |
| `type` | `ip.flow`, `ip.interface` or `comm.sip` | `ip.flow` |
| `run_id` | the run | the Job's UID |
| `seq` | 1, 2, 3... within the run | `1` |
| `emitted_at` | ISO-8601 UTC | `2026-12-15T17:53:13.980Z` |
| `payload` | object, depends on `type` | see below |

AMQP properties: `routing_key` `signal.<flow|interface|call>.<site>`, `delivery_mode` 2
(persistent), `content_type` `application/json`, `user_id` the producer's login, `message_id`
the same as in the body, `type`, `app_id`, and headers `schema`, `run_id`, `seq`.

**Example: ip.flow**
```json
{
  "schema": "signals.v1", "message_id": "1a503a33-99a5-54cb-95c8-052ef9a08851",
  "source": "ipflow-exporter", "type": "ip.flow", "run_id": "demo-run-7f3a", "seq": 1,
  "emitted_at": "2026-12-15T17:53:13.980Z",
  "payload": {
    "exporter": "edge-rtr-nyc2-01", "observation_domain": 1,
    "src_ip": "10.8.65.212", "dst_ip": "198.51.100.148", "src_port": 42856, "dst_port": 443,
    "protocol": "TCP", "tcp_flags": ["SYN", "ACK", "PSH", "FIN"], "packets": 99, "bytes": 71379,
    "flow_start": "2026-12-15T17:53:06.842Z", "flow_end": "2026-12-15T17:53:11.174Z",
    "ingress_if": "Te0/0/0", "egress_if": "Te0/1/0", "dscp": 10
  }
}
```

**Example: ip.interface** (payload only)
```json
{
  "device": "core-sw-fra1-01", "interface": "Ethernet1/1", "if_index": 1, "speed_mbps": 40000,
  "admin_status": "up", "oper_status": "up",
  "in_octets": 76733009217510, "out_octets": 11518333067451,
  "in_errors": 9, "out_errors": 0, "in_discards": 335, "out_discards": 80,
  "in_utilization_pct": 18.04, "out_utilization_pct": 18.12,
  "interval_s": 30, "sampled_at": "2026-12-15T17:53:13.980Z"
}
```

**Example: comm.sip** (payload only, a BYE with voice quality)
```json
{
  "call_id": "a4bf63827c63e9f2d41353a4@sbc-sgp1-01", "event": "request", "method": "BYE",
  "status_code": null, "reason": null,
  "from_uri": "sip:+15552120572@voice.example.net", "to_uri": "sip:+15559771427@ims.example.com",
  "sbc": "sbc-sgp1-01", "src_ip": "198.51.100.163", "src_port": 5060,
  "dst_ip": "203.0.113.18", "dst_port": 5060, "transport": "UDP", "cseq": 2, "codec": null,
  "quality": {"duration_s": 338.4, "mos": 4.25, "jitter_ms": 2.7, "packet_loss_pct": 0.38, "rtt_ms": 84.1}
}
```

## OpenShift objects

| Kind | Name | Created by |
|---|---|---|
| StatefulSet | rabbitmq-node | `./deploy.sh` |
| Services | rabbitmq-cluster, rabbitmq-nodes | `./deploy.sh` |
| Secrets | rabbitmq-secret (admin + Erlang cookie), rabbitmq-tls (certificate, made by OpenShift) | `./deploy.sh` |
| Route | rabbitmq-cluster | `./deploy.sh` |
| Deployment | load-generator | `./deploy.sh` |
| Deployment | signal-analyzer | `services/deploy.sh` |
| Jobs | signal-setup | `services/deploy.sh` |
| Jobs | ipflow-exporter, netlink-poller, sip-event-feed | `services/run-signals.sh` |
| Secrets | amqp-ipflow-exporter, amqp-netlink-poller, amqp-sip-event-feed, amqp-signal-analyzer | `services/deploy.sh` |
| ConfigMap | signals-service-ca | `services/deploy.sh` |
| NetworkPolicy | signal-services | `services/deploy.sh` |
| ImageStreams | rabbitmq-ocp, perf-test, signal-services | the deploy scripts |

## RabbitMQ objects (vhost signals)

| Kind | Name | Settings |
|---|---|---|
| Exchange | signals | topic, durable |
| Exchange | signals.dlx | fanout, durable |
| Queue | signals.ingest | quorum; bound to `signals` with `signal.#` |
| Queue | signals.dead-letter | quorum; bound to `signals.dlx` |
| Policy | signals-ingest | max 512 MiB, reject-publish, delivery-limit 5, dead-letter to signals.dlx, at-least-once |
| Policy | signals-dead-letter | max 128 MiB, reject-publish |
| Users | ipflow-exporter, netlink-poller, sip-event-feed, signal-analyzer | no tags; max 2 connections, 4 channels |

## Glossary

| Term | Meaning |
|---|---|
| **AMQP** | The protocol RabbitMQ speaks. Port 5672 plain, 5671 with TLS. |
| **Exchange** | Where producers publish. It routes each message to queues by its routing key. |
| **Topic exchange** | Routes by pattern: `signal.#` matches anything starting with `signal.`, and `*` matches one word. |
| **Routing key** | A label on each message, here `signal.<kind>.<site>`. |
| **Binding** | A rule linking an exchange to a queue, with a pattern. |
| **Queue** | Where messages wait until a consumer reads them. |
| **Quorum queue** | A queue replicated to several nodes with the Raft algorithm; safe as long as a majority of nodes are up. |
| **Leader / follower** | In a quorum queue, one node (the leader) orders the writes and the others copy them. |
| **Publisher confirm** | RabbitMQ telling the producer "stored safely". |
| **Ack / reject / nack** | The consumer saying "done, delete it", "bad, don't redeliver", or "failed, try again". |
| **Prefetch** | How many unacknowledged messages a consumer may hold at once. |
| **Dead-letter queue** | Where rejected or repeatedly failing messages go, for inspection. |
| **At-least-once** | Every message arrives, possibly more than once. Duplicates are removed by message ID. |
| **Vhost** | A separate area inside RabbitMQ with its own queues, exchanges and permissions. |
| **Topic permission** | Which routing keys a user may publish with, on a topic exchange. |
| **TLS** | Encryption plus proof of the server's identity, using a certificate. |
| **Service CA** | OpenShift's internal certificate authority, which issues certificates for services. |
| **Job** | An OpenShift workload that runs to completion, then stops. |
| **Deployment** | An OpenShift workload that keeps a pod running all the time. |
| **StatefulSet** | Like a Deployment, but each pod has a stable name and its own disk. Used for the RabbitMQ nodes. |
| **NetworkPolicy** | A firewall rule for pods. |
| **MOS** | Mean Opinion Score: voice quality from 1 (bad) to 5 (excellent). Below 3.5 users notice. |
| **SBC** | Session Border Controller: the server at the edge of a phone network that handles call signalling. |
| **NetFlow / IPFIX** | The standard formats routers use to export flow records. |
| **SNMP** | The standard protocol for reading device and interface counters. |
