# 1. Overview

## What the system does

Network operations teams collect three kinds of signals from their network:

- **IP flows:** who talked to whom, on which port, and how much data moved (NetFlow/IPFIX).
- **Interface counters:** whether each router and switch port is up, how busy it is, and how many errors it has (SNMP).
- **Call signalling:** the SIP messages that set up, ring, answer and end phone calls, plus the call's voice quality.

This project simulates all three with realistic data, sends them through a highly available
message broker, and analyses them to find problems: port scans, exposed services, large uploads,
links going down, error bursts, congestion, failing call servers and bad call quality.

The same design works for real signals. You'd replace the simulated generators with real
collectors, and nothing else would change.

## The components

### Microservices: the application

| Name | What it does | Runs as |
|---|---|---|
| **ipflow-exporter** | Sends IP flow records | Job: starts, sends 5,000 signals, exits |
| **netlink-poller** | Sends router and switch interface counters | Job: starts, sends 5,000 signals, exits |
| **sip-event-feed** | Sends SIP call events with voice quality | Job: starts, sends 5,000 signals, exits |
| **signal-analyzer** | Validates every signal, drops duplicates, runs 8 detection rules, logs alerts | Deployment: always running |

Each one does a single job in its own container, has its own RabbitMQ login, and talks to the
others only through RabbitMQ. You can restart, change or scale one without touching the others.

All four are built from one image (`signal-services`). The command and settings decide which
service a container is.

### Infrastructure and tooling: not microservices

| Name | What it is |
|---|---|
| **rabbitmq-node-1, -2, -3** | The message broker: 3 RabbitMQ 4.1.6 nodes forming one cluster. Each has its own 5 GiB disk. |
| **load-generator** | RabbitMQ's PerfTest tool. It sends meaningless test messages all the time, for load testing. It isn't part of the application, and it uses a separate area of RabbitMQ (vhost `/`). |
| **signal-setup** | A one-off Job that creates the queues, exchanges, policies and logins in RabbitMQ. It runs on every deploy, then exits. |
| **signal-services build** | Builds the microservices' container image on OpenShift, then exits. |

## How they connect

```
 PRODUCERS (Jobs)                    RABBITMQ CLUSTER                                    CONSUMER (Deployment)
                                     ┌──────────────────────── vhost "signals" ───────────────────────┐
 ipflow-exporter ─ signal.flow.* ─┐  │                                                                 │
 netlink-poller ── signal.interface.*┼► exchange "signals" ──signal.#──► queue "signals.ingest" ───────┼──► signal-analyzer
 sip-event-feed ── signal.call.* ─┘  │      (topic)                       (quorum: 3 copies)           │       │  │
        ▲                            │                                          │                      │       │  └─► ALERT lines in its log
        └─────── publisher confirm ──┼──────────────────────────────────────────┘                      │       │
                                     │  exchange "signals.dlx" ──► queue "signals.dead-letter" ◄───────┼───────┘ rejected messages
                                     │      (fanout)                (quorum: 3 copies)                  │
                                     └─────────────────────────────────────────────────────────────────┘
                                     ┌──────────────────────── vhost "/" ─────────────────────────────┐
 load-generator ── AMQP 5672 ───────►│  queue "signals"  (PerfTest load testing only)                  │
                                     └─────────────────────────────────────────────────────────────────┘
```

The key ideas:

- **Producers never talk to the analyzer directly.** They publish to an **exchange**. The
  exchange routes each message to a **queue** by its **routing key**, and the analyzer reads the
  queue. Either side can be down for a while without the other noticing.
- **The routing key says what the message is:** `signal.<kind>.<site>`, for example
  `signal.flow.nyc2` or `signal.call.fra1`. The binding `signal.#` sends every signal to
  `signals.ingest`. Later you could add a second queue that receives only `signal.call.#`
  without changing any producer.
- **`signals.ingest` is a quorum queue.** Every message is stored on all 3 nodes, and RabbitMQ
  confirms it to the producer once 2 of the 3 have it. Any one node can fail without losing a message.
- **Bad messages aren't thrown away.** The analyzer rejects them, and RabbitMQ moves them through
  `signals.dlx` into `signals.dead-letter`, where a person can inspect them.
- **A vhost is a separate area inside RabbitMQ** with its own queues and permissions. The
  application lives in vhost `signals`, and the load generator in vhost `/`. They can't see each other.

## Ports

| Port | Protocol | Used by |
|---|---|---|
| 5671 | AMQP over TLS | The 4 microservices |
| 5672 | AMQP, plain | load-generator |
| 15671 | HTTPS management API | signal-setup |
| 15672 | HTTP management UI | The public web UI route (OpenShift adds HTTPS in front) |
| 15692 | Prometheus metrics | OpenShift's Prometheus |
| 4369, 25672 | Erlang clustering | RabbitMQ nodes talking to each other |

## Resources

| Pod | CPU request / limit | Memory request / limit |
|---|---|---|
| Each RabbitMQ node (×3) | 500m / 2 | 1 Gi / 2 Gi |
| load-generator | 100m / 500m | 256 Mi / 512 Mi |
| signal-analyzer | 50m / 500m | 96 Mi / 256 Mi |
| Each producer Job (×3) | 50m / 500m | 64 Mi / 192 Mi |
| signal-setup | 50m / 500m | 64 Mi / 128 Mi |

Everything fits in the Developer Sandbox quota of 3 CPUs requested for long-running pods. Jobs
count against a separate quota.

## The interactive version

The artifact **"Signal pipeline workflow"** animates all of this. You can step through a normal
message, a duplicate, an invalid message, a spoofing attempt, a node failure and a full queue,
and click any component for details.
