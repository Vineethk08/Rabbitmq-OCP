"""Realistic simulated signals for the three producers.

- FlowGenerator:      IP flow records, as a router exports them (NetFlow/IPFIX style)
- InterfaceGenerator: router and switch interface counters, as a poller collects them (SNMP style)
- CallGenerator:      SIP call signalling events, as a session border controller logs them

Each generator is seeded from the run ID, so a rerun of the same Job produces the same sequence.
They also inject a small share of anomalies (port scans, link failures, failed or poor-quality
calls...) so the processor's detection rules have something to find.

Addresses use private ranges for the inside network and the documentation ranges 192.0.2.0/24,
198.51.100.0/24 and 203.0.113.0/24 for the internet side, so no real host is ever named.
"""
from __future__ import annotations

import hashlib
import random
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, List, Tuple

from .schema import to_iso

SITES = ("fra1", "nyc2", "sgp1")
_INTERNET_NETS = ("192.0.2", "198.51.100", "203.0.113")

Signal = Tuple[str, Dict[str, Any]]  # (routing key, payload)


def seeded_rng(*parts: str) -> random.Random:
    digest = hashlib.sha256("/".join(parts).encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _internal_ip(rng: random.Random) -> str:
    choice = rng.random()
    if choice < 0.6:
        return f"10.{rng.randint(0, 31)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}"
    if choice < 0.85:
        return f"172.{rng.randint(16, 31)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}"
    return f"192.168.{rng.randint(0, 255)}.{rng.randint(1, 254)}"


def _internet_ip(rng: random.Random) -> str:
    return f"{rng.choice(_INTERNET_NETS)}.{rng.randint(1, 254)}"


class FlowGenerator:
    """One flow record per call. ~2% are anomalies: port scans, exposed services, large uploads."""

    source = "ipflow-exporter"
    # (port, protocol, weight, typical packets, typical bytes per packet)
    _SERVICES = [
        (443, "TCP", 52, 40, 900), (80, "TCP", 7, 20, 700), (53, "UDP", 14, 2, 90),
        (123, "UDP", 3, 2, 76), (22, "TCP", 3, 60, 120), (993, "TCP", 3, 30, 600),
        (25, "TCP", 2, 25, 800), (3306, "TCP", 3, 80, 400), (5061, "TCP", 4, 12, 700),
        (16384, "UDP", 9, 1500, 200),  # RTP voice media
    ]
    _SCAN_PORTS = [21, 22, 23, 25, 53, 80, 110, 135, 139, 143, 389, 443, 445, 465, 587, 636, 993, 995,
                   1433, 1521, 2049, 3306, 3389, 5432, 5900, 5985, 6379, 8080, 8443, 9200, 11211, 27017]

    def __init__(self, rng: random.Random, clock: Callable[[], datetime] = _now) -> None:
        self.rng, self.clock = rng, clock
        self.exporters = [(f"edge-rtr-{site}-0{n}", site) for site in SITES for n in (1, 2)]
        self.weights = [s[2] for s in self._SERVICES]
        self.pending: Deque[Signal] = deque()

    def __iter__(self):
        return self

    def __next__(self) -> Signal:
        if self.pending:
            return self.pending.popleft()
        roll = self.rng.random()
        if roll < 0.002:
            self._start_port_scan()
            return self.pending.popleft()
        if roll < 0.008:
            return self._exposed_service()
        if roll < 0.010:
            return self._large_upload()
        return self._normal()

    def _record(self, exporter, site, src, dst, sport, dport, proto, flags, packets, size,
                duration_s, ingress="Te0/0/0", egress="Te0/1/0", dscp=0) -> Signal:
        end = self.clock() - timedelta(milliseconds=self.rng.randint(0, 4000))
        start = end - timedelta(seconds=duration_s)
        return f"signal.flow.{site}", {
            "exporter": exporter, "observation_domain": 1,
            "src_ip": src, "dst_ip": dst, "src_port": sport, "dst_port": dport,
            "protocol": proto, "tcp_flags": flags if proto == "TCP" else None,
            "packets": packets, "bytes": max(packets * size, 40),
            "flow_start": to_iso(start), "flow_end": to_iso(end),
            "ingress_if": ingress, "egress_if": egress, "dscp": dscp,
        }

    def _normal(self) -> Signal:
        rng = self.rng
        exporter, site = rng.choice(self.exporters)
        port, proto, _w, pkts, size = rng.choices(self._SERVICES, self.weights)[0]
        packets = max(1, int(rng.lognormvariate(0, 0.8) * pkts))
        size = max(40, int(rng.gauss(size, size * 0.15)))
        duration = min(300.0, rng.expovariate(1 / 8)) if packets > 2 else rng.uniform(0.001, 0.2)
        flags = ["SYN", "ACK", "PSH", "FIN"] if rng.random() > 0.03 else ["SYN", "RST"]
        voice = port == 16384
        dport = rng.randint(16384, 32767) if voice else port
        sport = rng.randint(16384, 32767) if voice else rng.randint(32768, 60999)
        if rng.random() < 0.85:  # most traffic goes out to the internet
            src, dst = _internal_ip(rng), _internet_ip(rng)
        else:
            src, dst = _internal_ip(rng), _internal_ip(rng)
        return self._record(exporter, site, src, dst, sport, dport, proto, flags, packets, size,
                            round(duration, 3), dscp=46 if voice else rng.choice((0, 0, 0, 10, 18)))

    def _start_port_scan(self) -> None:
        rng = self.rng
        exporter, site = rng.choice(self.exporters)
        attacker, target = _internet_ip(rng), _internal_ip(rng)
        sport = rng.randint(40000, 60999)
        for dport in rng.sample(self._SCAN_PORTS, k=rng.randint(24, len(self._SCAN_PORTS))):
            self.pending.append(self._record(exporter, site, attacker, target, sport, dport, "TCP",
                                             ["SYN"], 1, 44, 0.0, ingress="Te0/1/0", egress="Te0/0/0"))

    def _exposed_service(self) -> Signal:
        rng = self.rng
        exporter, site = rng.choice(self.exporters)
        dport = rng.choice((23, 445, 3389, 135))
        return self._record(exporter, site, _internet_ip(rng), _internal_ip(rng), rng.randint(32768, 60999),
                            dport, "TCP", ["SYN", "ACK", "PSH", "FIN"], rng.randint(8, 400), 300,
                            round(rng.uniform(0.5, 60), 3), ingress="Te0/1/0", egress="Te0/0/0")

    def _large_upload(self) -> Signal:
        rng = self.rng
        exporter, site = rng.choice(self.exporters)
        packets = rng.randint(1_500_000, 6_000_000)
        return self._record(exporter, site, _internal_ip(rng), _internet_ip(rng), rng.randint(32768, 60999),
                            443, "TCP", ["SYN", "ACK", "PSH", "FIN"], packets, 1400,
                            round(rng.uniform(120, 300), 3))


class InterfaceGenerator:
    """Polls every interface in turn, every 30 s. Counters only go up, like real SNMP counters.
    Anomalies: link down, bursts of errors (a bad cable or optic), congestion above 90%."""

    source = "netlink-poller"
    INTERVAL_S = 30

    def __init__(self, rng: random.Random, clock: Callable[[], datetime] = _now) -> None:
        self.rng, self.clock = rng, clock
        self.interfaces: List[Dict[str, Any]] = []
        for site in SITES:
            for device, ports, speed, name in ((f"core-sw-{site}-01", 8, 40000, "Ethernet1/{}"),
                                               (f"edge-rtr-{site}-01", 4, 10000, "TenGigE0/0/0/{}")):
                for index in range(1, ports + 1):
                    self.interfaces.append({
                        "device": device, "site": site, "interface": name.format(index), "if_index": index,
                        "speed_mbps": speed, "base_in": rng.uniform(5, 65), "base_out": rng.uniform(5, 65),
                        "in_octets": rng.randint(10**12, 10**14), "out_octets": rng.randint(10**12, 10**14),
                        "in_errors": rng.randint(0, 50), "out_errors": rng.randint(0, 20),
                        "in_discards": rng.randint(0, 500), "out_discards": rng.randint(0, 500),
                        "down_for": 0, "hot_for": 0,
                    })
        self.position = 0

    def __iter__(self):
        return self

    def __next__(self) -> Signal:
        rng = self.rng
        state = self.interfaces[self.position]
        self.position = (self.position + 1) % len(self.interfaces)

        roll = rng.random()
        if state["down_for"] == 0 and roll < 0.002:
            state["down_for"] = rng.randint(1, 3)          # link goes down for 1-3 polls
        elif state["hot_for"] == 0 and roll < 0.006:
            state["hot_for"] = rng.randint(2, 5)           # congested for 2-5 polls

        up = state["down_for"] == 0
        if not up:
            state["down_for"] -= 1
            util_in = util_out = 0.0
        elif state["hot_for"]:
            state["hot_for"] -= 1
            util_in, util_out = rng.uniform(91, 99.5), rng.uniform(60, 99.5)
        else:
            util_in = min(89.0, max(0.1, rng.gauss(state["base_in"], 4)))
            util_out = min(89.0, max(0.1, rng.gauss(state["base_out"], 4)))

        bytes_per_s = state["speed_mbps"] * 1_000_000 / 8
        state["in_octets"] += int(bytes_per_s * util_in / 100 * self.INTERVAL_S)
        state["out_octets"] += int(bytes_per_s * util_out / 100 * self.INTERVAL_S)
        error_burst = up and rng.random() < 0.003
        state["in_errors"] += rng.randint(80, 900) if error_burst else (1 if rng.random() < 0.02 else 0)
        state["in_discards"] += rng.randint(50, 2000) if util_in > 90 else (rng.randint(0, 3) if rng.random() < 0.1 else 0)
        state["out_discards"] += rng.randint(50, 2000) if util_out > 90 else 0

        return f"signal.interface.{state['site']}", {
            "device": state["device"], "interface": state["interface"], "if_index": state["if_index"],
            "speed_mbps": state["speed_mbps"], "admin_status": "up", "oper_status": "up" if up else "down",
            "in_octets": state["in_octets"], "out_octets": state["out_octets"],
            "in_errors": state["in_errors"], "out_errors": state["out_errors"],
            "in_discards": state["in_discards"], "out_discards": state["out_discards"],
            "in_utilization_pct": round(util_in, 2), "out_utilization_pct": round(util_out, 2),
            "interval_s": self.INTERVAL_S, "sampled_at": to_iso(self.clock()),
        }


class CallGenerator:
    """SIP call signalling. Up to 16 calls are in progress at once and their events interleave, as on a
    real session border controller. ~82% of calls are answered; the rest are busy, unanswered, or fail
    with server errors. ~5% of answered calls have poor voice quality, and now and then an SBC has a
    short outage in which most calls fail with 503."""

    source = "sip-event-feed"
    _OUTCOMES = [  # (final status, reason, weight)
        (200, "OK", 82), (486, "Busy Here", 6), (487, "Request Terminated", 4),
        (503, "Service Unavailable", 3), (404, "Not Found", 2), (408, "Request Timeout", 2), (500, "Server Internal Error", 1),
    ]
    _CODECS = [("OPUS", 30), ("G722", 25), ("PCMA", 20), ("PCMU", 15), ("AMR-WB", 10)]
    MAX_ACTIVE = 16

    def __init__(self, rng: random.Random, clock: Callable[[], datetime] = _now) -> None:
        self.rng, self.clock = rng, clock
        self.active: List[Dict[str, Any]] = []
        self.started = 0
        self.outage = {site: 0 for site in SITES}  # calls left in an SBC outage, per site

    def __iter__(self):
        return self

    def __next__(self) -> Signal:
        if not self.active or (len(self.active) < self.MAX_ACTIVE and self.rng.random() < 0.3):
            self.active.append(self._new_call())
        call = self.rng.choice(self.active)
        step = call["steps"].pop(0)
        if not call["steps"]:
            self.active.remove(call)
        return f"signal.call.{call['site']}", self._event(call, *step)

    def _number(self) -> str:
        return f"+1555{self.rng.randint(0, 9_999_999):07d}"

    def _new_call(self) -> Dict[str, Any]:
        rng = self.rng
        self.started += 1
        site = rng.choice(SITES)
        status, reason, _w = rng.choices(self._OUTCOMES, [o[2] for o in self._OUTCOMES])[0]
        if self.outage[site] == 0 and rng.random() < 0.004:
            self.outage[site] = rng.randint(30, 60)  # the SBC's upstream fails for the next 30-60 calls
        if self.outage[site]:
            self.outage[site] -= 1
            if rng.random() < 0.7:
                status, reason = 503, "Service Unavailable"
        transport = rng.choices(("TLS", "UDP", "TCP"), (60, 30, 10))[0]
        port = 5061 if transport == "TLS" else 5060
        call = {
            "site": site, "sbc": f"sbc-{site}-01",
            "call_id": f"{rng.getrandbits(96):024x}@sbc-{site}-01",
            "from_uri": f"sip:{self._number()}@voice.example.net",
            "to_uri": f"sip:{self._number()}@ims.example.com",
            "caller": (f"198.51.100.{rng.randint(1, 254)}", port),
            "peer": (f"203.0.113.{rng.randint(1, 254)}", port),
            "transport": transport, "codec": rng.choices(*zip(*self._CODECS))[0],
        }
        # Each step: (event, method, status, reason, cseq, direction, include codec, include quality)
        steps = [("request", "INVITE", None, None, 1, "out", False, False)]
        if status != 408:
            steps.append(("response", "INVITE", 100, "Trying", 1, "in", False, False))
        if status in (200, 486, 487, 503):
            steps.append(("response", "INVITE", 180, "Ringing", 1, "in", False, False))
        if status == 487:
            steps.append(("request", "CANCEL", None, None, 1, "out", False, False))
        steps.append(("response", "INVITE", status, reason, 1, "in", status == 200, False))
        if status == 200:
            steps += [("request", "ACK", None, None, 1, "out", False, False),
                      ("request", "BYE", None, None, 2, "out", False, True),
                      ("response", "BYE", 200, "OK", 2, "in", False, False)]
        call["steps"] = steps
        return call

    def _quality(self) -> Dict[str, float]:
        rng = self.rng
        if rng.random() < 0.05:  # a bad call: congested or lossy network path
            mos, jitter, loss = rng.uniform(2.1, 3.4), rng.uniform(35, 140), rng.uniform(3, 14)
        else:
            mos, jitter, loss = rng.uniform(3.9, 4.45), rng.uniform(1, 20), rng.uniform(0, 0.8)
        return {"duration_s": round(rng.lognormvariate(4.4, 1.0), 1), "mos": round(mos, 2),
                "jitter_ms": round(jitter, 1), "packet_loss_pct": round(loss, 2),
                "rtt_ms": round(rng.uniform(15, 180), 1)}

    def _event(self, call, event, method, status, reason, cseq, direction, codec, quality) -> Dict[str, Any]:
        src, dst = (call["caller"], call["peer"]) if direction == "out" else (call["peer"], call["caller"])
        return {
            "call_id": call["call_id"], "event": event, "method": method,
            "status_code": status, "reason": reason,
            "from_uri": call["from_uri"], "to_uri": call["to_uri"], "sbc": call["sbc"],
            "src_ip": src[0], "src_port": src[1], "dst_ip": dst[0], "dst_port": dst[1],
            "transport": call["transport"], "cseq": cseq,
            "codec": call["codec"] if codec else None,
            "quality": self._quality() if quality else None,
        }


GENERATORS = {cls.source: cls for cls in (FlowGenerator, InterfaceGenerator, CallGenerator)}


def create(source: str, run_id: str):
    return GENERATORS[source](seeded_rng(run_id, source))
