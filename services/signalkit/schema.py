"""The message format (schema signals.v1) and its strict validation.

Every message is a JSON envelope:
    {"schema": "signals.v1", "message_id": "...", "source": "ipflow-exporter", "type": "ip.flow",
     "run_id": "...", "seq": 1, "emitted_at": "2026-12-15T10:00:00.000Z", "payload": {...}}

Validation is strict: unknown fields, wrong types, out-of-range numbers, bad IP addresses and
oversized strings are all rejected. Producers validate before sending; the processor validates
again on receipt, because it must never trust what arrives on the wire.
"""
from __future__ import annotations

import ipaddress
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = "signals.v1"
MAX_MESSAGE_BYTES = 16 * 1024

# source (also the RabbitMQ username) -> (message type, routing-key kind)
SOURCES: Dict[str, tuple] = {
    "ipflow-exporter": ("ip.flow", "flow"),
    "netlink-poller": ("ip.interface", "interface"),
    "sip-event-feed": ("comm.sip", "call"),
}

_ID_NAMESPACE = uuid.UUID("6f1c2b1e-8a43-4f5e-9d7a-3c1f0e2b9a10")
_MAX_U64 = 2**64 - 1


class SchemaError(ValueError):
    def __init__(self, errors: List[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors[:5]))


def utc_now_iso() -> str:
    return to_iso(datetime.now(timezone.utc))


def to_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def message_id(run_id: str, source: str, seq: int) -> str:
    """Same run, source and sequence number always give the same ID, so a resent message can be
    recognised as a duplicate."""
    return str(uuid.uuid5(_ID_NAMESPACE, f"{run_id}/{source}/{seq}"))


def envelope(source: str, run_id: str, seq: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "message_id": message_id(run_id, source, seq),
        "source": source,
        "type": SOURCES[source][0],
        "run_id": run_id,
        "seq": seq,
        "emitted_at": utc_now_iso(),
        "payload": payload,
    }


class _Fields:
    """Reads fields from one JSON object, collecting every problem instead of stopping at the first."""

    def __init__(self, data: Any, path: str, errors: List[str]) -> None:
        self.path, self.errors, self.seen = path, errors, set()
        if not isinstance(data, dict):
            errors.append(f"{path or 'message'}: must be an object")
            data = {}
        self.data = data

    def _get(self, name: str, nullable: bool) -> Any:
        self.seen.add(name)
        if name not in self.data:
            self.errors.append(f"{self.path}{name}: missing")
            return None
        value = self.data[name]
        if value is None and not nullable:
            self.errors.append(f"{self.path}{name}: must not be null")
        return value

    def _bad(self, name: str, why: str) -> None:
        self.errors.append(f"{self.path}{name}: {why}")

    def string(self, name: str, max_len: int = 128, choices=None, prefix: Optional[tuple] = None,
               nullable: bool = False) -> Optional[str]:
        value = self._get(name, nullable)
        if value is None:
            return None
        if not isinstance(value, str) or not value or len(value) > max_len:
            self._bad(name, f"must be a non-empty string of at most {max_len} characters")
            return None
        if not value.isprintable():
            self._bad(name, "contains control characters")
            return None
        if choices is not None and value not in choices:
            self._bad(name, f"must be one of {sorted(choices)}")
            return None
        if prefix and not value.startswith(prefix):
            self._bad(name, f"must start with one of {list(prefix)}")
            return None
        return value

    def integer(self, name: str, minimum: int, maximum: int, nullable: bool = False) -> Optional[int]:
        value = self._get(name, nullable)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            self._bad(name, f"must be a whole number from {minimum} to {maximum}")
            return None
        return value

    def number(self, name: str, minimum: float, maximum: float, nullable: bool = False) -> Optional[float]:
        value = self._get(name, nullable)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
            self._bad(name, f"must be a number from {minimum} to {maximum}")
            return None
        return float(value)

    def ip(self, name: str) -> Optional[str]:
        value = self.string(name, max_len=45)
        if value is None:
            return None
        try:
            ipaddress.ip_address(value)
        except ValueError:
            self._bad(name, "is not a valid IP address")
            return None
        return value

    def timestamp(self, name: str) -> Optional[datetime]:
        value = self.string(name, max_len=40)
        if value is None:
            return None
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            self._bad(name, "is not an ISO-8601 timestamp")
            return None
        if moment.tzinfo is None:
            self._bad(name, "must include a time zone")
            return None
        return moment

    def string_list(self, name: str, choices, max_items: int, nullable: bool = False) -> None:
        value = self._get(name, nullable)
        if value is None:
            return
        if (not isinstance(value, list) or len(value) > max_items
                or any(not isinstance(item, str) or item not in choices for item in value)):
            self._bad(name, f"must be a list of at most {max_items} items from {sorted(choices)}")

    def obj(self, name: str, nullable: bool = False) -> Optional["_Fields"]:
        value = self._get(name, nullable)
        if value is None:
            return None
        return _Fields(value, f"{self.path}{name}.", self.errors)

    def no_extra_fields(self) -> None:
        extra = sorted(set(self.data) - self.seen)
        if extra:
            self.errors.append(f"{self.path or 'message'}: unknown fields {extra[:5]}")


_PROTOCOLS = {"TCP", "UDP", "ICMP"}
_TCP_FLAGS = {"SYN", "ACK", "PSH", "FIN", "RST", "URG"}


def _flow(f: _Fields) -> None:
    f.string("exporter", 64)
    f.integer("observation_domain", 0, 2**32 - 1)
    f.ip("src_ip")
    f.ip("dst_ip")
    f.integer("src_port", 0, 65535)
    f.integer("dst_port", 0, 65535)
    protocol = f.string("protocol", choices=_PROTOCOLS)
    f.string_list("tcp_flags", _TCP_FLAGS, max_items=6, nullable=True)
    if protocol != "TCP" and f.data.get("tcp_flags") is not None:
        f._bad("tcp_flags", "must be null unless protocol is TCP")
    f.integer("packets", 1, 10**12)
    f.integer("bytes", 1, 10**15)
    start, end = f.timestamp("flow_start"), f.timestamp("flow_end")
    if start and end and end < start:
        f._bad("flow_end", "is before flow_start")
    f.string("ingress_if", 64)
    f.string("egress_if", 64)
    f.integer("dscp", 0, 63)


def _interface(f: _Fields) -> None:
    f.string("device", 64)
    f.string("interface", 64)
    f.integer("if_index", 1, 2**31 - 1)
    f.integer("speed_mbps", 1, 1_600_000)
    f.string("admin_status", choices={"up", "down"})
    f.string("oper_status", choices={"up", "down"})
    for counter in ("in_octets", "out_octets", "in_errors", "out_errors", "in_discards", "out_discards"):
        f.integer(counter, 0, _MAX_U64)
    f.number("in_utilization_pct", 0, 100)
    f.number("out_utilization_pct", 0, 100)
    f.integer("interval_s", 1, 3600)
    f.timestamp("sampled_at")


def _call(f: _Fields) -> None:
    f.string("call_id", 128)
    event = f.string("event", choices={"request", "response"})
    f.string("method", choices={"INVITE", "ACK", "BYE", "CANCEL"})
    status = f.integer("status_code", 100, 699, nullable=True)
    f.string("reason", 64, nullable=True)
    if event == "response" and status is None:
        f._bad("status_code", "is required for a response")
    if event == "request" and status is not None:
        f._bad("status_code", "must be null for a request")
    f.string("from_uri", 256, prefix=("sip:", "sips:"))
    f.string("to_uri", 256, prefix=("sip:", "sips:"))
    f.string("sbc", 64)
    f.ip("src_ip")
    f.integer("src_port", 1, 65535)
    f.ip("dst_ip")
    f.integer("dst_port", 1, 65535)
    f.string("transport", choices={"UDP", "TCP", "TLS"})
    f.integer("cseq", 1, 2**31 - 1)
    f.string("codec", 16, choices={"PCMU", "PCMA", "G722", "G729", "OPUS", "AMR-WB"}, nullable=True)
    quality = f.obj("quality", nullable=True)
    if quality is not None:
        quality.number("duration_s", 0, 86_400)
        quality.number("mos", 1, 5)
        quality.number("jitter_ms", 0, 10_000)
        quality.number("packet_loss_pct", 0, 100)
        quality.number("rtt_ms", 0, 10_000)
        quality.no_extra_fields()


_PAYLOADS = {"ip.flow": _flow, "ip.interface": _interface, "comm.sip": _call}


def validate(message: Any) -> Dict[str, Any]:
    """Returns the message if it is valid, otherwise raises SchemaError listing every problem."""
    errors: List[str] = []
    env = _Fields(message, "", errors)
    env.string("schema", choices={SCHEMA_VERSION})
    env.string("message_id", 36)
    source = env.string("source", choices=set(SOURCES))
    kind = env.string("type", choices=set(_PAYLOADS))
    env.string("run_id", 64)
    env.integer("seq", 1, 2**53)
    env.timestamp("emitted_at")
    payload = env.obj("payload")
    env.no_extra_fields()

    if source and kind and SOURCES[source][0] != kind:
        errors.append(f"type: {source} may only send {SOURCES[source][0]}")
    mid = env.data.get("message_id")
    if isinstance(mid, str):
        try:
            uuid.UUID(mid)
        except ValueError:
            errors.append("message_id: is not a UUID")
    if payload is not None and kind in _PAYLOADS:
        _PAYLOADS[kind](payload)
        payload.no_extra_fields()

    if errors:
        raise SchemaError(errors)
    return message
