"""Unit tests: generators, schema, rules and the processor's message handling. No RabbitMQ needed.

Run from the services/ folder:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import json
import unittest
from collections import Counter
from types import SimpleNamespace

from signalkit import generators, schema
from signalkit.processor import Outcome, SignalHandler
from signalkit.rules import RuleEngine


def make(source: str, count: int, run_id: str = "test-run"):
    gen = generators.create(source, run_id)
    out = []
    for seq in range(1, count + 1):
        routing_key, payload = next(gen)
        out.append((routing_key, schema.envelope(source, run_id, seq, payload)))
    return out


def props_for(message, **overrides):
    values = {"content_type": "application/json", "user_id": message["source"], "message_id": message["message_id"]}
    values.update(overrides)
    return SimpleNamespace(**values)


def body_of(message) -> bytes:
    return json.dumps(message).encode()


class GeneratorTests(unittest.TestCase):
    def test_5000_of_each_source_are_valid_and_routed_correctly(self):
        for source, (_type, kind) in schema.SOURCES.items():
            with self.subTest(source=source):
                for routing_key, message in make(source, 5000):
                    schema.validate(message)
                    self.assertRegex(routing_key, rf"^signal\.{kind}\.[a-z0-9-]+$")
                    self.assertLessEqual(len(body_of(message)), schema.MAX_MESSAGE_BYTES)

    def test_same_run_gives_same_ids_and_payload_shape(self):
        a, b = make("sip-event-feed", 200, "r1"), make("sip-event-feed", 200, "r1")
        self.assertEqual([m["message_id"] for _, m in a], [m["message_id"] for _, m in b])
        self.assertEqual([m["payload"]["call_id"] for _, m in a], [m["payload"]["call_id"] for _, m in b])
        c = make("sip-event-feed", 200, "r2")
        self.assertNotEqual(a[0][1]["message_id"], c[0][1]["message_id"])

    def test_calls_follow_sip_order(self):
        events = {}
        for _, m in make("sip-event-feed", 3000):
            p = m["payload"]
            events.setdefault(p["call_id"], []).append((p["event"], p["method"], p["status_code"]))
        for call_id, seq in events.items():
            self.assertEqual(seq[0], ("request", "INVITE", None), call_id)
            if ("request", "BYE", None) in seq:
                self.assertIn(("response", "INVITE", 200), seq)
                self.assertLess(seq.index(("response", "INVITE", 200)), seq.index(("request", "BYE", None)))

    def test_interface_counters_never_go_down(self):
        last = {}
        for _, m in make("netlink-poller", 3000):
            p = m["payload"]
            key = (p["device"], p["interface"])
            if key in last:
                for counter in ("in_octets", "out_octets", "in_errors", "in_discards"):
                    self.assertGreaterEqual(p[counter], last[key][counter])
            last[key] = p


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.flow = make("ipflow-exporter", 1)[0][1]
        self.call = make("sip-event-feed", 1)[0][1]

    def assertInvalid(self, message, fragment):
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(message)
        self.assertIn(fragment, str(ctx.exception))

    def test_rejects_unknown_fields(self):
        m = copy.deepcopy(self.flow)
        m["payload"]["evil"] = 1
        self.assertInvalid(m, "unknown fields")
        m = copy.deepcopy(self.flow)
        m["extra"] = 1
        self.assertInvalid(m, "unknown fields")

    def test_rejects_bad_values(self):
        cases = [("src_ip", "999.1.1.1", "IP address"), ("dst_port", 70000, "dst_port"),
                 ("packets", True, "packets"), ("protocol", "SCTP", "protocol"),
                 ("exporter", "x" * 65, "exporter"), ("exporter", "bad\nname", "control characters"),
                 ("flow_start", "yesterday", "ISO-8601")]
        for field, value, fragment in cases:
            with self.subTest(field=field, value=value):
                m = copy.deepcopy(self.flow)
                m["payload"][field] = value
                self.assertInvalid(m, fragment)

    def test_rejects_wrong_type_for_source(self):
        m = copy.deepcopy(self.flow)
        m["type"] = "comm.sip"
        self.assertInvalid(m, "may only send ip.flow")

    def test_rejects_missing_and_non_object(self):
        m = copy.deepcopy(self.call)
        del m["payload"]["call_id"]
        self.assertInvalid(m, "call_id: missing")
        self.assertInvalid([1, 2], "must be an object")


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.rules = RuleEngine(clock=lambda: self.now[0])

    def flow(self, **payload):
        base = make("ipflow-exporter", 1)[0][1]
        base["payload"].update(payload)
        return base

    def test_port_scan_alerts_once(self):
        alerts = []
        for port in range(1, 41):
            alerts += self.rules.evaluate(self.flow(src_ip="203.0.113.9", dst_ip="10.0.0.5", protocol="TCP",
                                                    tcp_flags=["SYN"], dst_port=port))
            self.now[0] += 0.5
        self.assertEqual([a.rule for a in alerts], ["flow.port_scan"])

    def test_exposed_service_and_large_upload(self):
        rdp = self.rules.evaluate(self.flow(src_ip="198.51.100.7", dst_ip="10.1.1.1", protocol="TCP",
                                            tcp_flags=["SYN", "ACK"], dst_port=3389))
        self.assertEqual([a.rule for a in rdp], ["flow.exposed_service"])
        upload = self.rules.evaluate(self.flow(src_ip="10.1.1.1", dst_ip="192.0.2.8", protocol="TCP",
                                               tcp_flags=["SYN", "ACK"], dst_port=443, bytes=3_000_000_000))
        self.assertEqual([a.rule for a in upload], ["flow.large_upload"])

    def test_interface_rules(self):
        sample = make("netlink-poller", 1)[0][1]
        p = sample["payload"]
        p.update(in_errors=10, out_errors=0, in_utilization_pct=20.0, out_utilization_pct=20.0)
        self.assertEqual(self.rules.evaluate(sample), [])
        p.update(in_errors=200, oper_status="down", in_utilization_pct=95.0)
        self.assertEqual(sorted(a.rule for a in self.rules.evaluate(sample)),
                         ["interface.congestion", "interface.down", "interface.errors"])
        self.assertEqual(self.rules.evaluate(sample), [])  # suppressed: same incident

    def test_generated_data_triggers_every_rule(self):
        fired = Counter()
        rules = RuleEngine()
        for source in schema.SOURCES:
            for _, m in make(source, 5000, "rules-run"):
                fired.update(a.rule for a in rules.evaluate(m))
        for rule in ("flow.port_scan", "flow.exposed_service", "flow.large_upload", "interface.down",
                     "interface.errors", "interface.congestion", "call.failure_rate", "call.poor_quality"):
            self.assertGreater(fired[rule], 0, f"{rule} never fired: {dict(fired)}")


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.handler = SignalHandler(RuleEngine())
        self.message = make("netlink-poller", 1)[0][1]

    def test_valid_then_duplicate(self):
        outcome, reason, _, _ = self.handler.handle(props_for(self.message), body_of(self.message))
        self.assertEqual((outcome, reason), (Outcome.ACK, "processed"))
        outcome, reason, _, _ = self.handler.handle(props_for(self.message), body_of(self.message))
        self.assertEqual((outcome, reason), (Outcome.ACK, "duplicate"))

    def test_rejections(self):
        cases = [
            (props_for(self.message, user_id="ipflow-exporter"), body_of(self.message), "claims source"),
            (props_for(self.message, message_id="other"), body_of(self.message), "message_id property"),
            (props_for(self.message, content_type="text/plain"), body_of(self.message), "content type"),
            (props_for(self.message), b"{not json", "not valid JSON"),
            (props_for(self.message), b"\xff\xfe", "not valid JSON"),
            (props_for(self.message), b"[" * 100_000, "bytes, limit"),
            # Deep nesting: rejected either by the JSON parser (recursion) or by the schema
            (props_for(self.message), b"[" * 5000 + b"]" * 5000, None),
        ]
        for props, body, fragment in cases:
            with self.subTest(fragment=fragment):
                outcome, reason, _, _ = self.handler.handle(props, body)
                self.assertEqual(outcome, Outcome.REJECT)
                if fragment:
                    self.assertIn(fragment, reason)


if __name__ == "__main__":
    unittest.main()
