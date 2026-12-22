"""Client MQTT 3.1.1 minimale, solo libreria standard.

Perche' non paho-mqtt: il bridge deve restare a dipendenze zero come
lms-cam-bridge (immagine python:3.12-slim + ffmpeg, niente pip).
Supporta: user/password, will, keep-alive, subscribe QoS 1, publish QoS 0/1
con retain, riconnessione automatica con backoff.
"""
import logging
import socket
import struct
import threading
import time

log = logging.getLogger("wled-bridge.mqtt")


def encode_len(n):
    """Remaining Length MQTT (base 128, little endian)."""
    out = bytearray()
    while True:
        d = n % 128
        n //= 128
        if n:
            d |= 0x80
        out.append(d)
        if not n:
            return bytes(out)


def decode_len(buf, pos):
    mult = 1
    value = 0
    while True:
        if pos >= len(buf):
            raise ValueError("remaining length incompleto")
        b = buf[pos]
        pos += 1
        value += (b & 0x7F) * mult
        if not (b & 0x80):
            return value, pos
        mult *= 128
        if mult > 128 ** 3:
            raise ValueError("remaining length non valido")


def utf8(s):
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def build_packet(first_byte, body=b""):
    return bytes([first_byte]) + encode_len(len(body)) + body


def parse_publish(first_byte, body):
    """Restituisce (topic, pid, payload, qos, retain)."""
    qos = (first_byte >> 1) & 0x3
    retain = bool(first_byte & 0x1)
    tlen = struct.unpack("!H", body[:2])[0]
    topic = body[2:2 + tlen].decode("utf-8", "replace")
    pos = 2 + tlen
    pid = 0
    if qos > 0:
        pid = struct.unpack("!H", body[pos:pos + 2])[0]
        pos += 2
    return topic, pid, body[pos:], qos, retain


def build_connect(client_id, username=None, password=None, keepalive=30, will=None,
                  clean_session=True):
    flags = 0x02 if clean_session else 0x00
    payload = utf8(client_id)
    if will:
        topic, msg, retain = will
        flags |= 0x04 | (0x20 if retain else 0)
        payload += utf8(topic) + utf8(msg)
    if username is not None:
        flags |= 0x80
        payload += utf8(username)
    if password is not None:
        flags |= 0x40
        payload += utf8(password)
    vh = struct.pack("!H4sBBH", 4, b"MQTT", 4, flags, keepalive)
    return build_packet(0x10, vh + payload)


class MqttClient:
    def __init__(self, host, port=1883, client_id="lms-wled-bridge", username=None,
                 password=None, keepalive=30, will=None, on_connect=None, on_message=None,
                 clean_session=True):
        self.host, self.port = host, int(port)
        self.client_id = client_id
        self.username, self.password = username, password
        self.keepalive = keepalive
        self.will = will
        self.on_connect = on_connect
        self.on_message = on_message
        self.clean_session = clean_session
        self._sock = None
        self._lock = threading.Lock()
        self._connected = threading.Event()
        self._running = False
        self._thread = None
        self._subs = {}
        self._pid = 0
        self._last_tx = 0.0
        self._rx = bytearray()

    # ------------------------------------------------------------------ public
    def connected(self):
        return self._connected.is_set()

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="mqtt", daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        try:
            self._send(build_packet(0xE0))
        except Exception:
            pass
        self._close()

    def publish(self, topic, payload, retain=False, qos=0):
        if not self.connected():
            return False
        if isinstance(payload, (dict, list)):
            import json
            payload = json.dumps(payload)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        flags = ((qos & 0x3) << 1) | (1 if retain else 0)
        body = utf8(topic)
        if qos > 0:
            self._pid = (self._pid % 65535) + 1
            body += struct.pack("!H", self._pid)
        body += payload
        try:
            self._send(build_packet(0x30 | flags, body))
            return True
        except OSError as e:
            log.warning("MQTT publish fallito (%s): %s", topic, e)
            return False

    def subscribe(self, topic, qos=1):
        if self._subs.get(topic) == qos:
            return          # gia' sottoscritto: un secondo SUBSCRIBE fa ripetere i retained
        self._subs[topic] = qos
        if self.connected():
            self._pid = (self._pid % 65535) + 1
            self._send(build_packet(0x82, struct.pack("!H", self._pid) + utf8(topic)
                                    + bytes([qos & 0x3])))

    # ----------------------------------------------------------------- interno
    def _send(self, data):
        with self._lock:
            if self._sock is None:
                raise OSError("MQTT non connesso")
            self._sock.sendall(data)
            self._last_tx = time.monotonic()

    def _close(self):
        with self._lock:
            s, self._sock = self._sock, None
            self._rx = bytearray()
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def _loop(self):
        backoff = 1.0
        while self._running:
            try:
                self._connect()
                backoff = 1.0
                self._connected.set()
                log.info("MQTT connesso a %s:%d", self.host, self.port)
                for topic, qos in list(self._subs.items()):
                    self._pid = (self._pid % 65535) + 1
                    self._send(build_packet(0x82, struct.pack("!H", self._pid) + utf8(topic)
                                            + bytes([qos & 0x3])))
                if self.on_connect:
                    self.on_connect()
                self._read_loop()
            except Exception as e:
                log.warning("MQTT: %s", e)
            finally:
                self._connected.clear()
                self._close()
            if not self._running:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _connect(self):
        s = socket.create_connection((self.host, self.port), timeout=10)
        s.settimeout(10.0)
        with self._lock:
            self._sock = s
            self._rx = bytearray()
            s.sendall(build_connect(self.client_id, self.username, self.password,
                                    self.keepalive, self.will, self.clean_session))
            self._last_tx = time.monotonic()
        try:
            first, body = self._read_packet()
        except Exception:
            raise
        if first >> 4 != 2:
            raise ConnectionError("risposta inattesa invece di CONNACK: 0x%02x" % first)
        if len(body) < 2 or body[1] != 0:
            raise ConnectionError("CONNACK rifiutato (codice %s)"
                               % (body[1] if len(body) > 1 else "?"))
        s.settimeout(1.0)

    def _recv_exact(self, n):
        while len(self._rx) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("connessione MQTT chiusa dal broker")
            self._rx.extend(chunk)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def _read_packet(self):
        first = self._recv_exact(1)[0]
        mult = 1
        rem = 0
        while True:
            b = self._recv_exact(1)[0]
            rem += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        body = self._recv_exact(rem) if rem else b""
        return first, body

    def _read_loop(self):
        while self._running:
            try:
                first, body = self._read_packet()
            except socket.timeout:
                first, body = None, b""
            except OSError as e:
                raise ConnectionError(str(e))
            if first is not None:
                kind = first >> 4
                if kind == 3:
                    self._on_publish(first, body)
                # 4 = PUBACK, 9 = SUBACK, 13 = PINGRESP: nessuna azione
                # 14 = DISCONNECT dal broker
                if kind == 14:
                    raise ConnectionError("DISCONNECT dal broker")
            now = time.monotonic()
            if now - self._last_tx >= self.keepalive * 0.5:
                self._send(build_packet(0xC0))

    def _on_publish(self, first, body):
        topic, pid, payload, qos, retain = parse_publish(first, body)
        if qos == 1:
            self._send(build_packet(0x40, struct.pack("!H", pid)))
        if qos == 2:
            self._send(build_packet(0x50, struct.pack("!H", pid)))   # PUBREC
            self._send(build_packet(0x70, struct.pack("!H", pid)))   # PUBREL
            self._send(build_packet(0x62, struct.pack("!H", pid)))   # PUBCOMP
        if self.on_message:
            try:
                self.on_message(topic, payload)
            except Exception as e:
                log.exception("callback MQTT per %s: %s", topic, e)
