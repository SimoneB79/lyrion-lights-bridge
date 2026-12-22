"""Uscita verso WLED: protocollo UDP Realtime "DRGB" (RGB a 24 bit).

Formato del pacchetto (documentazione WLED, UDP Realtime):
  byte 0  protocollo (2 = DRGB)
  byte 1  timeout in unita' di 100 ms dopo l'ultimo pacchetto: scaduto, WLED
          torna da solo allo stato precedente (spento se era spento)
  byte 2  1 = dati per l'intera striscia
  poi 3 byte (R, G, B) per ogni LED, fino a 490 LED
"""
import socket

PROTO_DRGB = 2
MAX_LEDS = 490


class WledRealtime:
    def __init__(self, host, port=21324, timeout_ds=10):
        self.addr = (host, int(port))
        self.timeout_ds = int(timeout_ds)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def build(self, frame):
        if len(frame) > MAX_LEDS:
            frame = frame[:MAX_LEDS]
        head = bytes([PROTO_DRGB, self.timeout_ds & 0xFF, 1])
        body = bytearray()
        for r, g, b in frame:
            body.append(max(0, min(255, int(r))))
            body.append(max(0, min(255, int(g))))
            body.append(max(0, min(255, int(b))))
        return head + bytes(body)

    def send(self, frame):
        self.sock.sendto(self.build(frame), self.addr)
