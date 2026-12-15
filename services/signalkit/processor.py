"""Processor service: consumes every signal from the queue signals.ingest, checks it, runs the
detection rules and logs alerts. Runs until stopped.

Run as:  python -m signalkit.processor

For each message:
1. Size, content type and JSON are checked, then the strict schema (schema.py).
2. The sender is checked: RabbitMQ guarantees `user_id` is the login that published the message,
   and it must match the message's `source`. A service can't pretend to be another.
3. Duplicates (same message_id, e.g. after a producer resent) are acknowledged and skipped.
4. The detection rules run (rules.py), and any alert is logged at WARNING level.
5. The message is acknowledged only after all of this succeeds.

A message that fails steps 1-2 is rejected without requeue, and RabbitMQ moves it to the queue
signals.dead-letter for inspection. An unexpected error requeues the message; after 5 failed
deliveries RabbitMQ dead-letters it too, so one bad message can't block the queue forever.
"""
from __future__ import annotations

import enum
import json
import logging
import sys
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, List, Optional, Tuple

from pika.exceptions import AMQPChannelError, AMQPConnectionError

from . import amqp, logs, schema
from .config import AmqpSettings, ConfigError, env_int, env_str
from .rules import Alert, DEFAULT_INTERNAL_NETWORKS, RuleEngine

log = logging.getLogger("processor")


class Outcome(enum.Enum):
    ACK = "ack"          # processed (or a duplicate): remove from the queue
    REJECT = "reject"    # invalid: send to the dead-letter queue
    RETRY = "retry"      # unexpected failure: put back on the queue


class SignalHandler:
    """The per-message logic, separate from RabbitMQ so it can be unit tested."""

    def __init__(self, rules: RuleEngine, dedupe_size: int = 200_000) -> None:
        self.rules = rules
        self.seen: "OrderedDict[str, None]" = OrderedDict()
        self.dedupe_size = dedupe_size
        self.stats: Counter = Counter()

    def handle(self, properties: Any, body: bytes) -> Tuple[Outcome, str, List[Alert], Optional[dict]]:
        if len(body) > schema.MAX_MESSAGE_BYTES:
            return Outcome.REJECT, f"message is {len(body)} bytes, limit is {schema.MAX_MESSAGE_BYTES}", [], None
        if properties.content_type != "application/json":
            return Outcome.REJECT, f"content type {properties.content_type!r} is not application/json", [], None
        try:
            message = schema.validate(json.loads(body.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return Outcome.REJECT, f"not valid JSON: {exc}", [], None
        except RecursionError:
            return Outcome.REJECT, "JSON is nested too deeply", [], None
        except schema.SchemaError as exc:
            return Outcome.REJECT, f"schema: {exc}", [], None

        if properties.user_id != message["source"]:
            return Outcome.REJECT, f"sent by user {properties.user_id!r} but claims source {message['source']!r}", [], message
        if properties.message_id != message["message_id"]:
            return Outcome.REJECT, "message_id property does not match the body", [], message

        if message["message_id"] in self.seen:
            self.stats["duplicates"] += 1
            return Outcome.ACK, "duplicate", [], message

        alerts = self.rules.evaluate(message)
        self.seen[message["message_id"]] = None
        if len(self.seen) > self.dedupe_size:
            self.seen.popitem(last=False)
        self.stats[message["type"]] += 1
        self.stats["alerts"] += len(alerts)
        return Outcome.ACK, "processed", alerts, message


class Health:
    """Files the OpenShift probes check: `alive` is touched every second while the loop runs,
    `ready` exists only while consuming from RabbitMQ."""

    def __init__(self, directory: str) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def beat(self) -> None:
        (self.dir / "alive").touch()

    def ready(self, is_ready: bool) -> None:
        path = self.dir / "ready"
        if is_ready:
            path.touch()
        elif path.exists():
            path.unlink()


class Processor:
    def __init__(self, settings: AmqpSettings, queue: str, prefetch: int, handler: SignalHandler,
                 health: Health, stop: threading.Event, stats_every_s: int) -> None:
        self.settings, self.queue, self.prefetch = settings, queue, prefetch
        self.handler, self.health, self.stop = handler, health, stop
        self.stats_every_s = stats_every_s
        self.last_stats = time.monotonic()
        self.processed_at_last_stats = 0

    def run(self) -> int:
        attempt = 0
        while not self.stop.is_set():
            connection = amqp.connect(self.settings, self.stop)
            if connection is None:
                break
            try:
                channel = connection.channel()
                channel.basic_qos(prefetch_count=self.prefetch)  # at most this many unacked at once
                tag = channel.basic_consume(self.queue, self._on_message, auto_ack=False)
                self.health.ready(True)
                log.info("consuming", extra={"queue": self.queue, "prefetch": self.prefetch})
                attempt = 0
                while not self.stop.is_set():
                    connection.process_data_events(time_limit=1)
                    self.health.beat()
                    self._maybe_log_stats()
                channel.basic_cancel(tag)  # unacked messages go back to the queue for the next consumer
                connection.close()
            except (AMQPConnectionError, AMQPChannelError) as exc:
                attempt += 1
                delay = amqp.backoff(attempt)
                log.warning("lost connection to RabbitMQ, reconnecting",
                            extra={"reason": amqp.describe(exc), "retry_in_s": round(delay, 1)})
                amqp.close_quietly(connection)
                self.stop.wait(delay)
            finally:
                self.health.ready(False)
                self.health.beat()
        self._log_stats(final=True)
        return 0

    def _on_message(self, channel, method, properties, body: bytes) -> None:
        try:
            outcome, reason, alerts, message = self.handler.handle(properties, body)
        except Exception:  # noqa: BLE001 - a bug must not kill the consumer; the message is retried
            log.exception("unexpected error, message will be retried",
                          extra={"routing_key": method.routing_key, "redelivered": method.redelivered})
            outcome, reason, alerts, message = Outcome.RETRY, "error", [], None

        for alert in alerts:
            details = {k: v for k, v in alert.details.items() if k != "key"}
            log.warning(f"ALERT {alert.summary}", extra={"alert": alert.rule, "severity": alert.severity,
                                                         "details": details, "message_id": message["message_id"]})

        if outcome is Outcome.ACK:
            channel.basic_ack(method.delivery_tag)
        elif outcome is Outcome.REJECT:
            self.handler.stats["rejected"] += 1
            log.warning("rejected message, moved to dead-letter queue",
                        extra={"reason": reason[:500], "routing_key": method.routing_key,
                               "sender": properties.user_id, "message_id": properties.message_id})
            channel.basic_reject(method.delivery_tag, requeue=False)
        else:
            self.handler.stats["retried"] += 1
            channel.basic_nack(method.delivery_tag, requeue=True)

    def _maybe_log_stats(self) -> None:
        if time.monotonic() - self.last_stats >= self.stats_every_s:
            self._log_stats()

    def _log_stats(self, final: bool = False) -> None:
        stats = self.handler.stats
        processed = sum(stats[t] for t in ("ip.flow", "ip.interface", "comm.sip"))
        elapsed = max(time.monotonic() - self.last_stats, 0.001)
        rate = (processed - self.processed_at_last_stats) / elapsed
        if processed != self.processed_at_last_stats or final:
            log.info("final stats" if final else "stats", extra={
                "processed": processed, "rate_per_s": round(rate, 1),
                "flows": stats["ip.flow"], "interface_samples": stats["ip.interface"], "call_events": stats["comm.sip"],
                "alerts": stats["alerts"], "duplicates": stats["duplicates"],
                "rejected": stats["rejected"], "retried": stats["retried"]})
        self.last_stats, self.processed_at_last_stats = time.monotonic(), processed


def main() -> int:
    logs.setup("processor")
    try:
        queue = env_str("AMQP_QUEUE", "signals.ingest")
        prefetch = env_int("AMQP_PREFETCH", 100, 1, 10_000)
        dedupe = env_int("DEDUPE_CACHE_SIZE", 200_000, 1_000, 10_000_000)
        stats_every = env_int("STATS_INTERVAL_S", 30, 5, 3600)
        networks = env_str("INTERNAL_NETWORKS", ",".join(DEFAULT_INTERNAL_NETWORKS)).split(",")
        rules = RuleEngine(internal_networks=[n.strip() for n in networks if n.strip()])
        health = Health(env_str("HEALTH_DIR", "/tmp/health"))
        settings = AmqpSettings.from_env(connection_name="signal-analyzer")
    except (ConfigError, ValueError) as exc:
        log.error("invalid configuration", extra={"reason": str(exc)})
        return 2
    stop = amqp.stop_on_signals()
    log.info("starting", extra={"queue": queue, "prefetch": prefetch, "internal_networks": networks})
    return Processor(settings, queue, prefetch, SignalHandler(rules, dedupe), health, stop, stats_every).run()


if __name__ == "__main__":
    sys.exit(main())
