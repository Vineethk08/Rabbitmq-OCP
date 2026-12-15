# RabbitMQ with the operators (kept for later)

The same 3-node cluster as the main setup, but run by the official RabbitMQ operators instead of
hand-written YAML. It's kept here for a cluster where you have **cluster-admin**. It doesn't work on
the Developer Sandbox, which doesn't allow installing operators.

> Not yet tested on a real cluster. The files were checked against the operators' own schemas
> (Cluster Operator v2.23.3, Messaging Topology Operator v1.20.6), but expect to fix small things
> on the first run.

## What the operators do for you

| Plain setup (`../openshift/`) | With the operators |
|---|---|
| You write the StatefulSet, services, config and secret | You write one short `RabbitmqCluster` ([cluster.yaml](cluster.yaml)) and the operator creates the rest |
| Custom image build ([Dockerfile](../Dockerfile)) | Stock image. The operator turns on the plugins |
| Scaling down safely needs manual RabbitMQ commands | Scaling up is a one-line change. Scaling down is still not supported (by design) |
| Upgrades: change the image and hope | Rolling upgrade, one node at a time, waiting until queues are safe |
| RabbitMQ sees the host's memory, not the pod limit | The operator sets RabbitMQ's memory from the pod limit |
| Queues and users created by hand in the web UI | Queues, users, permissions and policies as YAML ([topology.yaml](topology.yaml)) |

## Names

| What | Name |
|---|---|
| Pods | `rabbitmq-cluster-server-0`, `-1`, `-2` |
| Address for apps | `amqp://rabbitmq-cluster:5672` (the same as the plain setup) |
| Admin login | secret `rabbitmq-cluster-default-user` (created by the operator) |
| App login | secret `app-user-user-credentials` (created by the Topology Operator) |
| Disks | `persistence-rabbitmq-cluster-server-0`, `-1`, `-2` |
| Operators | namespace `rabbitmq-system` |

## Files

| File | What it does |
|---|---|
| [install-operators.sh](install-operators.sh) | Once per cluster, as cluster-admin: installs cert-manager, the Cluster Operator and the Topology Operator |
| [deploy.sh](deploy.sh) | Deploys or updates the cluster in the current project. Safe to re-run |
| [cluster.yaml](cluster.yaml) | The RabbitMQ cluster, the web UI route and Prometheus scraping |
| [topology.yaml](topology.yaml) | The `signals` queue, a 1 GiB queue-size limit, and an app user with its permissions |
| [load-generator.yaml](load-generator.yaml) | The always-on signal generator (a copy of the main one, using the operator's admin secret) |

## Deploy

**1. Check that you can install operators:**
```bash
oc auth can-i create customresourcedefinitions
```
This has to print `yes`. If it prints `no` (as on the sandbox), stop here.

**2. Install the operators. You only do this once per cluster:**
```bash
operator/install-operators.sh
```
It ends with `Operators installed`. Check that they're running:
```bash
oc get pods -n rabbitmq-system
```
```
NAME                                           READY   STATUS
messaging-topology-operator-xxxx               1/1     Running
rabbitmq-cluster-operator-xxxx                 1/1     Running
```

**3. Deploy the cluster into a project.** Use a project that doesn't run the plain setup, because
both use the name `rabbitmq-cluster`:
```bash
oc new-project rabbitmq-op
operator/deploy.sh
```
It waits until all 3 nodes are ready, then prints the web UI address, the username and the password.

## Check it

```bash
oc get rabbitmqcluster
```
```
NAME               ALLREPLICASREADY   RECONCILESUCCESS   AGE
rabbitmq-cluster   True               True               5m
```

```bash
oc exec rabbitmq-cluster-server-0 -c rabbitmq -- rabbitmqctl cluster_status | grep -A4 'Running Nodes'
```
This should list all 3 nodes.

```bash
oc get queues,policies,users,permissions
```
Each one should report `Ready` as `True`. If one doesn't, `oc describe` on it (for example `oc describe queue signals`)
says why.

```bash
oc exec rabbitmq-cluster-server-0 -c rabbitmq -- sh -c 'grep -rh total_memory /etc/rabbitmq/conf.d/'
```
This shows the memory limit the operator gave RabbitMQ.

The `perftest` helper and the load tests in the [main README](../README.md) work unchanged. They
run inside the `load-generator` pod.

## Day-to-day changes

Edit the YAML, then re-run `operator/deploy.sh` (or `oc apply -f` on that file).

- **More nodes:** set `replicas: 5` in [cluster.yaml](cluster.yaml). Going down again is not supported.
- **More CPU or memory:** change `resources`. The operator restarts the nodes one at a time.
- **Bigger disks:** raise `persistence.storage`. This only works if the storage class allows expansion.
- **Upgrade RabbitMQ:** change `image`. The operator rolls the nodes one at a time.
- **New queue or user:** add a `Queue` or `User` to [topology.yaml](topology.yaml).
- **Upgrade the operators:** change the versions at the top of
  [install-operators.sh](install-operators.sh) and run it again.

## Remove

The cluster, in its project:
```bash
oc delete -f operator/load-generator.yaml -f operator/topology.yaml -f operator/cluster.yaml
oc delete pvc -l app.kubernetes.io/name=rabbitmq-cluster   # any disks left behind: deletes the stored messages
```
The `signals` queue has `deletionPolicy: retain`, so deleting its YAML doesn't delete the queue.
Deleting the cluster and the disks does.

The operators, for the whole cluster. Only do this after every RabbitMQ cluster is gone:
```bash
oc delete -f https://github.com/rabbitmq/messaging-topology-operator/releases/download/v1.20.6/messaging-topology-operator-with-certmanager.yaml
oc delete -f https://github.com/rabbitmq/cluster-operator/releases/download/v2.23.3/cluster-operator.yml
```
Leave cert-manager in place if anything else on the cluster uses it.
