"""Producer service: sends SIGNAL_COUNT signals of one kind to RabbitMQ, then exits.

Run as:  python -m signalkit.producer   (SIGNAL_SOURCE picks ipflow-exporter, netlink-poller or sip-event-feed)

Delivery guarantees:
- Every message is persistent and waits for a publisher confirm, so "sent" means stored on a
  majority of the RabbitMQ nodes.
- Messages are published as `mandatory`, so a message that matches no queue is an error, not lost.
- If the connection drops, the producer reconnects and sends the unconfirmed message again
  (at-least-once). Message IDs are deterministic per run, so the processor drops any duplicates.
- `user_id` is set to our RabbitMQ username. RabbitMQ refuses the message if it doesn't match the
  login, so the processor can trust who sent it.

Exit codes: 0 all sent, 1 delivery failed, 2 bad configuration, 130 stopped by SIGTERM/SIGINT.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from typing import Optional

import pika
from pika.exceptions import (AMQPChannelError, AMQPConnectionError, ChannelClosedByBroker,
                             NackError, UnroutableError)

from . import amqp, generators, logs, schema
from .config import AmqpSettings, ConfigError, env_choice, env_float, env_int, env_str

log = logging.getLogger("producer")

MAX_ATTEMPTS_PER_MESSAGE = 20


class Stopped(Exception):
    """Shutdown was requested."""


class DeliveryFailed(Exception):
    """A message could not be delivered and retrying won't help."""


class Publisher:
    """One connection and one channel in confirm mode, re-created whenever they break."""

    def __init__(self, settings: AmqpSettings, exchange: str, stop: threading.Event, connect_attempts: int) -> None:
        self.settings, self.exchange, self.stop = settings, exchange, stop
        self.connect_attempts = connect_attempts
        self.connection: Optional[pika.BlockingConnection] = None
        self.channel = None

    def _ensure_channel(self) -> None:
        if self.channel is not None and self.channel.is_open:
            return
        self.close()
        try:
            self.connection = amqp.connect(self.settings, self.stop, max_attempts=self.connect_attempts)
        except amqp.CONNECT_ERRORS as exc:
            raise DeliveryFailed(f"cannot connect to RabbitMQ: {amqp.describe(exc)}") from None
        if self.connection is None:
            raise Stopped()
        self.channel = self.connection.channel()
        self.channel.confirm_delivery()

    def publish(self, routing_key: str, body: bytes, properties: pika.BasicProperties) -> int:
        """Publishes one message and waits for its confirm. Returns how many retries it took."""
        for attempt in range(1, MAX_ATTEMPTS_PER_MESSAGE + 1):
            if self.stop.is_set():
                raise Stopped()
            try:
                self._ensure_channel()
                self.channel.basic_publish(self.exchange, routing_key, body, properties, mandatory=True)
                return attempt - 1
            except UnroutableError:
                raise DeliveryFailed(f"no queue is bound for routing key {routing_key}: has the bootstrap job run?") from None
            except NackError:
                reason = "RabbitMQ refused the message (queue full or node under pressure)"
            except ChannelClosedByBroker as exc:
                self.channel = None
                if exc.reply_code in (403, 404, 406):  # access refused / no such exchange / bad user_id
                    raise DeliveryFailed(f"RabbitMQ closed the channel: {exc.reply_code} {exc.reply_text}") from None
                reason = amqp.describe(exc)
            except (AMQPConnectionError, AMQPChannelError) as exc:
                self.close()
                reason = amqp.describe(exc)
            delay = amqp.backoff(attempt)
            log.warning("publish failed, retrying", extra={"attempt": attempt, "retry_in_s": round(delay, 1),
                                                           "reason": reason, "routing_key": routing_key})
            self.stop.wait(delay)
        raise DeliveryFailed(f"gave up after {MAX_ATTEMPTS_PER_MESSAGE} attempts")

    def close(self) -> None:
        amqp.close_quietly(self.connection)
        self.connection, self.channel = None, None


def main() -> int:
    logs.setup("producer")
    try:
        source = env_choice("SIGNAL_SOURCE", schema.SOURCES)
        count = env_int("SIGNAL_COUNT", 5000, 1, 10_000_000)
        rate = env_float("SIGNAL_RATE", 0.0, 0.0, 100_000.0)  # messages per second; 0 = as fast as confirms allow
        run_id = env_str("RUN_ID", str(uuid.uuid4()), pattern=r"[A-Za-z0-9._-]{1,64}")
        exchange = env_str("AMQP_EXCHANGE", "signals")
        connect_attempts = env_int("AMQP_CONNECT_ATTEMPTS", 10, 1, 1000)
        settings = AmqpSettings.from_env(connection_name=f"{source} run {run_id[:8]}")
    except ConfigError as exc:
        log.error("invalid configuration", extra={"reason": str(exc)})
        return 2
    if settings.username != source:
        log.error("credentials belong to another service",
                  extra={"reason": f"expected user {source}, got {settings.username}"})
        return 2

    stop = amqp.stop_on_signals()
    generator = generators.create(source, run_id)
    publisher = Publisher(settings, exchange, stop, connect_attempts)
    message_type = schema.SOURCES[source][0]
    progress_every = max(1, count // 10)
    sent = retries = 0
    started = time.monotonic()
    log.info("starting", extra={"source": source, "count": count, "rate_per_s": rate or "max", "run_id": run_id})

    try:
        for seq in range(1, count + 1):
            if rate:
                delay = started + seq / rate - time.monotonic()
                if delay > 0 and stop.wait(delay):
                    raise Stopped()
            routing_key, payload = next(generator)
            message = schema.validate(schema.envelope(source, run_id, seq, payload))
            body = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            properties = pika.BasicProperties(
                content_type="application/json", content_encoding="utf-8",
                delivery_mode=2,                      # persistent: written to disk
                message_id=message["message_id"], type=message_type, app_id=source,
                user_id=settings.username, timestamp=int(time.time()),
                headers={"schema": schema.SCHEMA_VERSION, "run_id": run_id, "seq": seq},
            )
            retries += publisher.publish(routing_key, body, properties)
            sent += 1
            if sent % progress_every == 0:
                log.info("progress", extra={"sent": sent, "of": count, "retries": retries})
    except Stopped:
        log.warning("stopped before finishing", extra={"sent": sent, "of": count})
        return 130
    except DeliveryFailed as exc:
        log.error("delivery failed", extra={"reason": str(exc), "sent": sent, "of": count})
        return 1
    except schema.SchemaError as exc:  # a bug in a generator: never send a bad message
        log.error("generated an invalid message", extra={"reason": str(exc), "seq": sent + 1})
        return 1
    finally:
        publisher.close()

    elapsed = time.monotonic() - started
    log.info("finished", extra={"sent": sent, "retries": retries, "seconds": round(elapsed, 1),
                                "rate_per_s": round(sent / elapsed, 1) if elapsed else sent})
    return 0


if __name__ == "__main__":
    sys.exit(main())
