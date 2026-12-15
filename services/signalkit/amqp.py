"""RabbitMQ connections: TLS with certificate and hostname checks, timeouts, and retry with backoff."""
from __future__ import annotations

import logging
import random
import signal
import ssl
import threading
from typing import Optional

import pika
from pika.adapters.utils.connection_workflow import AMQPConnectorException
from pika.exceptions import AMQPConnectionError

from .config import AmqpSettings

log = logging.getLogger(__name__)

# Everything a failed connection attempt can raise. pika passes some low-level errors through
# unwrapped: handshake timeouts (AMQPConnectorException), and TLS and socket errors (OSError).
CONNECT_ERRORS = (AMQPConnectionError, AMQPConnectorException, OSError)


def connection_parameters(settings: AmqpSettings) -> pika.ConnectionParameters:
    ssl_options = None
    if settings.tls:
        # Verifies the server certificate against our CA and checks it was issued for this hostname
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=settings.ca_file)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_options = pika.SSLOptions(context, server_hostname=settings.host)
    return pika.ConnectionParameters(
        host=settings.host,
        port=settings.port,
        virtual_host=settings.vhost,
        credentials=pika.PlainCredentials(settings.username, settings.password),
        ssl_options=ssl_options,
        heartbeat=settings.heartbeat,          # detects dead connections in both directions
        blocked_connection_timeout=60,         # give up if RabbitMQ blocks us (memory/disk alarm) this long
        socket_timeout=10,
        stack_timeout=30,
        connection_attempts=1,                 # retries are done by connect() below, with backoff
        client_properties={"connection_name": settings.connection_name},  # shown in the web UI
    )


def backoff(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    """Exponential backoff with jitter, so many clients don't reconnect at the same instant."""
    return random.uniform(0.5, 1.0) * min(cap, base * 2 ** min(attempt - 1, 10))


def describe(exc: BaseException) -> str:
    text = str(exc) or repr(exc)
    return f"{type(exc).__name__}: {text}"[:300]


def connect(settings: AmqpSettings, stop: threading.Event, max_attempts: int = 0) -> Optional[pika.BlockingConnection]:
    """Connect, retrying with backoff. Returns None if `stop` is set first.

    max_attempts=0 retries forever. Otherwise the last error is raised after that many attempts.
    """
    attempt = 0
    while not stop.is_set():
        attempt += 1
        try:
            connection = pika.BlockingConnection(connection_parameters(settings))
        except CONNECT_ERRORS as exc:  # network, TLS, login and vhost-access failures
            if max_attempts and attempt >= max_attempts:
                raise
            delay = backoff(attempt)
            log.warning("connection to RabbitMQ failed, retrying",
                        extra={"attempt": attempt, "retry_in_s": round(delay, 1), "reason": describe(exc)})
            stop.wait(delay)
            continue
        log.info("connected to RabbitMQ", extra={"amqp_host": settings.host, "amqp_port": settings.port,
                                                  "vhost": settings.vhost, "tls": settings.tls, "attempt": attempt})
        return connection
    return None


def close_quietly(connection: Optional[pika.BlockingConnection]) -> None:
    if connection is not None and connection.is_open:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 - already shutting down; nothing useful to do
            pass


def stop_on_signals() -> threading.Event:
    """Returns an event that is set on SIGTERM (OpenShift stopping the pod) or SIGINT (Ctrl+C)."""
    stop = threading.Event()

    def handler(signum, _frame):
        log.info("shutdown requested", extra={"signal": signal.Signals(signum).name})
        stop.set()

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)
    return stop
