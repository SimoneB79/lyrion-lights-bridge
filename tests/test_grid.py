"""Griglia di battiti sul brano intero (wledbridge/grid.py) e il suo aggancio al bridge.
I test della griglia vogliono numpy: senza, saltano e il resto della suite dimostra che il bridge
parte lo stesso con il motore in tempo reale."""
import array
import collections
import os
import sys
import tempfile
import threading
import time
import unittest
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge                                              # noqa: E402
from test_follow import make, tick                         # noqa: E402
from wledbridge import dsp                                 # noqa: E402
from wledbridge.render import Renderer                     # noqa: E402

try:
    import numpy as np
except ImportError:                                        # senza numpy niente griglia
    np = None
if np is not None:
    from wledbridge import grid

HOP = dsp.SR // 25


# ---------------------------------------------------------------- segnali di prova
def click_track(bpm, seconds=40, sr=22050, intro=3.0, seed=1):
    """Batteria sintetica a 4/4: cassa su ogni battito (piu' forte sul primo tempo), rullante
    sul terzo, piatti sugli ottavi, un fondo di rumore. Restituisce (campioni, battiti veri)."""
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 0.004, int(seconds * sr)).astype(np.float32)
    n = np.arange(int(0.05 * sr))
    kick = (np.sin(2 * np.pi * 60 * n / sr) * np.exp(-n / (0.012 * sr)) * 0.9).astype(np.float32)
    snare = (rng.normal(0, 1, len(n)) * np.exp(-n / (0.008 * sr)) * 0.5).astype(np.float32)
    hn = int(0.02 * sr)
    hat = (rng.normal(0, 1, hn) * np.exp(-np.arange(hn) / (0.003 * sr)) * 0.12).astype(np.float32)
    beats, k, t = [], 0, intro
    while t < seconds - 1:
        s = int(t * sr)
        x[s:s + len(kick)] += kick if k % 4 == 0 else kick * 0.35
        if k % 4 == 2:
            x[s:s + len(snare)] += snare
        if k % 2 == 1:
            x[s:s + len(hat)] += hat * 0.6
        beats.append(t)
        if t + 0.5 * 60.0 / bpm < seconds - 1:
            h = int((t + 0.5 * 60.0 / bpm) * sr)
            x[h:h + len(hat)] += hat
        t += 60.0 / bpm
        k += 1
    return x, np.array(beats)


@unittest.skipUnless(np is not None, "serve numpy")
class GridTest(unittest.TestCase):
    def test_follows_a_steady_song_at_four_speeds(self):
        # 70 BPM e' dove un inseguitore cade di solito sull'ottava (140)
        for bpm in (70, 100, 140, 175):
            x, true = click_track(bpm)
            g = grid.analyze(x)
            self.assertAlmostEqual(g.bpm, bpm, delta=bpm * 0.03, msg=bpm)
            near = g.beats[np.abs(g.beats[None, :] - true[:, None]).argmin(axis=1)]
            err = (near - true) * 1000.0
            self.assertTrue(np.all(np.abs(err) <= 35), "BPM %d: scarto massimo %.0f ms" % (bpm, np.abs(err).max()))
            self.assertGreaterEqual(g.rhythm, 0.9, bpm)

    def test_first_beat_comes_from_the_bass_not_from_the_loudest_hit(self):
        x, true = click_track(100)
        g = grid.analyze(x)
        where = np.abs(g.beats[None, :] - true[:, None]).argmin(axis=1)
        self.assertEqual(set(g.pos[where[::4]].tolist()), {0})       # primi tempi
        self.assertEqual(set(g.pos[where[2::4]].tolist()), {2})      # terzi tempi

    def test_noise_and_quiet_have_no_rhythm(self):
        rng = np.random.default_rng(5)
        for sig in (rng.normal(0, 0.05, 22050 * 30), rng.normal(0, 0.0005, 22050 * 30)):
            g = grid.analyze(sig.astype(np.float32))
            self.assertLess(g.rhythm, 0.1)

    def test_too_short_is_refused(self):
        with self.assertRaises(ValueError):
            grid.analyze(np.zeros(22050 * 3, dtype=np.float32))

    def test_frame_lookup(self):
        g = grid.TrackGrid([1.0, 1.5, 2.0, 2.5], [0.9, 0.5, 0.7, 0.5], [0, 1, 2, 3], 120.0, 0.5, 0.9, 10.0)
        self.assertEqual(g.period, 0.5)
        self.assertIsNone(g.frame(0.95, 0.04))                       # 1.0 sta fuori da [0.95, 0.99)
        for start in (0.98, 1.0):                                # il fotogramma in cui cade
            hit = g.frame(start, 0.04)
            self.assertEqual(hit[1], 0)
            self.assertAlmostEqual(hit[0], 0.9, places=5)         # la forza e' in float32
        self.assertIsNone(g.frame(1.03, 0.04))
        fx = dsp.Features()
        fx.level = 0.5                                                 # c'e' musica
        g.apply(fx, 1.5, 0.04)
        self.assertEqual((fx.beat, fx.beat_strength, fx.beat_pos, fx.bpm, fx.rhythm),
                         (True, 0.5, 1, 120.0, g.rhythm))
        g.apply(fx, 1.52, 0.04)                                      # nessun battito: resta la posizione
        self.assertEqual((fx.beat, fx.beat_strength, fx.beat_pos), (False, 0.0, 2))
        fx.level = 0.0                                               # silenzio: niente battiti nemmeno dalla griglia
        g.apply(fx, 1.5, 0.04)
        self.assertEqual((fx.beat, fx.beat_strength), (False, 0.0))
        fx.level = 0.5
        g.apply(fx, 1.5, 0.04)
        self.assertEqual(fx.beat, True)

    def test_analyze_source_reads_a_file_with_ffmpeg(self):
        x, _ = click_track(120, seconds=20, intro=1.0)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            name = f.name
        self.addCleanup(os.remove, name)
        with wave.open(name, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
        g = grid.analyze_source(name)
        self.assertAlmostEqual(g.bpm, 120, delta=4)
        self.assertGreater(g.rhythm, 0.9)

    def test_analyze_source_reports_a_file_without_audio(self):
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
            f.write(b"non e' audio")
            name = f.name
        self.addCleanup(os.remove, name)
        with self.assertRaises(RuntimeError):
            grid.analyze_source(name)


# ---------------------------------------------------------------- aggancio al bridge
class FakeGrid:
    def __init__(self, rhythm=0.9):
        self.rhythm, self.bpm, self.calls = rhythm, 120.0, []

    def __len__(self):
        return 100

    def apply(self, fx, pos_s, span_s):
        self.calls.append((pos_s, span_s))
        fx.beat, fx.beat_strength, fx.beat_pos = True, 0.8, 0


class FakeModule:
    """Al posto di wledbridge.grid: registra gli indirizzi e restituisce quello che gli si dice."""

    def __init__(self, result=None, error=None):
        self.result, self.error, self.urls = result, error, []

    def analyze_source(self, url, *a, **kw):
        self.urls.append(url)
        if self.error:
            raise RuntimeError(self.error)
        return self.result


class GridInBridgeTest(unittest.TestCase):
    def setUp(self):
        self.saved = bridge._grid
        self.addCleanup(setattr, bridge, "_grid", self.saved)

        def wait():
            end = time.monotonic() + 5.0
            while time.monotonic() < end and b._grid_busy:
                time.sleep(0.01)
        b = make()
        b.cfg.lms_url = "http://lms:9000"
        b._grids, b._grid_busy, b._grid_lock = collections.OrderedDict(), set(), threading.Lock()
        self.b, self.wait = b, wait
        bridge._grid = FakeModule(FakeGrid())               # nei test il modulo c'e' sempre: lo si toglie solo quando serve

    def test_without_numpy_nothing_is_analyzed(self):
        bridge._grid = None
        tick(self.b, 100.0)
        self.assertEqual((len(self.b._grids), len(self.b._grid_busy)), (0, 0))

    def test_a_new_track_is_analyzed_once_and_kept(self):
        fake = FakeModule(FakeGrid())
        bridge._grid = fake
        tick(self.b, 100.0)                                   # «segue Salotto: Brano»
        self.wait()
        self.assertEqual(fake.urls, ["http://lms:9000/music/95633/download"])
        self.assertIs(self.b._grids["95633"], fake.result)
        tick(self.b, 101.0)
        self.assertEqual(len(fake.urls), 1)                    # stesso brano: cache

    def test_a_file_not_served_yet_is_retried_then_left_alone(self):
        fake = FakeModule(error="404")
        bridge._grid = fake
        saved = bridge.GRID_RETRY_S
        bridge.GRID_RETRY_S = 0.0
        self.addCleanup(setattr, bridge, "GRID_RETRY_S", saved)
        tick(self.b, 100.0)
        self.wait()
        self.assertEqual(len(fake.urls), bridge.GRID_RETRIES + 1)
        self.assertIsNone(self.b._grids["95633"])              # niente griglia: motore in tempo reale
        tick(self.b, 101.0)
        self.assertEqual(len(fake.urls), bridge.GRID_RETRIES + 1)   # e non si riprova a ogni giro

    def test_the_grid_is_used_only_with_a_steady_rhythm(self):
        self.b.follow.track, self.b.follow.pos = "95633", 65000.0
        self.b._grids["95633"] = FakeGrid(rhythm=bridge.GRID_MIN_RHYTHM - 0.01)
        self.assertEqual(self.b._grid_at(), (None, None))
        good = FakeGrid(rhythm=0.8)
        self.b._grids["95633"] = good
        g, pos = self.b._grid_at()
        self.assertIs(g, good)
        self.assertAlmostEqual(pos, 65.0)
        self.b.follow.track = None                             # nessun brano seguito
        self.assertEqual(self.b._grid_at(), (None, None))

    def test_the_cache_keeps_the_last_tracks(self):
        for i in range(bridge.GRID_CACHE + 3):
            self.b._grids[str(100 + i)] = FakeGrid()
            self.b._grids.move_to_end(str(100 + i))
            while len(self.b._grids) > bridge.GRID_CACHE:
                self.b._grids.popitem(last=False)
        self.assertEqual(list(self.b._grids), [str(100 + i) for i in range(3, bridge.GRID_CACHE + 3)])

    def test_the_renderer_takes_the_rhythm_from_the_grid(self):
        g = FakeGrid()
        r = Renderer(31, 25, "Fuoco")
        samples = array.array("h", [0] * HOP)
        _, fx = r.frame(samples, "Fuoco", False)
        self.assertFalse(fx.beat)
        self.assertEqual(g.calls, [])
        _, fx = r.frame(samples, "Fuoco", False, g, 12.345)
        self.assertEqual(g.calls, [(12.345, r.hop / float(dsp.SR))])
        self.assertEqual((fx.beat, fx.beat_strength, fx.beat_pos), (True, 0.8, 0))


if __name__ == "__main__":
    unittest.main()
