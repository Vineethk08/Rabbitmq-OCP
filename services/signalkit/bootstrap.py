"""Bootstrap job: creates everything the signal services need in RabbitMQ. Safe to run again.

Run as:  python -m signalkit.bootstrap

Uses the RabbitMQ management API over HTTPS with the admin login. It creates:

  vhost  signals                          isolated from everything else on the cluster ("/")
  exchange signals (topic)  ──signal.#──►  queue signals.ingest        (quorum, 3 copies)
  exchange signals.dlx (fanout) ────────►  queue signals.dead-letter   (quorum, 3 copies)
  policies: size limits, delivery limit 5, dead-lettering for signals.ingest

and one login per service, each allowed only what it needs (least privilege):

  ipflow-exporter     publish to exchange "signals", only with routing keys signal.flow.*
  netlink-poller  publish to exchange "signals", only with routing keys signal.interface.*
  sip-event-feed     publish to exchange "signals", only with routing keys signal.call.*
  signal-analyzer   consume from queue signals.ingest, nothing else

None of them can create or delete anything, open the web UI, or touch another vhost. Each may
open at most 2 connections, so a buggy or compromised service can't exhaust the broker.
"""
from __future__ import annotations

import base64
import json
import logging
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

from . import amqp, logs
from .config import ConfigError, env_bool, env_str, read_secret

log = logging.getLogger("bootstrap")

PRODUCERS = {"ipflow-exporter": "flow", "netlink-poller": "interface", "sip-event-feed": "call"}
CONSUMER = "signal-analyzer"
EXCHANGE, DLX = "signals", "signals.dlx"
QUEUE, DEAD_LETTER = "signals.ingest", "signals.dead-letter"


class ApiError(Exception):
    pass


class ManagementApi:
    def __init__(self, base_url: str, username: str, password: str, context: Optional[ssl.SSLContext]) -> None:
        self.base_url = base_url.rstrip("/")
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
        self.context = context

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=15, context=self.context) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read(500).decode("utf-8", "replace")
            raise ApiError(f"{method} {path.split('?')[0]} -> HTTP {exc.code}: {detail}") from None

    def put(self, path: str, body: Dict[str, Any]) -> None:
        self.call("PUT", path, body)

    def post(self, path: str, body: Dict[str, Any]) -> None:
        self.call("POST", path, body)


def q(name: str) -> str:
    """Encode a name for a URL path (the vhost "/" becomes %2F)."""
    return quote(name, safe="")


def wait_until_up(api: ManagementApi, timeout_s: int = 300) -> None:
    deadline, attempt = time.monotonic() + timeout_s, 0
    while True:
        attempt += 1
        try:
            overview = api.call("GET", "/api/overview")
            log.info("RabbitMQ is up", extra={"cluster": overview.get("cluster_name"),
                                               "version": overview.get("rabbitmq_version")})
            return
        except ApiError as exc:
            if "HTTP 401" in str(exc):
                raise ApiError("the admin login was refused (HTTP 401)") from None
            reason = str(exc)
        except (urllib.error.URLError, OSError) as exc:
            reason = amqp.describe(exc)
        if time.monotonic() > deadline:
            raise ApiError(f"RabbitMQ did not answer within {timeout_s} s: {reason}")
        delay = amqp.backoff(attempt, cap=15)
        log.warning("waiting for RabbitMQ", extra={"reason": reason, "retry_in_s": round(delay, 1)})
        time.sleep(delay)


def bootstrap(api: ManagementApi, admin_user: str, vhost: str, credentials_root: Path) -> None:
    v = q(vhost)
    api.put(f"/api/vhosts/{v}", {"description": "IP and communication signals",
                                 "default_queue_type": "quorum", "tags": "signals"})
    api.put(f"/api/permissions/{v}/{q(admin_user)}", {"configure": ".*", "write": ".*", "read": ".*"})

    api.put(f"/api/exchanges/{v}/{q(EXCHANGE)}", {"type": "topic", "durable": True, "auto_delete": False})
    api.put(f"/api/exchanges/{v}/{q(DLX)}", {"type": "fanout", "durable": True, "auto_delete": False})
    for queue in (QUEUE, DEAD_LETTER):
        api.put(f"/api/queues/{v}/{q(queue)}", {"durable": True, "auto_delete": False,
                                                "arguments": {"x-queue-type": "quorum"}})
    api.post(f"/api/bindings/{v}/e/{q(EXCHANGE)}/q/{q(QUEUE)}", {"routing_key": "signal.#"})
    api.post(f"/api/bindings/{v}/e/{q(DLX)}/q/{q(DEAD_LETTER)}", {"routing_key": ""})

    # Policies, not queue arguments, so the limits can be changed later without recreating queues
    api.put(f"/api/policies/{v}/signals-ingest", {
        "pattern": r"^signals\.ingest$", "apply-to": "queues", "priority": 10,
        "definition": {
            "max-length-bytes": 512 * 1024 * 1024,  # 512 MiB backlog, then publishers get a nack
            "overflow": "reject-publish",
            "delivery-limit": 5,                    # a message that fails 5 times is dead-lettered
            "dead-letter-exchange": DLX,
            "dead-letter-strategy": "at-least-once",  # dead-lettering can't lose messages
        }})
    api.put(f"/api/policies/{v}/signals-dead-letter", {
        "pattern": r"^signals\.dead-letter$", "apply-to": "queues", "priority": 10,
        "definition": {"max-length-bytes": 128 * 1024 * 1024, "overflow": "reject-publish"}})

    roles = {name: "producer" for name in PRODUCERS}
    roles[CONSUMER] = "consumer"
    for service, role in roles.items():
        username = read_secret(credentials_root / service / "username")
        password = read_secret(credentials_root / service / "password")
        if username != service:
            raise ConfigError(f"secret for {service} has username {username!r}, expected {service!r}")
        u = q(username)
        api.put(f"/api/users/{u}", {"password": password, "tags": ""})  # no tags: no web UI access
        if role == "producer":
            api.put(f"/api/permissions/{v}/{u}", {"configure": "^$", "write": f"^{EXCHANGE}$", "read": "^$"})
            api.put(f"/api/topic-permissions/{v}/{u}", {
                "exchange": EXCHANGE, "write": rf"^signal\.{PRODUCERS[service]}\.[a-z0-9-]+$", "read": "^$"})
        else:
            api.put(f"/api/permissions/{v}/{u}", {"configure": "^$", "write": "^$", "read": r"^signals\.ingest$"})
        api.put(f"/api/user-limits/{u}/max-connections", {"value": 2})
        api.put(f"/api/user-limits/{u}/max-channels", {"value": 4})
        log.info("user ready", extra={"user": username, "role": role})


def main() -> int:
    logs.setup("bootstrap")
    try:
        url = env_str("RABBITMQ_MGMT_URL")
        tls = url.startswith("https://")
        if not tls and not env_bool("ALLOW_INSECURE_HTTP", False):
            raise ConfigError("RABBITMQ_MGMT_URL must use https:// (set ALLOW_INSECURE_HTTP=true only for local tests)")
        context = None
        if tls:
            context = ssl.create_default_context(cafile=env_str("RABBITMQ_CA_FILE", "/var/run/secrets/rabbitmq-ca/service-ca.crt"))
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        admin_dir = Path(env_str("ADMIN_CREDENTIALS_DIR", "/var/run/secrets/rabbitmq-admin"))
        admin_user = read_secret(admin_dir / "username")
        api = ManagementApi(url, admin_user, read_secret(admin_dir / "password"), context)
        vhost = env_str("AMQP_VHOST", "signals", pattern=r"[A-Za-z0-9._-]{1,64}")
        credentials_root = Path(env_str("SERVICE_CREDENTIALS_ROOT", "/var/run/secrets/amqp"))
    except ConfigError as exc:
        log.error("invalid configuration", extra={"reason": str(exc)})
        return 2
    except (OSError, ssl.SSLError) as exc:
        log.error("cannot load the CA certificate", extra={"reason": amqp.describe(exc)})
        return 2

    try:
        wait_until_up(api)
        bootstrap(api, admin_user, vhost, credentials_root)
    except (ApiError, ConfigError) as exc:
        log.error("bootstrap failed", extra={"reason": str(exc)})
        return 1
    log.info("bootstrap complete", extra={"vhost": vhost, "exchange": EXCHANGE, "queue": QUEUE})
    return 0


if __name__ == "__main__":
    sys.exit(main())
