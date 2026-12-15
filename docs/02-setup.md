# 2. Set up from scratch

This chapter goes from nothing to a fully running system. Every step says what it does, the
command to run, and what you should see. Don't move on until a step's check passes.

Total time: about 15 minutes, most of it waiting for builds.

## What you need

| What | Why | Check |
|---|---|---|
| A Red Hat Developer Sandbox account (free) or any OpenShift 4 project | Somewhere to run it | You can open the OpenShift web console |
| The `oc` command-line tool | Talks to OpenShift | `oc version` prints a client version |
| `git`, `bash`, `openssl` | Get the code; the scripts use bash and generate passwords with openssl | `openssl version` prints a version |

If you work in OpenShift Dev Spaces, all of these are already installed.

## Step 1: Log in to OpenShift

1. Open the OpenShift web console.
2. Click your name (top right), choose **Copy login command**, and log in again if asked.
3. Click **Display Token**, copy the `oc login --token=... --server=...` line, and run it in your terminal.

**Check:**
```bash
oc whoami
oc project -q
```
**You should see** your user name, then your project. On the sandbox the project ends in `-dev`,
for example `vineeth08-dev`.

**If you get `Unauthorized`**, the token has expired (they last about a day). Copy a new login command.

## Step 2: Get the code

```bash
git clone https://github.com/Vineethk08/Rabbitmq-OCP.git
cd Rabbitmq-OCP
```
**You should see** these folders: `openshift/` (RabbitMQ), `services/` (the microservices),
`operator/` (an alternative setup for later) and `docs/` (this documentation).

## Step 3: Deploy RabbitMQ

```bash
./deploy.sh
```

This is what the script does, in order:

| # | Action | Detail |
|---|---|---|
| 1 | Build the RabbitMQ image | Only the first time. It takes the official `rabbitmq:4.1.6-management` image, turns on the Prometheus and Kubernetes-discovery plugins, and fixes file permissions for OpenShift's random user IDs. About 2-3 minutes. |
| 2 | Create the admin login | Only the first time. Secret `rabbitmq-secret`: user `admin`, a random 24-character password, and a random Erlang cookie (the shared secret the nodes use to trust each other). |
| 3 | Apply everything in `openshift/` | The StatefulSet (3 nodes), the services, the settings, the web UI route, Prometheus scraping and the load generator. |
| 4 | Get a TLS certificate | Applying the `rabbitmq-cluster` service makes OpenShift create the secret `rabbitmq-tls`, a certificate for `rabbitmq-cluster.<project>.svc`, signed by OpenShift's service CA and renewed automatically. |
| 5 | Start the nodes one at a time | `rabbitmq-node-1` first, then 2, then 3. Nodes 2 and 3 find node 1 through Kubernetes and join it to form one cluster. |
| 6 | Print the login | The web UI link, the username and the password. |

**You should see** it end like this:
```
partitioned roll out complete: 3 new pods have been updated...

UI:       https://rabbitmq-cluster-<project>.apps.<cluster-domain>
Username: admin
Password: <random>
```

The first run takes about 5 minutes. Running it again is safe: it doesn't rebuild the image or
change the password, and it only restarts the nodes if their settings changed.

### Check 3a: all pods running
```bash
oc get pods -l 'app in (rabbitmq,load-generator)'
```
**You should see** 4 pods, all `1/1 Running`:
```
NAME                              READY   STATUS    RESTARTS   AGE
load-generator-586c5cf8f-4sn57    1/1     Running   0          3m
rabbitmq-node-1                   1/1     Running   0          4m
rabbitmq-node-2                   1/1     Running   0          4m
rabbitmq-node-3                   1/1     Running   0          5m
```

### Check 3b: one cluster, not three
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q cluster_status | grep -A4 'Running Nodes'
```
**You should see** all three nodes:
```
Running Nodes

rabbit@rabbitmq-node-1.rabbitmq-nodes.<project>.svc.cluster.local
rabbit@rabbitmq-node-2.rabbitmq-nodes.<project>.svc.cluster.local
rabbit@rabbitmq-node-3.rabbitmq-nodes.<project>.svc.cluster.local
```

### Check 3c: TLS is on
```bash
oc get secret rabbitmq-tls
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmq-diagnostics -q listeners | grep -E '5671|15671'
```
**You should see** the secret, and two TLS listeners:
```
Interface: [::], port: 15671, protocol: https, purpose: HTTP API over TLS (HTTPS)
Interface: [::], port: 5671, protocol: amqp/ssl, purpose: AMQP 0-9-1 and AMQP 1.0 over TLS
```

### Check 3d: no alarms
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmq-diagnostics -q alarms
```
**You should see** `Node rabbit@rabbitmq-node-1... reported no alarms`. An alarm means memory or
disk is short, and publishers are being blocked.

## Step 4: Deploy the microservices

```bash
services/deploy.sh
```

This is what the script does, in order:

| # | Action | Detail |
|---|---|---|
| 0 | Safety checks | Stops with a clear message if RabbitMQ isn't deployed, has no TLS certificate, or doesn't have 3 ready nodes. |
| 1 | Create 4 logins | Only the first time. One secret per service: `amqp-ipflow-exporter`, `amqp-netlink-poller`, `amqp-sip-event-feed` and `amqp-signal-analyzer`, each with a random 48-character password. |
| 2 | Build the image | Uploads the `services/` folder and builds `signal-services:latest` on OpenShift: Red Hat UBI 9 with Python 3.12, plus `pika` checked by hash. About 1-2 minutes. |
| 3 | Shared config and network lockdown | ConfigMap `signals-service-ca`, which OpenShift fills with its CA certificate so the services can verify RabbitMQ. NetworkPolicy `signal-services`, which allows the service pods to reach only RabbitMQ's TLS ports and DNS. |
| 4 | Run signal-setup | A Job that logs in to RabbitMQ's management API over HTTPS as admin and creates the vhost `signals`, the exchanges `signals` and `signals.dlx`, the queues `signals.ingest` and `signals.dead-letter`, 2 policies, and the 4 users with their permissions and limits. Safe to repeat. |
| 5 | Start signal-analyzer | The Deployment, then it waits until the analyzer is connected and consuming. |

**You should see** the build log scroll past, then:
```
Push successful
configmap/signals-service-ca created
networkpolicy.networking.k8s.io/signal-services created
job.batch/signal-setup created
RabbitMQ setup done
deployment.apps/signal-analyzer created
deployment "signal-analyzer" successfully rolled out

Deployed. Send signals with: services/run-signals.sh
```

### Check 4a: setup created everything
```bash
oc logs job/signal-setup
```
**You should see** JSON log lines ending with:
```
... "message": "user ready", "user": "ipflow-exporter", "role": "producer"}
... "message": "user ready", "user": "netlink-poller", "role": "producer"}
... "message": "user ready", "user": "sip-event-feed", "role": "producer"}
... "message": "user ready", "user": "signal-analyzer", "role": "consumer"}
... "message": "bootstrap complete", "vhost": "signals", "exchange": "signals", "queue": "signals.ingest"}
```

### Check 4b: the analyzer is connected over TLS
```bash
oc logs deploy/signal-analyzer
```
**You should see:**
```
... "message": "starting", "queue": "signals.ingest", "prefetch": 100, ...}
... "message": "connected to RabbitMQ", "amqp_host": "rabbitmq-cluster.<project>.svc", "amqp_port": 5671, "vhost": "signals", "tls": true, "attempt": 1}
... "message": "consuming", "queue": "signals.ingest", "prefetch": 100}
```
`"tls": true` and port `5671` confirm it's using the encrypted connection. `"attempt": 1` means
it got in first time.

### Check 4c: the queues exist and the analyzer is attached
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_queues -p signals name type messages consumers
```
**You should see:**
```
name                type    messages  consumers
signals.ingest      quorum  0         1
signals.dead-letter quorum  0         0
```
`consumers 1` on `signals.ingest` is the analyzer.

### Check 4d: the logins are restricted
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_permissions -p signals
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_topic_permissions -p signals
```
**You should see:**
```
user              configure  write       read
admin             .*         .*          .*
ipflow-exporter   ^$         ^signals$   ^$
netlink-poller    ^$         ^signals$   ^$
sip-event-feed    ^$         ^signals$   ^$
signal-analyzer   ^$         ^$          ^signals\.ingest$

user              exchange  write                              read
ipflow-exporter   signals   ^signal\.flow\.[a-z0-9-]+$         ^$
netlink-poller    signals   ^signal\.interface\.[a-z0-9-]+$    ^$
sip-event-feed    signals   ^signal\.call\.[a-z0-9-]+$         ^$
```
`^$` means "nothing". The producers can only write to the exchange `signals`, each only with its
own routing keys. The analyzer can only read `signals.ingest`.

## Step 5: First run

```bash
services/run-signals.sh
```
Chapter 3 explains this run and what to watch in detail. In short, about a minute later you
should see one line per producer with `"sent": 5000`.

## Step 6: Prove the security rules

```bash
services/security-check.sh
```
**You should see** three `PASS` lines. [Chapter 5](05-security.md#prove-it-servicessecurity-checksh)
explains each one.

You're done. The system is deployed and verified.

## Coming back later

The Developer Sandbox scales everything to 0 after about 12 hours. Your data and settings are
kept on the disks and in the secrets. To bring everything back:
```bash
./deploy.sh
services/deploy.sh
```
