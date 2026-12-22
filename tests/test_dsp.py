import math
import random
import time
import unittest

from wledbridge.dsp import Analyzer, SR, synth

HOP = SR // 25          # il fotogramma a 25 fps


def run(an, frames):
    fx = None
    for f in frames:
        fx = an.process(f)
    return fx


class AnalyzerTest(unittest.TestCase):
    def test_tone_100hz_is_bass(self):
        an = Analyzer()
        fx = run(an, synth(2.0, 100, amp=0.5))
        self.assertGreater(fx.bass, 0.5)
        self.assertLess(fx.treble, 0.25)
        self.assertLess(fx.mid, 0.5)

    def test_tone_3khz_is_treble(self):
        an = Analyzer()
        fx = run(an, synth(2.0, 3000, amp=0.5))
        self.assertGreater(fx.treble, 0.5)
        self.assertLess(fx.bass, 0.25)

    def test_tone_1khz_is_mid(self):
        an = Analyzer()
        fx = run(an, synth(2.0, 1000, amp=0.5))
        self.assertGreater(fx.mid, 0.5)
        self.assertLess(fx.bass, 0.3)

    def test_silence_is_silent(self):
        an = Analyzer()
        fx = run(an, synth(1.0, 200, amp=0.0))
        for k in ("level", "bass", "mid", "treble"):
            self.assertLess(getattr(fx, k), 0.02, k)
        self.assertFalse(fx.beat)
        self.assertEqual(len(fx.spec), 16)

    def test_centroid_follows_pitch(self):
        low = run(Analyzer(), synth(2.0, 80, amp=0.5))
        high = run(Analyzer(), synth(2.0, 3000, amp=0.5))
        self.assertLess(low.centroid, 0.35)
        self.assertGreater(high.centroid, 0.75)

    def test_beat_detected_on_bursts(self):
        an = Analyzer()
        beats = 0
        for rep in range(6):
            for f in synth(0.15, 90, amp=0.7):
                beats += 1 if an.process(f).beat else 0
            run(an, synth(0.35, 90, amp=0.02))
        self.assertGreaterEqual(beats, 3)

    def test_steady_tone_has_no_beats(self):
        an = Analyzer()
        beats = 0
        for f in synth(3.0, 110, amp=0.6):
            if an.process(f).beat:
                beats += 1
        self.assertLessEqual(beats, 2)

    def test_one_second_of_audio_is_fast(self):
        an = Analyzer()
        frames = synth(1.0, 220, amp=0.5, noise=0.05)
        t0 = time.perf_counter()
        for f in frames:
            an.process(f)
        self.assertLess(time.perf_counter() - t0, 0.35)

    def test_hop_length_flexibility(self):
        an = Analyzer(hop=441)
        fx = run(an, synth(0.5, 120, amp=0.5, hop=441))
        self.assertGreater(fx.bass, 0.3)


class SynthTest(unittest.TestCase):
    def test_synth_frames(self):
        frames = synth(0.1, 100)
        self.assertEqual(len(frames), int(0.1 * SR) // HOP)
        self.assertEqual(len(frames[0]), HOP)
        self.assertEqual(sum(frames[0]), 0)   # onda piena: media nulla


if __name__ == "__main__":
    unittest.main()
