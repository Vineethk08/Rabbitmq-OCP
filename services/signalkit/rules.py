"""Detection rules the processor runs on every valid signal.

| Rule                     | Fires when                                                        | Severity |
|--------------------------|-------------------------------------------------------------------|----------|
| flow.port_scan           | one source probes >= 20 ports on one host within 60 s (SYN only)  | high     |
| flow.exposed_service     | the internet reaches telnet/SMB/RDP/RPC on an internal host       | high     |
| flow.large_upload        | an internal host sends >= 1 GB to the internet in one flow        | medium   |
| interface.down           | an interface is administratively up but operationally down        | high     |
| interface.errors         | >= 50 new errors on an interface since the previous poll          | medium   |
| interface.congestion     | utilisation >= 90% in either direction                            | medium   |
| call.failure_rate        | >= 20% of the last 50 calls on an SBC failed with a server error  | high     |
| call.poor_quality        | a finished call had MOS < 3.5 or packet loss > 3%                 | low      |

Repeated alerts for the same thing are suppressed for 5 minutes, so one incident is one alert.
All state is bounded, so memory stays flat no matter how many hosts or calls are seen.
"""
from __future__ import annotations

import ipaddress
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Iterable, List, Tuple

DEFAULT_INTERNAL_NETWORKS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
_EXPOSED_PORTS = {23: "telnet", 135: "MS-RPC", 139: "NetBIOS", 445: "SMB", 3389: "RDP"}


@dataclass(frozen=True)
class Alert:
    rule: str
    severity: str
    summary: str
    details: Dict[str, Any] = field(default_factory=dict)


class _BoundedDict(OrderedDict):
    """A dict that forgets its least recently used keys beyond max_size."""

    def __init__(self, max_size: int) -> None:
        super().__init__()
        self.max_size = max_size

    def touch(self, key, factory):
        if key in self:
            self.move_to_end(key)
        else:
            self[key] = factory()
            if len(self) > self.max_size:
                self.popitem(last=False)
        return self[key]


class RuleEngine:
    SCAN_WINDOW_S, SCAN_PORTS = 60.0, 20
    UPLOAD_BYTES = 1_000_000_000
    ERROR_DELTA = 50
    CONGESTION_PCT = 90.0
    CALL_WINDOW, CALL_FAILURE_RATIO = 50, 0.20
    POOR_MOS, POOR_LOSS_PCT = 3.5, 3.0
    SUPPRESS_S = 300.0

    def __init__(self, internal_networks: Iterable[str] = DEFAULT_INTERNAL_NETWORKS,
                 clock: Callable[[], float] = time.monotonic, max_tracked: int = 50_000) -> None:
        self.internal = [ipaddress.ip_network(n) for n in internal_networks]
        self.clock = clock
        self.scans = _BoundedDict(max_tracked)       # (src, dst) -> deque[(time, port)]
        self.counters = _BoundedDict(max_tracked)    # (device, interface) -> previous error total
        self.calls = _BoundedDict(1_000)             # sbc -> deque[bool failed]
        self.recent = _BoundedDict(max_tracked)      # alert key -> time last raised

    def is_internal(self, address: str) -> bool:
        ip = ipaddress.ip_address(address)
        return any(ip in net for net in self.internal)

    def evaluate(self, message: Dict[str, Any]) -> List[Alert]:
        handler = {"ip.flow": self._flow, "ip.interface": self._interface, "comm.sip": self._call}[message["type"]]
        return [alert for alert in handler(message["payload"]) if self._first_in_window(alert)]

    def _first_in_window(self, alert: Alert) -> bool:
        if alert.rule == "call.poor_quality":  # one alert per call already
            return True
        key = (alert.rule, alert.details.get("key"))
        now = self.clock()
        last = self.recent.get(key)
        if last is not None and now - last < self.SUPPRESS_S:
            return False
        self.recent.touch(key, lambda: now)
        self.recent[key] = now
        return True

    # ---- IP flows -------------------------------------------------------------------------------
    def _flow(self, p: Dict[str, Any]) -> List[Alert]:
        alerts = []
        src_in, dst_in = self.is_internal(p["src_ip"]), self.is_internal(p["dst_ip"])

        if p["protocol"] == "TCP" and p["tcp_flags"] == ["SYN"]:
            now = self.clock()
            probes: Deque[Tuple[float, int]] = self.scans.touch((p["src_ip"], p["dst_ip"]), deque)
            probes.append((now, p["dst_port"]))
            while probes and now - probes[0][0] > self.SCAN_WINDOW_S:
                probes.popleft()
            ports = {port for _t, port in probes}
            if len(ports) >= self.SCAN_PORTS:
                alerts.append(Alert("flow.port_scan", "high",
                                    f"{p['src_ip']} probed {len(ports)} ports on {p['dst_ip']} within {int(self.SCAN_WINDOW_S)} s",
                                    {"key": f"{p['src_ip']}>{p['dst_ip']}", "src_ip": p["src_ip"], "dst_ip": p["dst_ip"],
                                     "ports": len(ports), "exporter": p["exporter"]}))

        if not src_in and dst_in and p["dst_port"] in _EXPOSED_PORTS and p["tcp_flags"] != ["SYN"]:
            service = _EXPOSED_PORTS[p["dst_port"]]
            alerts.append(Alert("flow.exposed_service", "high",
                                f"internet host {p['src_ip']} connected to {service} on {p['dst_ip']}",
                                {"key": f"{p['dst_ip']}:{p['dst_port']}", "src_ip": p["src_ip"], "dst_ip": p["dst_ip"],
                                 "dst_port": p["dst_port"], "exporter": p["exporter"]}))

        if src_in and not dst_in and p["bytes"] >= self.UPLOAD_BYTES:
            alerts.append(Alert("flow.large_upload", "medium",
                                f"{p['src_ip']} sent {p['bytes'] / 1e9:.1f} GB to {p['dst_ip']}",
                                {"key": f"{p['src_ip']}>{p['dst_ip']}", "src_ip": p["src_ip"], "dst_ip": p["dst_ip"],
                                 "bytes": p["bytes"], "exporter": p["exporter"]}))
        return alerts

    # ---- Interface counters ----------------------------------------------------------------------
    def _interface(self, p: Dict[str, Any]) -> List[Alert]:
        alerts = []
        where = f"{p['device']} {p['interface']}"
        base = {"key": where, "device": p["device"], "interface": p["interface"]}

        if p["admin_status"] == "up" and p["oper_status"] == "down":
            alerts.append(Alert("interface.down", "high", f"{where} is down", base))

        errors = p["in_errors"] + p["out_errors"]
        previous = self.counters.get((p["device"], p["interface"]))
        self.counters.touch((p["device"], p["interface"]), lambda: errors)
        self.counters[(p["device"], p["interface"])] = errors
        # A drop means the counter was reset (device reboot): start again from the new value
        if previous is not None and errors - previous >= self.ERROR_DELTA:
            alerts.append(Alert("interface.errors", "medium",
                                f"{where}: {errors - previous} new errors in {p['interval_s']} s",
                                {**base, "new_errors": errors - previous}))

        peak = max(p["in_utilization_pct"], p["out_utilization_pct"])
        if peak >= self.CONGESTION_PCT:
            alerts.append(Alert("interface.congestion", "medium", f"{where} at {peak:.0f}% utilisation",
                                {**base, "utilization_pct": peak}))
        return alerts

    # ---- SIP calls --------------------------------------------------------------------------------
    def _call(self, p: Dict[str, Any]) -> List[Alert]:
        alerts = []
        if p["event"] == "response" and p["method"] == "INVITE" and p["status_code"] >= 200:
            outcomes: Deque[bool] = self.calls.touch(p["sbc"], lambda: deque(maxlen=self.CALL_WINDOW))
            outcomes.append(p["status_code"] >= 500 or p["status_code"] == 408)
            if len(outcomes) == self.CALL_WINDOW:
                ratio = sum(outcomes) / len(outcomes)
                if ratio >= self.CALL_FAILURE_RATIO:
                    alerts.append(Alert("call.failure_rate", "high",
                                        f"{p['sbc']}: {ratio:.0%} of the last {self.CALL_WINDOW} calls failed",
                                        {"key": p["sbc"], "sbc": p["sbc"], "failure_ratio": round(ratio, 3)}))

        quality = p.get("quality")
        if quality and (quality["mos"] < self.POOR_MOS or quality["packet_loss_pct"] > self.POOR_LOSS_PCT):
            alerts.append(Alert("call.poor_quality", "low",
                                f"poor call quality on {p['sbc']}: MOS {quality['mos']}, loss {quality['packet_loss_pct']}%",
                                {"key": p["call_id"], "sbc": p["sbc"], "call_id": p["call_id"], **quality}))
        return alerts
