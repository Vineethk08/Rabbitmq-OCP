# 5. Security

Security is in layers. A message has to pass every layer, and each layer is checked on the live
cluster by a command in this chapter.

## The layers

| Layer | Measure | Where it's set |
|---|---|---|
| **Transport** | TLS 1.2 or 1.3 on AMQP (5671) and the management API (15671). The certificate is issued by OpenShift's service CA for `rabbitmq-cluster.<project>.svc` and renewed automatically. | `openshift/services.yaml` (annotation), `openshift/configmap.yaml` (listeners) |
| **Server identity** | Every service checks RabbitMQ's certificate against the service CA and checks the hostname *before* sending its password. | `services/signalkit/amqp.py` |
| **Identity** | One RabbitMQ user per service, each with a random 48-character password that exists only in an OpenShift Secret. | `services/deploy.sh` |
| **Least privilege** | Producers: write only to exchange `signals`, and only their own routing keys. Analyzer: read only `signals.ingest`. Nobody can create, delete or configure anything. | `services/signalkit/bootstrap.py` |
| **No UI access** | The service users have no tags, so they can't log in to the web UI or the management API. | `bootstrap.py` |
| **Isolation** | The application lives in its own vhost, `signals`. The load generator and the admin's tests in `/` can't touch it. | `bootstrap.py` |
| **Sender authenticity** | Every message carries `user_id`, and RabbitMQ refuses it if it isn't the authenticated login. The analyzer also rejects a message whose `source` doesn't match. | `producer.py`, `processor.py` |
| **Resource limits** | Each service user may open at most 2 connections and 4 channels. | `bootstrap.py` |
| **Input validation** | A strict schema: no unknown fields, correct types, valid IPs, numbers in range, no control characters, at most 16 KB. Failures go to the dead-letter queue. | `services/signalkit/schema.py` |
| **Overload protection** | `signals.ingest` is capped at 512 MiB, and the dead-letter queue at 128 MiB. Publishers get refused instead of the disks filling. | `bootstrap.py` (policies) |
| **Secrets handling** | Passwords are mounted as files with mode 0440, never as environment variables, and never logged. Each pod mounts only its own login. signal-setup gets the admin's username and password but not the Erlang cookie. | `services/openshift/*.yaml` |
| **Pod hardening** | Non-root, read-only root filesystem, all Linux capabilities dropped, no privilege escalation, seccomp `RuntimeDefault`, no OpenShift API token, CPU and memory limits. | `services/openshift/*.yaml` |
| **Network** | NetworkPolicy: nothing may connect *to* the service pods. They may connect only to RabbitMQ's TLS ports and DNS. | `services/openshift/base.yaml` |
| **Supply chain** | Base image pinned to an exact build (`ubi9/python-312:9.9-1797267368`), RabbitMQ image pinned by digest, Python packages pinned and verified by hash. | `services/Dockerfile`, `Dockerfile`, `requirements.txt` |

## Prove it: services/security-check.sh

```bash
services/security-check.sh
```
It starts a temporary pod that removes itself, and runs three attacks:

**You should see:**
```
== Checks 1 and 2: logged in as netlink-poller
PASS  wrong routing key: refused with 403 ACCESS_REFUSED - write access to topic 'signal.call.fra1' in exchange 'signals' in vhost 'signals' refused for user 'netlink-poller'
PASS  fake sender: refused with 406 PRECONDITION_FAILED - user_id property set to 'sip-event-feed' but authenticated user was 'netlink-poller'

== Check 3: an invalid message (sent as admin)
SENT  invalid message (routing key signal.flow.test); signal-analyzer should reject it
signals.dead-letter: 0 -> 1 messages
PASS  invalid message was rejected into the dead-letter queue

Reason logged by the analyzer:
"reason": "schema: schema: missing; message_id: missing; source: missing; type: missing; run_id: missing"
```

What each check proves:

1. **Wrong routing key.** Using netlink-poller's real login, it tries to publish a call event
   (`signal.call.fra1`). RabbitMQ refuses with `403`, because the topic permission only allows
   `signal.interface.*`. A compromised producer can't inject other kinds of signals.
2. **Fake sender.** Same login, but the message claims `user_id=sip-event-feed`. RabbitMQ refuses
   with `406`, because `user_id` must equal the authenticated user. Nobody can forge where a message came from.
3. **Invalid message.** The admin, who is allowed to publish, sends `{"hello": "world"}`. RabbitMQ
   accepts it, since it doesn't look inside messages, but the analyzer's schema check fails and the
   message lands in `signals.dead-letter` instead of being analysed. The reason lists every
   missing field. (The first `schema:` is the type of check, the second is the missing field
   called `schema`.)

After check 3, `signals.dead-letter` holds that test message. To empty it, open it in the web UI
(vhost `signals`) and click **Purge Messages**, or run:
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl purge_queue -p signals signals.dead-letter
```

## Other checks you can run

**The connections really are TLS.** During a run:
```bash
oc exec rabbitmq-node-1 -c rabbitmq -- rabbitmqctl -q list_connections user vhost ssl ssl_protocol
```
**You should see** every service user in vhost `signals` with `true` and `tlsv1.3`. The `admin`
rows in vhost `/` with `false` are the load generator, which uses the plain port by design:
```
user             vhost    ssl    ssl_protocol
signal-analyzer  signals  true   tlsv1.3
admin            /        false
admin            /        false
admin            /        false
```

**The pods are hardened:**
```bash
oc get pod -l app.kubernetes.io/name=signal-analyzer -o jsonpath='{.items[0].spec.containers[0].securityContext}'; echo
oc exec deploy/signal-analyzer -- id
oc exec deploy/signal-analyzer -- touch /test-write
```
The first command shows `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false` and
capabilities `drop: ["ALL"]`. The second shows a random high user ID such as
`uid=1012730000`, not root. The third fails (`command terminated with exit code 1`) because the
filesystem is read-only.

**The service users can't use the web UI or management API:**
```bash
PW=$(oc get secret amqp-netlink-poller -o jsonpath='{.data.password}' | base64 -d)
curl -s -o /dev/null -w '%{http_code}\n' -u "netlink-poller:$PW" "https://$(oc get route rabbitmq-cluster -o jsonpath='{.spec.host}')/api/overview"
```
**You should see** `401`: the password is right, but the user has no management tag.

## What is not covered yet

These are deliberate limits of a sandbox setup. Handle them before production.

| Limit | Risk | Fix for production |
|---|---|---|
| Plain ports 5672 and 15672 are still open | The load generator and the web UI route use them without TLS inside the cluster | Move both to TLS and remove the plain listeners |
| RabbitMQ doesn't check client certificates | A stolen password works from anywhere inside the project | Mutual TLS (`ssl_options.verify = verify_peer`), with a certificate per service |
| Any pod in the project can reach RabbitMQ | The sandbox's own network policies allow all traffic within the project | A NetworkPolicy on the RabbitMQ pods that allows only the labelled services |
| The admin password lives in one secret, shared with the load generator | Reading that secret gives full control | A separate low-privilege user for the load generator; restrict who can read secrets |
| Alerts are only log lines | Nobody gets paged | Publish alerts to a queue, or send them to an alerting system |
| Certificate renewal needs a RabbitMQ restart | The certificate lasts about 2 years, but RabbitMQ only reads it at start | Restart the nodes after renewal: `oc rollout restart statefulset/rabbitmq-node` |
