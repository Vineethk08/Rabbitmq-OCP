# RabbitMQ cluster on OpenShift Developer Sandbox

A 3-node RabbitMQ 4.1.6 cluster (Erlang 27.3.4.6) that you can deploy into your own free
[OpenShift Developer Sandbox](https://developers.redhat.com/developer-sandbox) with one command.

## Try it

1. Log in to your sandbox from a terminal (in the web console: your name > **Copy login command**):
   ```bash
   oc login --token=... --server=...
   ```
2. Deploy:
   ```bash
   ./deploy.sh
   ```
   Takes about 5 minutes the first time (it builds the image). At the end it prints the web UI
   link, username and password. Nothing secret is stored in this repo: the password is generated
   on your first run.
3. Open the link and log in. **Overview > Nodes** shows the 3 RabbitMQ nodes.

## See it working

```bash
# The 3 nodes form one cluster
oc exec rabbitmq-0 -- rabbitmq-diagnostics cluster_status

# Kill a node: the others keep running and OpenShift restarts it within a minute
oc delete pod rabbitmq-1
oc get pods -l app=rabbitmq -w
```

In the UI, create a queue under **Queues and Streams**: it becomes a *quorum* queue, which keeps a
copy of every message on all 3 nodes, so no message is lost when one node goes down.

## How it works

| File | What it does |
|---|---|
| `Dockerfile` | Official RabbitMQ image, plus permissions OpenShift needs (it runs containers as a random user) |
| `openshift/build.yaml` | Builds that image inside OpenShift |
| `openshift/statefulset.yaml` | Runs 3 RabbitMQ pods (`rabbitmq-0/1/2`), each with its own 5Gi disk |
| `openshift/services.yaml` | Gives each pod a fixed DNS name so they can find each other, plus the address apps use |
| `openshift/configmap.yaml` | RabbitMQ settings: nodes 1 and 2 join node 0; queues default to quorum queues |
| `openshift/route.yaml` | Public HTTPS link to the web UI |
| `openshift/signals.yaml` | Always-on sender: 100 messages/second to the queue `signals`, read back as they arrive |
| `deploy.sh` | Runs all of the above in order |

Apps in the same project connect to `amqp://admin:<password>@rabbitmq:5672`.

## Remove it

```bash
oc delete -f openshift/
oc delete pvc,secret -l app=rabbitmq
```
