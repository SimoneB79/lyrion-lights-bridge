import json
import struct
import threading
import time
import unittest

from wledbridge.mqtt import (MqttClient, build_connect, build_packet, decode_len,
                             encode_len, parse_publish, utf8)
from fake_broker import FakeBroker


class PacketTest(unittest.TestCase):
    def test_remaining_length(self):
        for n in (0, 1, 127, 128, 16383, 16384, 2097151):
            enc = encode_len(n)
            val, pos = decode_len(enc, 0)
            self.assertEqual(val, n)
            self.assertEqual(pos, len(enc))

    def test_connect_packet(self):
        p = build_connect("id1")
        self.assertEqual(p[0], 0x10)
        body = p[1 + len(encode_len(len(p) - 1)):]
        name_len = struct.unpack("!H", body[:2])[0]
        self.assertEqual(body[2:2 + name_len], b"MQTT")
        flags = body[2 + name_len + 1]
        self.assertEqual(flags & 0x02, 0x02)           # clean session
        self.assertEqual(flags & 0xC0, 0)              # senza user/password
        p2 = build_connect("id1", "user", "pass", will=("t/o", "off", True))
        body2 = p2[1 + len(encode_len(len(p2) - 1)):]
        flags2 = body2[2 + name_len + 1]
        self.assertEqual(flags2 & 0xC0, 0xC0)
        self.assertEqual(flags2 & 0x04, 0x04)
        self.assertEqual(flags2 & 0x20, 0x20)

    def test_publish_roundtrip(self):
        body = utf8("a/b") + b"ciao"
        pkt = build_packet(0x30, body)
        topic, pid, payload, qos, retain = parse_publish(pkt[0], body)
        self.assertEqual((topic, pid, payload, qos, retain), ("a/b", 0, b"ciao", 0, False))
        body = utf8("a/b") + struct.pack("!H", 77) + b"x"
        topic, pid, payload, qos, retain = parse_publish(0x3B, body)
        self.assertEqual((topic, pid, payload, qos, retain), ("a/b", 77, b"x", 1, True))


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker()
        self.got = []
        self.connected = threading.Event()
        self.client = MqttClient(self.broker.host, self.broker.port, client_id="t",
                                 on_connect=lambda: self.connected.set(),
                                 on_message=lambda t, p: self.got.append((t, p)))

    def tearDown(self):
        self.client.stop()
        self.broker.stop()

    def test_connect_publish_subscribe_receive(self):
        self.assertFalse(self.client.publish("x", "y"))
        self.client.subscribe("cmd/#")
        self.client.start()
        self.assertTrue(self.connected.wait(5))
        deadline = time.time() + 5
        while not self.client.connected() or self.broker.client is None:
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        time.sleep(0.2)                      # SUBSCRIBE inviato dopo la connessione
        self.assertTrue(self.client.publish("st/a", json.dumps({"k": 1}), retain=True, qos=1))
        self.assertTrue(self.client.publish("st/b", "off"))
        deadline = time.time() + 5
        while len(self.broker.received) < 2:
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        self.assertEqual(self.broker.received[0], ("st/a", b'{"k": 1}', True))
        self.assertEqual(self.broker.received[1], ("st/b", b"off", False))
        self.broker.publish("cmd/x", "ON")
        deadline = time.time() + 5
        while not self.got:
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        self.assertEqual(self.got[0], ("cmd/x", b"ON"))

    def test_reconnect_after_drop(self):
        self.client.subscribe("cmd/#")
        self.client.start()
        self.assertTrue(self.connected.wait(5))
        self.connected.clear()
        self.broker.drop_client()
        self.assertTrue(self.connected.wait(8), "non si e' ricollegato")
        time.sleep(0.2)
        self.assertTrue(self.client.publish("st/a", "1"))

    def test_bad_credentials(self):
        c = MqttClient(self.broker.host, 1, client_id="t2")   # porta chiusa
        c.start()
        time.sleep(0.3)
        self.assertFalse(c.connected())
        c.stop()

