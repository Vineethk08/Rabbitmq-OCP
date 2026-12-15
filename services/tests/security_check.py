"""Live security checks against the running cluster. Run by services/security-check.sh inside a
temporary pod; not part of the image.

CHECK=spoof   (logged in as netlink-poller)
  1. publish with another service's routing key  -> RabbitMQ must refuse: 403 ACCESS_REFUSED
  2. publish claiming another service's user_id  -> RabbitMQ must refuse: 406 PRECONDITION_FAILED
CHECK=invalid (logged in as admin)
  3. publish a message that breaks the schema    -> accepted by RabbitMQ, then rejected by
                                                    signal-analyzer into signals.dead-letter
"""
import os
import sys
import threading

import pika
from pika.exceptions import ChannelClosedByBroker

from signalkit import amqp
from signalkit.config import AmqpSettings

settings = AmqpSettings.from_env("security-check")
connection = amqp.connect(settings, threading.Event(), max_attempts=3)
failures = 0


def publish(routing_key, body, **props):
    channel = connection.channel()
    channel.confirm_delivery()
    channel.basic_publish("signals", routing_key, body, pika.BasicProperties(**props), mandatory=True)
    channel.close()


if os.environ.get("CHECK") == "spoof":
    for label, key, user in [("wrong routing key", "signal.call.fra1", "netlink-poller"),
                             ("fake sender", "signal.interface.fra1", "sip-event-feed")]:
        try:
            publish(key, b"{}", user_id=user, content_type="application/json")
            print(f"FAIL  {label}: {key} as user_id={user} was ACCEPTED")
            failures += 1
        except ChannelClosedByBroker as exc:
            print(f"PASS  {label}: refused with {exc.reply_code} {exc.reply_text}")
else:
    publish("signal.flow.test", b'{"hello": "world"}', content_type="application/json",
            message_id="security-check-invalid", delivery_mode=2)
    print("SENT  invalid message (routing key signal.flow.test); signal-analyzer should reject it")

connection.close()
sys.exit(1 if failures else 0)
