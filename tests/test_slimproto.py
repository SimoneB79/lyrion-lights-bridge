"""Player virtuale (slimproto) contro un Lyrion finto: protocollo, orologio, sync."""
import os
import socket
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fake_lms import FakeLms, wav_pcm                          # noqa: E402
from wledbridge import slimproto as sp                         # noqa: E402
from wledbridge.slimproto import VirtualPlayer, clock_ms      # noqa: E402

MAC = "02:00:00:0d:04:04"
HOP = 320                       # 40 ms a 8 kHz, come il renderer a 25 fps


def make(wav=None, mode="full", **kw):
    lms = FakeLms(wav if wav is not None else wav_pcm(6.0), mode)
    events = []
    p = VirtualPlayer("127.0.0.1", lms.port, mac=MAC, name="LED Fuoco",
                      on_event=events.append, **kw)
    return lms, p, events


def pump(p, seconds, step=0.04):
    """Legge come fa il render loop e restituisce i fotogrammi arrivati."""
    got, t0, next_t = 0, time.monotonic(), time.monotonic()
    while time.monotonic() - t0 < seconds:
        if p.read(HOP) is not None:
            got += 1
        next_t += step
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()
    return got


class PlayerCase(unittest.TestCase):
    def setUp(self):
        self.lms, self.p, self.events = make(**getattr(self, "KW", {}))

    def tearDown(self):
        self.p.stop()
        self.lms.close()

    def start(self, autostart=b"1"):
        self.p.start()
        self.assertTrue(self.lms.wait_helo(), "HELO non arrivato")
        self.lms.strm("s", autostart=autostart)

    def started(self):
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMs")), "STMs non arrivato")


class HelloTest(PlayerCase):
    def test_hello_name_and_caps(self):
        self.p.start()
        self.assertTrue(self.lms.wait_helo())
        dev, rev, mac = self.lms.helos[0][0], self.lms.helos[0][1], self.lms.helos[0][2:8]
        self.assertEqual((dev, rev), (12, 0))
        self.assertEqual(mac, bytes.fromhex("0200000d0404"))
        setd = lambda s: any(op == b"SETD" for op, _ in s.frames)
        self.assertTrue(self.lms.wait_for(setd), "SETD del nome non arrivato")
        caps = self.lms.helos[0][36:].decode("ascii")
        self.assertIn("Model=squeezelite", caps)
        self.assertIn("AccuratePlayPoints=1", caps)
        names = [pl[1:] for op, pl in self.lms.frames if op == b"SETD"]
        self.assertEqual(names, ["LED Fuoco".encode("utf-8")])
        self.assertTrue(self.p.connected)
        self.p.stop()
        self.assertFalse(self.p.connected)
        self.assertIn("disconnected", self.events)


class PlayTest(PlayerCase):
    def test_autostart_plays_and_reports_position(self):
        self.start()
        self.started()
        self.assertTrue(self.lms.has("STMc"))
        got = pump(self.p, 2.3)
        self.assertGreaterEqual(got, 45)                 # circa 25 fotogrammi al secondo
        stmts = self.lms.of("STMt")
        self.assertGreaterEqual(len(stmts), 2)           # un punto di riproduzione al secondo
        for a, b in zip(stmts, stmts[1:]):
            self.assertAlmostEqual(b["elapsed_ms"] - a["elapsed_ms"], 1000, delta=120)
        self.assertFalse(self.lms.has("STMd"))           # in coda ci sono ancora 3 s di audio

    def test_sync_start_waits_for_unpause_and_starts_on_time(self):
        self.start(autostart=b"0")
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMl")), "STMl non arrivato")
        self.assertEqual(self.lms.count("STMs"), 0)     # pronto ma fermo
        self.assertEqual(pump(self.p, 0.4), 0)
        self.assertGreater(self.p.buffered_s(), 1.0)    # nel frattempo ha messo da parte audio
        lms, p = self.lms, self.p
        target = clock_ms() + 400
        t_target = time.monotonic() + 0.4
        lms.strm("u", gain=target)
        self.assertTrue(lms.wait_for(lambda s: s.has("STMr")), "STMr non arrivato")
        first = None
        while first is None and time.monotonic() - t_target < 0.5:
            if p.read(HOP) is not None:
                first = time.monotonic() - t_target
            else:
                time.sleep(0.002)
        self.assertIsNotNone(first, "nessun fotogramma dopo 'strm u'")
        self.assertGreater(first, -0.005)                # partito all'istante voluto da Lyrion
        self.assertLess(first, 0.045)
        self.assertTrue(lms.has("STMs"))
        self.assertLess(abs(lms.of("STMs")[0]["elapsed_ms"]), 60)

    def test_pause_resume_and_timed_pause(self):
        self.start()
        self.started()
        pump(self.p, 0.5)
        self.lms.strm("p", gain=0)
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMp")))
        e0 = self.p.elapsed_ms()
        self.assertEqual(pump(self.p, 0.5), 0)
        self.assertLess(abs(self.p.elapsed_ms() - e0), 2)       # in pausa la posizione e' ferma
        self.lms.strm("u", gain=0)
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMr")))
        self.assertGreaterEqual(pump(self.p, 0.5), 8)
        e1 = self.p.elapsed_ms()
        n = self.lms.count("STMp")
        self.lms.strm("p", gain=300)                            # correzione di sync: pausa breve
        time.sleep(0.15)
        self.assertEqual(self.lms.count("STMp"), n)             # non e' una pausa vera
        self.assertIsNone(self.p.read(HOP))
        self.assertGreaterEqual(pump(self.p, 0.9), 10)          # poi riparte da solo
        self.assertLess(self.p.elapsed_ms() - e1, 900)          # 300 ms di quei 1050 non suonati
        self.assertGreater(self.p.elapsed_ms() - e1, 450)

    def test_skip_ahead(self):
        self.start()
        self.started()
        pump(self.p, 0.6)
        b0, e0 = self.p.buffered_s(), self.p.elapsed_ms()
        self.lms.strm("a", gain=1000)
        time.sleep(0.2)
        self.assertAlmostEqual(b0 - self.p.buffered_s(), 1.2, delta=0.2)   # 1 s saltato + 0.2 suonati
        self.assertAlmostEqual(self.p.elapsed_ms() - e0, 1200, delta=150)  # la posizione salta di 1 s
        self.assertGreaterEqual(pump(self.p, 0.5), 8)

    def test_time_query_is_echoed(self):
        self.start()
        self.started()
        self.lms.strm("t", gain=0x12345678)
        echoed = lambda s: any(t["server_ts"] == 0x12345678 for t in s.of("STMt"))
        self.assertTrue(self.lms.wait_for(echoed), "STMt senza il timestamp di Lyrion")

    def test_stop_flushes_the_stream(self):
        self.start()
        self.started()
        pump(self.p, 0.3)
        self.lms.strm("q")
        self.assertTrue(self.lms.wait_for(lambda s: s.count("STMf") >= 1), "STMf non arrivato")
        self.assertEqual(pump(self.p, 0.3), 0)
        self.assertEqual(self.p.buffered_s(), 0)
        self.assertIsNone(self.p._proc)
        self.assertFalse(self.p.playing)

    def test_end_of_stream_reports_stmd_then_stmu(self):
        self.tearDown()
        self.lms, self.p, self.events = make(wav=wav_pcm(1.2))
        self.start()
        self.started()
        end = time.monotonic() + 8
        while time.monotonic() < end and not self.lms.has("STMu"):
            pump(self.p, 0.2)
        self.assertTrue(self.lms.has("STMd"), "STMd non arrivato")
        self.assertTrue(self.lms.has("STMu"), "STMu non arrivato")
        ev = self.lms.events()
        self.assertLess(ev.index("STMd"), ev.index("STMu"))
        self.assertNotIn("STMn", ev)
        self.assertFalse(self.p.playing)


class RobustnessTest(unittest.TestCase):
    def tearDown(self):
        self.p.stop()
        self.lms.close()

    def make(self, **kw):
        self.lms, self.p, self.events = make(**kw)

    def test_failed_source_is_ready_anyway_and_never_blocks_a_group(self):
        self.make(mode="none")                      # la sorgente non da' un byte
        self.p.start()
        self.assertTrue(self.lms.wait_helo())
        self.lms.strm("s", autostart=b"0")
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMl"), 5),
                        "pronto comunque (fail-open) entro FAIL_OPEN_S")
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMn"), 3))    # da solo: brano da saltare
        self.lms.strm("s", autostart=b"0")
        self.p.synced = True                         # in sync niente STMn: il gruppo va avanti
        self.assertTrue(self.lms.wait_for(lambda s: s.count("STMl") >= 2, 5))
        self.assertTrue(self.lms.wait_for(lambda s: s.count("STMd") >= 1, 3))
        self.assertEqual(self.lms.count("STMn"), 1)

    def test_backpressure_keeps_every_sample(self):
        self.make(buffer_s=1.5)                      # sorgente da 6 s, buffer da 1.5 s
        self.p.start()
        self.assertTrue(self.lms.wait_helo())
        self.lms.strm("s", autostart=b"1")
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMs")))
        got, peak, t0, next_t = 0, 0.0, time.monotonic(), time.monotonic()
        while time.monotonic() - t0 < 6.4:
            if self.p.read(HOP) is not None:
                got += 1
            peak = max(peak, self.p.buffered_s())
            next_t += 0.04
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.monotonic()
        self.assertLessEqual(peak, 1.5 + 0.01)            # pieno: si ferma, non scarta
        self.assertGreater(peak, 1.2)
        self.assertAlmostEqual(got, 6.0 * 25, delta=30)   # tutto l'audio arriva (i fotogrammi contano poco:
        self.assertEqual(self.p.rx_bytes, int(6.0 * 16000))  # questo e' il controllo esatto)

    def test_reconnects_after_lyrion_restart(self):
        self.make()
        self.p.start()
        self.assertTrue(self.lms.wait_helo())
        self.lms.drop()
        self.assertTrue(self.lms.wait_for(lambda s: len(s.helos) >= 2, 6), "nessuna riconnessione")
        self.assertTrue(self.lms.wait_for(lambda s: self.p.connected, 3), "non risulta ricollegato")
        self.assertIn("disconnected", self.events)
        self.assertEqual(self.events[-1], "connected")
        self.assertEqual(self.lms.helos[1][24:26], b"\x40\x00")     # flag di riconnessione
        self.assertEqual(self.lms.helos[0][24:26], b"\x00\x00")

    def test_out_underrun_is_reported_only_when_not_in_sync(self):
        """STMo fa riavviare il buffering a tutto il gruppo: in sync non si manda."""
        for synced, want in ((False, True), (True, False)):
            self.make(wav=wav_pcm(30.0), buffer_s=3.0)     # lunga: mai finita mentre suona
            self.p.start()
            self.assertTrue(self.lms.wait_helo())
            self.lms.strm("s", autostart=b"1")
            self.assertTrue(self.lms.wait_for(lambda s: s.has("STMs")))
            with self.p._lock:
                self.p.synced = synced
                del self.p.buf[:]                   # l'uscita resta a secco mentre la sorgente e' aperta
            self.assertTrue(self.lms.wait_for(lambda s: s.has("STMt"), 3))   # il ciclo gira ancora
            if want:
                self.assertTrue(self.lms.wait_for(lambda s: s.has("STMo"), 2))
            else:
                time.sleep(0.6)
                self.assertFalse(self.lms.has("STMo"))
            self.p.stop()
            self.lms.close()
            self.events = []

    def test_stop_ends_the_decoder(self):
        self.make()
        self.p.start()
        self.assertTrue(self.lms.wait_helo())
        self.lms.strm("s", autostart=b"1")
        self.assertTrue(self.lms.wait_for(lambda s: s.has("STMs")))
        proc = self.p._proc
        self.p.stop()
        self.assertIsNotNone(proc.poll())              # ffmpeg terminato
        self.assertIsNone(self.p._proc)
        self.assertFalse(self.p.enabled)


class UnitTest(unittest.TestCase):
    def test_clock_helpers_across_wrap(self):
        self.assertTrue(sp.reached(0x10, 0x10))
        self.assertTrue(sp.reached(0x12, 0x10))
        self.assertFalse(sp.reached(0x0F, 0x10))
        self.assertTrue(sp.reached(3, 0xFFFFFFF0))     # l'azzeramento non conta
        self.assertEqual(sp.remaining(0x14, 0x10), 4)
        self.assertEqual(sp.remaining(0x10, 0x14), 0)
        self.assertEqual(sp.remaining(4, 0xFFFFFFFC), 8)
        self.assertEqual(sp.since(5, 0xFFFFFFFD), 8)
        self.assertEqual(sp.since(0xFFFFFFFD, 5), 0)

    def test_stat_packet_layout(self):
        p = VirtualPlayer("127.0.0.1", 1, mac=MAC)
        sent = []
        p._send = lambda op, payload=b"": sent.append((op, payload))
        with p._lock:
            p._stream = True
            p.running = True
            p.run_pos, p.run_t = 1500.0, clock_ms()
            p.buf = bytearray(16000 * 2)
            p.pos_s = 12000
            p.rx_bytes = 296000
        p.stat("STMt", 0x0A0B0C0D)
        op, payload = sent[0]
        f = FakeLms.parse_stat(payload)
        self.assertEqual((op, len(payload)), ("STAT", 53))
        self.assertEqual(f["event"], "STMt")
        self.assertEqual(f["server_ts"], 0x0A0B0C0D)
        self.assertEqual(f["elapsed_s"], 1)
        self.assertEqual(f["stream_full"], 32000)
        self.assertEqual(f["out_full"], 32000)
        self.assertAlmostEqual(f["elapsed_ms"], 1500, delta=5)
        self.assertLessEqual(sp.since(clock_ms(), f["jiffies"]), 5)

    def test_stream_url_forms(self):
        p = VirtualPlayer("192.168.0.10", 3483, mac=MAC)
        head = bytes(bytearray([ord("s"), ord("1"), ord("m")] + [0] * 11))
        ip = socket.inet_aton("192.168.0.10")
        req = b"GET /stream.mp3?player=" + MAC.encode() + b" HTTP/1.0"
        self.assertEqual(p._stream_url(head + b"\0\0\0\0" + b"\x23\x28" + ip + req),
                         "http://192.168.0.10:9000/stream.mp3?player=" + MAC)
        self.assertEqual(p._stream_url(head + b"\0\0\0\0" + b"\0\0" + b"\0\0\0\0"
                                       + b"http://radio.example/stream"),
                         "http://radio.example/stream")
        self.assertEqual(p._stream_url(head + b"\0\0\0\0" + b"\x23\x28" + b"\0\0\0\0"),
                         "http://192.168.0.10:9000/stream.mp3?player=" + MAC)


if __name__ == "__main__":
    unittest.main()
