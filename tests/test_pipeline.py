"""Test d'integrazione offline: file WAV -> ffmpeg -> analisi -> effetto -> frame."""
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wledbridge.audio import AudioStream                     # noqa: E402
from wledbridge.config import Config                         # noqa: E402
from wledbridge.dsp import Analyzer, synth                   # noqa: E402
from wledbridge.render import Renderer                       # noqa: E402
from wledbridge import effects                               # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def write_wav(path, seconds=3.0, sr=44100):
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = bytearray()
        for i in range(int(seconds * sr)):
            t = i / sr
            burst = 1.0 if (t % 0.5) < 0.15 else 0.05
            v = burst * (0.5 * math.sin(2 * math.pi * 90 * t)
                         + 0.3 * math.sin(2 * math.pi * 1200 * t)
                         + 0.2 * math.sin(2 * math.pi * 3100 * t))
            s = int(v * 32767)
            frames += struct.pack("<hh", s, s)
        w.writeframes(bytes(frames))


class RendererTest(unittest.TestCase):
    def test_frame_pipeline(self):
        r = Renderer(31, 25)
        fx = None
        for f in synth(1.0, 120, amp=0.5):
            frame, fx = r.frame(f, "Fuoco", False)
        self.assertEqual(len(frame), 31)
        self.assertEqual(len(fx.spec), 16)
        frame_m, _ = r.frame(synth(0.04, 120, amp=0.5)[0], "Spettro", True)
        self.assertEqual(len(frame_m), 31)
        # effetto sconosciuto -> default
        r.frame(synth(0.04, 120)[0], "Che non esiste", False)
        self.assertIn(r.cfg_default if hasattr(r, "cfg_default") else "Fuoco", r._effects)

    def test_full_second_under_realtime(self):
        r = Renderer(31, 25)
        t0 = time.perf_counter()
        for f in synth(1.0, 200, amp=0.5, noise=0.05):
            r.frame(f, "Fuoco", False)
        self.assertLess(time.perf_counter() - t0, 0.5)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg non installato")
class AudioStreamTest(unittest.TestCase):
    def test_stream_from_file(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "t.wav")
            write_wav(path)
            st = AudioStream(path, target_s=0.2, max_s=1.0)
            st.start()
            got = 0
            deadline = time.time() + 15
            beats_hop = 0
            while got < 20000 and time.time() < deadline:
                s = st.read(320)
                if s is not None:
                    got += len(s)
                else:
                    time.sleep(0.01)
            self.assertGreaterEqual(got, 20000)         # almeno 2.5 s dei 3 s del file
            self.assertLess(st.buffered(), 1.0)        # la backpressure tiene il buffer corto
            st.stop()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_dead_url_ends(self):
        st = AudioStream("http://127.0.0.1:9/nope.mp3")
        st.start()
        deadline = time.time() + 10
        while st.alive and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(st.alive)
        self.assertTrue(st.last_error)
        st.stop()


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg non installato")
class ProbeTest(unittest.TestCase):
    def test_probe_on_file(self):
        import bridge
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "t.wav")
            write_wav(path)
            cfg = Config(env={})
            cfg.wled_host = ""
            frames = bridge.probe(cfg, 2, None, path, "Fuoco", False, False)
            self.assertGreater(frames, 20)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class ConfigTest(unittest.TestCase):
    def test_defaults_and_overrides(self):
        c = Config(env={})
        self.assertEqual(c.led_count, 31)
        self.assertEqual(c.fps, 25)
        self.assertTrue(c.mqtt_enabled and c.wled_enabled)
        c = Config(env={"LED_COUNT": "16", "MQTT_HOST": "", "WLED_HOST": "",
                         "EXCLUDE_PLAYERS": "^X"})
        self.assertEqual(c.led_count, 16)
        self.assertFalse(c.mqtt_enabled)
        self.assertFalse(c.wled_enabled)
        self.assertTrue(c.exclude_players.search("Xy"))


if __name__ == "__main__":
    unittest.main()
