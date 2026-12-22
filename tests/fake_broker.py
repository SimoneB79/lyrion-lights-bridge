"""Broker MQTT finto (in-process) per i test del client: un client alla volta."""
import socket
import struct
import threading
import time

from wledbridge.mqtt import build_packet, decode_len, parse_publish, utf8


class FakeBroker:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received = []          # (topic, payload, retain)
        self.pubacks = 0
        self.subscribes = 0
        self.client = None
        self.connects = 0
        self.running = True
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    @property
    def host(self):
        return "127.0.0.1"

    def _read_packet(self):
        first = self._recv(1)[0]
        rem = 0
        mult = 1
        while True:
            b = self._recv(1)[0]
            rem += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        return first, self._recv(rem)

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.client.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("client chiuso")
            buf += chunk
        return buf

    def _loop(self):
        while self.running:
            self.client, _ = self.sock.accept()
            try:
                self._serve()
            except Exception:
                pass
            finally:
                try:
                    self.client.close()
                except Exception:
                    pass
                self.client = None

    def _serve(self):
        self.client.settimeout(5.0)
        first, body = self._read_packet()
        assert first >> 4 == 1
        self.connects += 1
        self.client.sendall(build_packet(0x20, b"\x00\x00"))
        while self.running:
            try:
                first, body = self._read_packet()
            except socket.timeout:
                continue
            kind = first >> 4
            if kind == 8:                                   # SUBSCRIBE
                self.subscribes += 1
                pid = body[:2]
                self.client.sendall(build_packet(0x90, pid + b"\x01"))
            elif kind == 3:                                 # PUBLISH
                topic, pid, payload, qos, retain = parse_publish(first, body)
                if qos == 1:
                    self.client.sendall(build_packet(0x40, struct.pack("!H", pid)))
                self.received.append((topic, payload, retain))
            elif kind == 4:                                 # PUBACK
                self.pubacks += 1
            elif kind == 12:                                # PINGREQ
                self.client.sendall(build_packet(0xD0))
            elif kind == 14:                                # DISCONNECT
                return

    def publish(self, topic, payload, retain=True):
        """Invia un PUBLISH QoS 1 al client collegato e aspetta il PUBACK."""
        body = utf8(topic) + struct.pack("!H", 4242) + (payload if isinstance(payload, bytes)
                                                       else payload.encode())
        before = self.pubacks
        self.client.sendall(build_packet(0x33, body))
        deadline = time.time() + 5
        while self.pubacks == before:
            if time.time() > deadline:
                raise AssertionError("PUBACK non ricevuto dal client")
            time.sleep(0.01)

    def drop_client(self):
        if self.client is not None:
            self.client.close()

    def stop(self):
        self.running = False
        try:
            self.sock.close()
        except Exception:
            pass
