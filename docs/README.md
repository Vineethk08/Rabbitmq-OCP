# Signal pipeline on OpenShift: documentation

Three Python microservices send IP and communication signals over TLS to a 3-node RabbitMQ
cluster on OpenShift. A fourth microservice checks every signal and raises alerts.

These pages take you from an empty OpenShift project to a verified, running system, and explain
what happens at every step and what you should see.

## Read in this order

| Chapter | What it covers |
|---|---|
| [1. Overview](01-overview.md) | What the system does, every component, and how they connect |
| [2. Set up from scratch](02-setup.md) | Every step from logging in to a fully deployed system, with the expected output of each |
| [3. Run and observe](03-run-and-observe.md) | Sending signals, reading the logs, the web UI and metrics, and what "healthy" looks like |
| [4. Workflows](04-workflows.md) | The life of one message, the detection rules, and the failure scenarios you can try yourself |
| [5. Security](05-security.md) | Every security measure, and the commands that prove each one works |
| [6. Operations and troubleshooting](06-operations.md) | Starting, stopping, changing, rebuilding and removing things; fixing common problems |
| [7. Reference](07-reference.md) | Files, settings, message format, ports, names and a glossary |

## The short version

If everything is already set up and you just want to see it work:

```bash
oc login ...                          # from the web console: your name > Copy login command
./deploy.sh                           # RabbitMQ: 3 nodes with TLS, plus the load generator
services/deploy.sh                    # build, set up and start the microservices
oc logs -f deploy/signal-analyzer     # in a second terminal: live processing and alerts
services/run-signals.sh               # send 5,000 signals from each producer
services/security-check.sh            # prove the security rules hold
```

## At a glance

```
                       OpenShift project (Developer Sandbox)
 ┌───────────────────────────────────────────────────────────────────────────────────┐
 │                                                                                   │
 │  ipflow-exporter ──┐                 RabbitMQ cluster (rabbitmq-node-1, -2, -3)   │
 │  netlink-poller ───┼── TLS 5671 ──►  exchange "signals" ──► queue signals.ingest ─┼──► signal-analyzer ──► alerts (log)
 │  sip-event-feed ───┘                                         (3 copies)           │         │
 │                                      signals.dead-letter  ◄── rejected ───────────┼─────────┘
 │                                                                                   │
 │  load-generator ── AMQP 5672 ──►  queue "signals" in vhost /  (load testing only) │
 └───────────────────────────────────────────────────────────────────────────────────┘
```

An interactive, animated version of this workflow is in the artifact "Signal pipeline workflow"
(private to its owner until shared).
