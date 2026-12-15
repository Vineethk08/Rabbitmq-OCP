# RabbitMQ cluster on OpenShift

This is a 3-node RabbitMQ 4.1.6 cluster (Erlang 27.3.4.6) running in a free
[OpenShift Developer Sandbox](https://developers.redhat.com/developer-sandbox). One script sets it
all up. A small sender runs all the time, pushing test messages through the cluster, so there's
always something to look at.

Every queue is a quorum queue, which keeps a copy on all 3 nodes. Any one node can go down and
you lose neither messages nor service.

**Full documentation, from setup to workflows and troubleshooting, is in [docs/](docs/README.md).**
This README covers the RabbitMQ cluster itself.

## Names at a glance

| Thing              | Name                                                    | Notes |
|--------------------|---------------------------------------------------------|                                                      
| The cluster        | rabbitmq-cluster                                        | Shown in the web UI and on every metric 
| The 3 nodes (pods) | rabbitmq-node-1, rabbitmq-node-2, rabbitmq-node-3       | One RabbitMQ node per pod 
| Their disks        |  data-rabbitmq-node-1/2/3                               | 5Gi each, kept even when pods stop 
| Address for apps   |  rabbitmq-cluster:5672                                  | `amqp://admin:<password>@rabbitmq-cluster:5672` 
| Web UI             | route:  rabbitmq-cluster                                | Public HTTPS link 
| Node-to-node DNS   |  rabbitmq-nodes                                         | e.g. `rabbitmq-node-2.rabbitmq-nodes` 
| Test sender        |  load-generator                                         | Publishes and consumes on the queue `signals` 
| Login              | secret:  rabbitmq-secret                                | User `admin`. The password is generated on the first deploy 

-------------------------------------------------------------------------------------------------------------------------------------------------------------------

## Deploy

1. In the OpenShift web console, click your name (top right), choose **Copy login command**, and run
   the `oc login ...` line it gives you.
2. From this folder, run:
   ```bash
   ./deploy.sh
   ```
   The first run takes about 5 minutes because it builds the image. When it finishes, it prints the
   web UI link and the login. You can run it again at any time: it won't rebuild the image or change
   the password.

---

## First thing to do when you open a terminal

Go through these in order. Each step says what you should see, and what to do if you don't.

### 1. Are you logged in, and to the right project?
```bash
oc whoami
oc project -q
```
**You should see** your sandbox user name, then a project name ending in `-dev`.

**If you get an error** like `Unauthorized`, your login has expired . Copy
the login command from the web console again.

### 2. Are the pods running?
```bash
oc get pods -l 'app in (rabbitmq,load-generator)'
```
**You should see** 4 pods, all `Running`:
```
NAME                             READY   STATUS    RESTARTS   AGE
rabbitmq-node-1                  1/1     Running   0          22m
rabbitmq-node-2                  1/1     Running   0          22m
rabbitmq-node-3                  1/1     Running   0          22m
load-generator-bf9578c5d-984k7   1/1     Running   0          13m
```
**If you see `No resources found`**, the sandbox has paused your project. It scales everything to 0
after about 12 hours. Your data is safe on the disks. Start it again:
```bash
oc scale statefulset rabbitmq-node --replicas=3
oc rollout status statefulset/rabbitmq-node     # waits until all 3 are ready, about 1-2 minutes
oc scale deployment load-generator --replicas=1
```
The nodes start one at a time (1, then 2, then 3), so for a minute you'll see some pods still
`ContainerCreating` or `0/1`. That's normal.

### 3. Have the 3 nodes formed one cluster?
```bash
oc exec rabbitmq-node-1 -- rabbitmq-diagnostics cluster_status
```
**You should see** `Cluster name: rabbitmq-cluster`, and all three nodes listed under both
**Disk Nodes** and **Running Nodes**:
```
Cluster name: rabbitmq-cluster

Running Nodes

rabbit@rabbitmq-node-1.rabbitmq-nodes.vineeth08-dev.svc.cluster.local
rabbit@rabbitmq-node-2.rabbitmq-nodes.vineeth08-dev.svc.cluster.local
rabbit@rabbitmq-node-3.rabbitmq-nodes.vineeth08-dev.svc.cluster.local
```
Further down, **Alarms** and **Network Partitions** should both say `(none)`.

You'll also see `Defaulted container "rabbitmq" out of: rabbitmq, erlang-cookie (init)` at the
top. That's harmless: OpenShift is telling you which of the pod's two containers it picked. Add
`-c rabbitmq` to any `oc exec` command to hide it.

**If a node is missing from Running Nodes**, it's still starting or has a problem. See
[When something's wrong](#when-somethings-wrong).

### 4. Are messages flowing?
```bash
oc logs deploy/load-generator --tail=3
```
**You should see** one line per minute like this:
```
time 780.000 s, sent: 13248 msg/s, received: 13201 msg/s, ... consumer latency: 9888/160034/239825/... µs
```
`sent` and `received` should be about the same. The latency numbers are in microseconds: min,
median, 75th, 95th, 99th percentile, max. So `160034` is a median of 160 ms.

### 5. Is every queue copied to all 3 nodes?
```bash
oc exec rabbitmq-node-1 -- rabbitmqctl list_queues name type messages consumers leader members
```
**You should see** each queue as `quorum`, with all three nodes under `members`. `messages` is how
many are waiting. With the sender running it should stay small and not keep growing.

### 6. Open the web UI
```bash
echo "https://$(oc get route rabbitmq-cluster -o jsonpath='{.spec.host}')"
oc get secret rabbitmq-secret -o jsonpath='{.data.password}' | base64 -d; echo
```
Open the link and log in as `admin` with the password the second line printed.
- **Overview** shows the message rates, plus a **Nodes** table with all three nodes in green.
- **Queues and Streams > signals** shows that queue's live graph.

If the link shows "Application is not available", the pods are paused (see step 2).

---

## Tests worth running

### Kill a node and check that no messages are lost

This is the main reason the cluster exists, so it's worth seeing for yourself. First, add this
helper to your terminal. It runs RabbitMQ's PerfTest tool inside the `load-generator` pod, which already
has the login. It also encodes the password, which matters if the password contains `@`, `:` or
`/`.
```bash
perftest() { oc exec deploy/load-generator -- sh -c 'P=$(printf %s "$RMQ_PASS" | sed "s/%/%25/g; s/@/%40/g; s/:/%3A/g; s#/#%2F#g"); exec java -jar /perf_test/perf-test.jar --uri "amqp://$RMQ_USER:$P@rabbitmq-cluster:5672/%2F" "$@"' sh "$@"; }
```
The helper only lasts until you close the terminal.

**1. Put 1,000 messages in a test queue, with nobody reading them:**
```bash
perftest --queue test-persist --auto-delete false --flag persistent --producers 1 --consumers 0 --pmessages 1000
```
It ends with `test stopped (Producer reached message limit)`.

**2. Check they're there, and find which node leads the queue.** Wait about 5 seconds first, because
the count updates every few seconds:
```bash
oc exec rabbitmq-node-1 -- rabbitmqctl list_queues name messages leader members
```
You'll see `test-persist  1000  rabbit@rabbitmq-node-3...` with all three nodes as members.

**3. Delete the leader's pod.** Use whichever node step 2 named:
```bash
oc delete pod rabbitmq-node-3
oc exec rabbitmq-node-1 -- rabbitmqctl list_queues name messages leader
```
Within seconds another node takes over as leader, and the count is still `1000`. OpenShift brings
the deleted pod back in about 20 seconds (watch with `oc get pods -l app=rabbitmq -w`, and press
Ctrl+C to stop watching). It rejoins and catches up on its own.

**4. Read the messages back and clean up:**
```bash
perftest --queue test-persist --auto-delete false --predeclared --producers 0 --consumers 1 --cmessages 1000
oc exec rabbitmq-node-1 -- rabbitmqctl delete_queue test-persist
```

### Short load test (1 minute)
```bash
perftest --queue load-test --producers 2 --consumers 2 --size 1000 --time 60 --flag persistent
```
It prints a line every second with the send and receive rates, and a summary at the end. The
`load-test` queue deletes itself when the test stops. The `load-generator` sender keeps running alongside
it, so the two share the cluster.

### How fast can it go?

Raise `--rate` in [openshift/load-generator.yaml](openshift/load-generator.yaml) and run
`oc apply -f openshift/load-generator.yaml`. Then watch `oc logs deploy/load-generator -f`.

As a reference point, with `--rate 20000` this cluster managed about **13,000-15,000 msg/s**, at a
median latency of about **160-260 ms**. At `--rate 100` it was 100 msg/s at about **5 ms**. When
`sent` stays below the rate you asked for, or latency climbs into the hundreds of milliseconds, the
cluster is at its limit. The messages are persistent, so each one is written to disk on 2 of the 3
nodes before it counts as delivered. That's the main cost.

To stop the sender, or start it again:
```bash
oc scale deployment load-generator --replicas=0
oc scale deployment load-generator --replicas=1
```

---

## When something's wrong

### Quick health check of one node
```bash
oc exec rabbitmq-node-1 -- rabbitmq-diagnostics check_running            # "fully booted and running"
oc exec rabbitmq-node-1 -- rabbitmq-diagnostics alarms                   # "reported no alarms"
oc exec rabbitmq-node-1 -- rabbitmq-diagnostics check_port_connectivity  # 5672, 15672, 15692, 25672 all reachable
```
Swap in `rabbitmq-node-2` or `-3` to check the others.

### Find out why a pod won't start
```bash
oc get pods -l app=rabbitmq                         # look at STATUS and RESTARTS
oc describe pod rabbitmq-node-2                     # the Events section at the bottom tells you why
oc logs rabbitmq-node-2                             # RabbitMQ's own log
oc logs rabbitmq-node-2 --previous                  # log from before the last crash
oc get events --sort-by=.lastTimestamp | tail -20   # everything that happened recently in the project
```

### Look inside RabbitMQ
```bash
# Raft state of one queue on every node: who leads, and whether the copies are keeping up
oc exec rabbitmq-node-1 -- rabbitmq-queues quorum_status signals

# Who is connected. A state of "flow" means RabbitMQ is briefly slowing a publisher down. That's normal under heavy load.
oc exec rabbitmq-node-1 -- rabbitmqctl list_connections user peer_host state

# What the memory is used for
oc exec rabbitmq-node-1 -- rabbitmq-diagnostics memory_breakdown --unit mb

# Free disk, and the limit where publishers get blocked (1GB)
oc exec rabbitmq-node-1 -- rabbitmq-diagnostics status | grep -A3 "Free Disk"

# CPU and memory per pod, as OpenShift sees them
oc adm top pods -l app=rabbitmq
```

### Common problems

| What you see | What it means | What to do |
|---|---|---|
| `No resources found`, or pods at `0/0` | The sandbox paused the project after about 12 hours | Scale back up (step 2 above) |
| A pod stuck in `Pending` | The project ran out of CPU or memory quota | `oc describe pod <name>`, then check `oc describe quota` |
| A pod in `CrashLoopBackOff` | RabbitMQ fails on startup | `oc logs <pod> --previous` |
| Readiness probe failed, in the first minute | The node is still booting | Nothing. It goes away once port 5672 answers |
| An app gets `Connection refused` while the pods are fine | Often a password with `@`, `:` or `/` that isn't encoded in the URL | Encode it (`@` becomes `%40`), as the `perftest` helper does |
| `sent` much lower than `--rate`, or high latency | The cluster is at its limit | Lower `--rate` in `load-generator.yaml` |
| Publishers block and `alarms` shows `memory` or `disk` | A node passed 60% of its 2Gi memory, or has less than 1GB disk free | Read the queue backlog faster, or lower the rate |
| A queue has fewer than 3 `members` | It was created while some nodes were starting | It repairs itself within a few minutes. To fix it now: `oc exec rabbitmq-node-1 -- rabbitmq-queues grow rabbit@rabbitmq-node-2.rabbitmq-nodes.<project>.svc.cluster.local all` |

---

## Metrics in Prometheus

Every node serves Prometheus metrics on port 15692, and OpenShift's built-in Prometheus collects
them every 5 seconds ([openshift/podmonitor.yaml](openshift/podmonitor.yaml)).

In the web console, go to **Observe > Metrics**, choose **Custom query**, and try:

| Query | Shows |
|---|---|
| `up{pod=~"rabbitmq-node-.*"}` | `1` for each node being collected |
| `sum(rate(rabbitmq_global_messages_received_total[5m]))` | Messages in per second |
| `sum(rate(rabbitmq_global_messages_delivered_total[5m]))` | Messages out per second |
| `rabbitmq_queue_messages_ready` | Messages waiting, per node |
| `rabbitmq_process_resident_memory_bytes` | Memory per node (limit is 2Gi) |
| `rabbitmq_disk_space_available_bytes` | Free disk per node |

To read the raw numbers from a terminal instead:
```bash
oc port-forward pod/rabbitmq-node-1 15692:15692      # leave running, then in a second terminal:
curl -s localhost:15692/metrics | grep -v '^#' | head -40
```

---

## What each file does

| File | What it does |
|---|---|
| [Dockerfile](Dockerfile) | The official RabbitMQ image, pinned to an exact version. It turns on the web UI, Prometheus metrics and Kubernetes discovery, and sets the permissions OpenShift needs (it runs containers as a random user) |
| [deploy.sh](deploy.sh) | Builds the image and creates the login (first run only), applies everything, waits for the nodes and prints the link |
| [openshift/build.yaml](openshift/build.yaml) | Builds the image inside OpenShift and stores it in the project |
| [openshift/statefulset.yaml](openshift/statefulset.yaml) | The 3 nodes, `rabbitmq-node-1/2/3`, each with its own 5Gi disk. They start one at a time |
| [openshift/services.yaml](openshift/services.yaml) | `rabbitmq-cluster`, the address apps use, and `rabbitmq-nodes`, which gives each node a fixed DNS name so the nodes can find each other. It also asks OpenShift for the TLS certificate (secret `rabbitmq-tls`) |
| [openshift/configmap.yaml](openshift/configmap.yaml) | RabbitMQ settings: the cluster name, nodes 2 and 3 joining node 1, quorum queues by default, automatic repair of missing copies, the memory and disk limits, and the TLS ports 5671 and 15671 |
| [openshift/route.yaml](openshift/route.yaml) | The public HTTPS link to the web UI |
| [openshift/podmonitor.yaml](openshift/podmonitor.yaml) | Has OpenShift's Prometheus collect the metrics |
| [openshift/load-generator.yaml](openshift/load-generator.yaml) | The always-on test sender. Its image builds itself the first time you apply it |
| [services/](services/README.md) | Three Python microservices sending IP and communication signals over TLS, plus a processor that validates them and raises alerts. See its README |
| [operator/](operator/README.md) | The same cluster run by the RabbitMQ operators, kept for a cluster where you have cluster-admin |

## Remove everything

```bash
oc delete -f openshift/
oc delete pvc,secret -l app=rabbitmq     # deletes the disks and the password, which can't be undone
```
