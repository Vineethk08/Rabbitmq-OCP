# Rabbitmq-OCP
Deploying RabbitMQ on OCP: a 3-node RabbitMQ 4.1.6 (Erlang 27.3.4.6) cluster on OpenShift, built from a custom image.

## Layout

```
Dockerfile               RabbitMQ image (management, prometheus, k8s peer discovery), OpenShift-friendly permissions
docker-compose.yaml      Run a single broker on your own machine (reads .env)
.env.example             Template for .env (the real .env is git-ignored)
.sops.yaml               SOPS rules: which files are encrypted, and for which age keys
.dockerignore            Keeps the build upload small
openshift/
  01-configmap.yaml      Cluster formation, memory/disk alarms, queue membership growth
  02-services.yaml       Headless service (node DNS) + client service
  03-statefulset.yaml    3 RabbitMQ pods, 5Gi volume and 2Gi memory limit each
  04-route.yaml          HTTPS URL for the management UI
secrets/
  rabbitmq-secret.enc.yaml   Username, password, Erlang cookie (encrypted with SOPS + age)
loadtest/
  Dockerfile             PerfTest image that runs under OpenShift's random UID
  perf-job.sh            Start a PerfTest Job with any arguments
  perf-test-job.yaml     Ready-made 90s max-throughput test
```

## Run locally (laptop with podman or docker)

```bash
cp .env.example .env           # then set a real password in .env
podman compose up --build      # or: docker compose up --build
# UI: http://localhost:15672   AMQP: localhost:5672
```

## Deploy to OpenShift

```bash
# 1. Build the image in the cluster
oc new-build --name rabbitmq-ocp --binary --strategy docker
oc start-build rabbitmq-ocp --from-dir=. --follow
oc set image-lookup rabbitmq-ocp

# 2. Credentials + Erlang cookie (needs the age key, see "Secrets" below)
sops -d secrets/rabbitmq-secret.enc.yaml | oc apply -f -

# 3. Deploy
oc apply -f openshift/
oc get pods -l app=rabbitmq -w
```

## Use it

```bash
oc exec rabbitmq-0 -- rabbitmq-diagnostics cluster_status        # should list 3 running nodes
oc get route rabbitmq-management -o jsonpath='https://{.spec.host}{"\n"}'
oc get secret rabbitmq-secret -o jsonpath='{.data.password}' | base64 -d; echo
oc port-forward svc/rabbitmq 15672:15672 5672:5672               # reach it on localhost
oc scale statefulset rabbitmq --replicas=5                       # keep it odd
```

Apps inside the cluster connect to `amqp://rabbitmq:5672`.

## Secrets

Secrets are committed **encrypted** with [SOPS](https://github.com/getsops/sops) and [age](https://github.com/FiloSottile/age).
Only the values are encrypted; names and labels stay readable so diffs make sense.

| Secret | Where | In Git? |
|---|---|---|
| OpenShift credentials + Erlang cookie | `secrets/rabbitmq-secret.enc.yaml` | Yes, encrypted |
| Local docker-compose password | `.env` | No (git-ignored); `.env.example` is the template |
| age private key | `~/.config/sops/age/keys.txt` | **Never.** Back it up in a password manager |

```bash
sops secrets/rabbitmq-secret.enc.yaml                        # edit in $EDITOR, re-encrypted on save
sops -d secrets/rabbitmq-secret.enc.yaml | oc apply -f -     # push to OpenShift
sops -d secrets/rabbitmq-secret.enc.yaml | oc diff -f -      # compare with what's in the cluster
```

Give a teammate access: they run `age-keygen -o ~/.config/sops/age/keys.txt` and send you their
**public** key; add it to `.sops.yaml` (comma-separated), then run `sops updatekeys secrets/rabbitmq-secret.enc.yaml`.

Two traps:
- **Password:** `RABBITMQ_DEFAULT_PASS` is only used on the cluster's very first start. To change it later, run
  `oc exec rabbitmq-0 -- rabbitmqctl change_password admin '<new>'`, *then* update the encrypted secret.
- **Erlang cookie:** never change it on a running cluster. Nodes with different cookies cannot talk, so a
  rolling restart splits the cluster. Changing it means stopping all nodes at once.

Production: replace the encrypted file with an External Secrets Operator `ExternalSecret` that reads from
Vault or AWS Secrets Manager. The StatefulSet does not change, because it still reads `rabbitmq-secret`.

## Rebuild after changing the Dockerfile

```bash
oc start-build rabbitmq-ocp --from-dir=. --follow
oc rollout restart statefulset rabbitmq
```

## Remove everything

```bash
oc delete -f openshift/
oc delete pvc,secret -l app=rabbitmq
oc delete bc,is rabbitmq-ocp perf-test
```
