# 3. Run and observe

## Start a run

Open **two terminals**.

**Terminal 1: watch the analyzer.** Leave this running.
```bash
oc logs -f deploy/signal-analyzer
```

**Terminal 2: send the signals.**
```bash
services/run-signals.sh            # 5,000 from each producer
services/run-signals.sh 1000       # or any other number, up to 9,999,999
```

What `run-signals.sh` does:
1. Deletes the previous run's Jobs. A Job can't be changed once created, so each run gets fresh ones.
2. Creates the 3 producer Jobs: `ipflow-exporter`, `netlink-poller` and `sip-event-feed`. They start together.
3. Checks every 3 seconds until all three have finished, then prints each one's last log line.
   If one fails, it prints that Job's last 10 log lines and exits with an error straight away.

**You should see** in terminal 2, after about a minute:
```
job.batch/ipflow-exporter created
job.batch/netlink-poller created
job.batch/sip-event-feed created
Sending 5000 signals from each of: ipflow-exporter netlink-poller sip-event-feed
Watch the processor in another terminal: oc logs -f deploy/signal-analyzer

ipflow-exporter: {... "message": "finished", "sent": 5000, "retries": 0, "seconds": 44.1, "rate_per_s": 113.3}
netlink-poller: {... "message": "finished", "sent": 5000, "retries": 0, "seconds": 43.7, "rate_per_s": 114.3}
sip-event-feed: {... "message": "finished", "sent": 5000, "retries": 0, "seconds": 66.7, "rate_per_s": 74.9}
```

## What to observe, and what it means

### Producer log lines

```bash
oc logs job/ipflow-exporter
```
Each producer logs one JSON object per line:

| `message` | When | Key fields |
|---|---|---|
| `starting` | Once at start | `source`, `count`, `rate_per_s` (`max` means as fast as confirms allow), `run_id` |
| `connected to RabbitMQ` | After each successful connect | `tls: true`, `attempt` (1 is normal; higher means it had to retry) |
| `progress` | Every 10% | `sent`, `of`, `retries` |
| `finished` | At the end | `sent`, `retries`, `seconds`, `rate_per_s` |
| `connection to RabbitMQ failed, retrying` | Warning | `reason`, `retry_in_s`. It's retrying with backoff; fine if it's occasional. |
| `publish failed, retrying` | Warning | `reason`, for example RabbitMQ refused it because the queue is full |
| `delivery failed` | Error, and the Job fails | `reason`: a permission problem, no route, or retries gave up |

**Healthy:** `"sent": 5000` and `"retries": 0`. A few retries are fine. They show the producer
recovering from a hiccup without losing anything.

**Speed:** about 75-115 signals a second per producer. Each message waits until RabbitMQ has it
on disk on 2 of 3 nodes before the next one is sent. That's the price of not losing anything.
The analyzer handles 230-290 a second, faster than all three producers together, so the queue never builds up.

### Analyzer log lines

The analyzer logs three kinds of lines.

**1. ALERT lines** (level `warning`), one per incident found:
```
{"level": "warning", "message": "ALERT internet host 203.0.113.149 connected to RDP on 172.16.187.130", "alert": "flow.exposed_service", "severity": "high", "details": {...}, "message_id": "..."}
{"level": "warning", "message": "ALERT 192.0.2.12 probed 20 ports on 10.7.215.60 within 60 s", "alert": "flow.port_scan", "severity": "high", ...}
{"level": "warning", "message": "ALERT edge-rtr-nyc2-01 TenGigE0/0/0/2 at 99% utilisation", "alert": "interface.congestion", "severity": "medium", ...}
{"level": "warning", "message": "ALERT poor call quality on sbc-sgp1-01: MOS 2.16, loss 10.84%", "alert": "call.poor_quality", "severity": "low", ...}
```
To see only alerts, or count them per rule:
```bash
oc logs deploy/signal-analyzer | grep ALERT
oc logs deploy/signal-analyzer | grep -o '"alert": "[a-z_.]*"' | sort | uniq -c
```

**2. A stats line every 30 seconds**, only when something new was processed:
```
{"message": "stats", "processed": 15000, "rate_per_s": 290.0, "flows": 5000, "interface_samples": 5000,
 "call_events": 5000, "alerts": 116, "duplicates": 0, "rejected": 0, "retried": 0}
```

| Field | Meaning | Healthy value after one run |
|---|---|---|
| `processed` | Valid signals analysed since the analyzer started | Goes up by 15,000 per run |
| `flows`, `interface_samples`, `call_events` | The same, per type | +5,000 each per run |
| `alerts` | Alerts raised | About 90-120 per run. The data is random, so it varies. |
| `duplicates` | Resent messages it recognised and skipped | 0, or a few after connection problems |
| `rejected` | Invalid messages moved to the dead-letter queue | 0 |
| `retried` | Messages put back because of an unexpected error | 0 |

These totals count from when the analyzer pod started. A restart resets them.

**3. `rejected message, moved to dead-letter queue`** (warning), with the `reason`. This should
only appear when something is wrong, or when you run the security check.

### The queues

```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_queues -p signals name messages consumers
```

| What you see | Meaning |
|---|---|
| `signals.ingest 0 1` after a run | Everything was processed. The analyzer is attached. |
| `signals.ingest` in the thousands during a run | Normal for a moment if the analyzer is busy. It should drain to 0. |
| `signals.ingest` growing and `consumers 0` | The analyzer isn't running. Check `oc get pods`. |
| `signals.dead-letter` above 0 | Some messages were rejected. Find out why in the analyzer's log (`grep rejected`). |

## Watch it in the web UI

Get the link and password:
```bash
echo "https://$(oc get route rabbitmq-cluster -o jsonpath='{.spec.host}')"
oc get secret rabbitmq-secret -o jsonpath='{.data.password}' | base64 -d; echo
```
Log in as `admin`. Then:

1. **Top right, set Virtual host to `signals`.** Otherwise you see the load generator's traffic mixed in.
2. **Overview:** start a run and watch **Message rates**. Publish climbs to about 300/s, and
   Deliver and Ack follow just behind. **Queued messages** stays near 0. The **Nodes** table
   shows all 3 nodes green.
3. **Connections:** during a run you'll see 4 connections named `ipflow-exporter run ...`,
   `netlink-poller run ...`, `sip-event-feed run ...` and `signal-analyzer`, each with a lock
   icon or `TLS` in the SSL/TLS column, and the right username.
4. **Queues and Streams > signals.ingest:**
   - **Details:** type `quorum`, **Leader** one node, **Members** all 3 nodes, **Consumers** 1.
   - **Policy:** `signals-ingest` (512 MiB limit, dead-lettering after 5 failed deliveries).
5. **Exchanges > signals > Bindings:** one binding to `signals.ingest` with key `signal.#`.
6. **Admin > Users:** the 4 service users with no tags, so they can't log in to this UI.

**Read a message without removing it.** Stop the analyzer for a moment, send a few signals, then look:
```bash
oc scale deploy/signal-analyzer --replicas=0
services/run-signals.sh 5
```
In the web UI, open **Queues and Streams > signals.ingest > Get messages**, set **Ack mode** to
`Nack message requeue true`, and click **Get Message(s)**. You'll see the JSON body and its
properties (`user_id`, `message_id`, `type`). Then start the analyzer again:
```bash
oc scale deploy/signal-analyzer --replicas=1
```

## Watch it in Prometheus

RabbitMQ's metrics are collected every 5 seconds. In the web console go to **Observe > Metrics**,
choose **Custom query**, and try:

| Query | What you should see during a run |
|---|---|
| `sum(rate(rabbitmq_global_messages_received_total[1m]))` | The total publish rate jumping by about 300/s (on top of the load generator) |
| `rabbitmq_queue_messages_ready` | Messages waiting. It stays low if the analyzer keeps up. |
| `rabbitmq_process_resident_memory_bytes` | Memory per node, well below the 2 GiB limit |
| `up{pod=~"rabbitmq-node-.*"}` | `1` for each of the 3 nodes |

Note: the load generator is currently set to 10,000 messages a second in vhost `/`. It dominates
the cluster-wide graphs. To see the signal traffic on its own, stop it for a while:
`oc scale deployment load-generator --replicas=0`.

## What "healthy" looks like: a checklist

| Check | Command | Healthy |
|---|---|---|
| Pods | `oc get pods` | 3 RabbitMQ nodes, signal-analyzer and load-generator `Running`. Producers `Completed` after a run. |
| Cluster | `oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q cluster_status` | 3 running nodes. Alarms and partitions `(none)`. |
| Analyzer connected | `oc logs deploy/signal-analyzer \| grep consuming` | One `consuming` line. Ready `1/1`. |
| Run completed | `services/run-signals.sh` | `"sent": 5000` for all three |
| Nothing lost | `list_queues -p signals` | `signals.ingest 0`, `signals.dead-letter 0` |
| Analysis done | the stats line | `processed` up by 15,000; `rejected 0` |
| Security | `services/security-check.sh` | 3 × `PASS` |
