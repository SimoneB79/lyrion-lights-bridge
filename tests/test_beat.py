"""Tempo e battito: batteria sintetica, segnali senza ritmo, cambio di tempo, salti."""
import statistics
import time
import unittest

from wledbridge import dsp                        # noqa: E402
from wledbridge.dsp import synth                      # noqa: E402
from signals import chords, drum_loop, noise_bed   # noqa: E402


def run(frames, an=None):
    an = an or dsp.Analyzer()
    beats, rows = [], []
    for f in frames:
        fx = an.process(f)
        rows.append((fx.t, fx.bpm, fx.rhythm))
        if fx.beat:
            beats.append((fx.t, fx.beat_strength, fx.beat_pos))
    return an, rows, beats


class TempoTest(unittest.TestCase):
    def check(self, bpm, expect=None, seconds=14.0):
        an, rows, beats = run(drum_loop(bpm, seconds))
        expect = expect or bpm
        after = [r for r in rows if r[0] >= 5.0]
        est = statistics.median(r[1] for r in after)
        self.assertAlmostEqual(est, expect, delta=0.035 * expect, msg=(bpm, est))
        self.assertTrue(all(r[2] > 0.8 for r in after), "ritmo basso su un ritmo chiaro")
        self.assertLess(next(r[0] for r in rows if r[2] >= dsp.RHYTHM_ON), 4.5, "troppo lento ad agganciarsi")
        # i battiti cadono sui colpi (o sugli ottavi): sfasamento da 0, stabile
        half = 30.0 / bpm
        off = [((t % half) + half / 2) % half - half / 2 for t, s, pos in beats if t >= 5.0]
        self.assertGreater(len(off), (seconds - 5.0) * expect / 60.0 * 0.85, "battiti mancanti")
        self.assertLess(statistics.pstdev(off), 0.025, off[:30])
        self.assertLess(abs(statistics.mean(off)), 0.025, statistics.mean(off))
        # battuta a quattro tempi e forza tra i valori ammessi
        self.assertEqual(len(set(pos for t, s, pos in beats if t >= 5.0)), 4)
        self.assertTrue(all(0.3 <= s <= 1.0 for t, s, pos in beats))
        return beats

    def test_plain_tempi(self):
        for bpm in (90, 100, 120, 140, 160):
            self.check(bpm)

    def test_slow_songs_follow_the_eighths_and_fast_ones_half_time(self):
        """A parita' di griglia si preferiscono gli 80-160 BPM: un brano a 60 viene seguito
        sugli ottavi, uno a 200 a meta' tempo."""
        self.check(60, expect=120)
        self.check(200, expect=100)

    def test_noise_and_sustained_chords_have_no_rhythm(self):
        an, rows, beats = run(noise_bed(12.0))
        self.assertEqual(an.period, 0.0)
        self.assertTrue(all(r[2] < 0.4 for r in rows))
        an, rows, beats = run(chords(12.0))
        self.assertTrue(all(r[2] < 0.6 for r in rows), "un organo non e' un ritmo")

    def test_tempo_change_is_followed(self):
        an, rows, beats = run(drum_loop(120, 8.0) + drum_loop(140, 8.0))
        tail = [r[1] for r in rows if r[0] >= 13.0]
        self.assertAlmostEqual(statistics.median(tail), 140.0, delta=4.0, msg=tail)

    def test_beats_are_regular_and_on_the_kick(self):
        an, rows, beats = run(drum_loop(120, 14.0))
        iv = [b[0] - a[0] for a, b in zip(beats, beats[1:]) if a[0] >= 5.0]
        self.assertLess(statistics.pstdev(iv), 0.025, iv)
        self.assertAlmostEqual(statistics.mean(iv), 0.5, delta=0.02)


class GapTest(unittest.TestCase):
    def test_a_jump_in_the_audio_keeps_the_tempo_and_resumes_the_beats(self):
        frames = drum_loop(120, 16.0)
        an = dsp.Analyzer()
        t = 0.0
        resumed = None
        for i, f in enumerate(frames):
            if i == 300:                      # l'audio salta indietro di 2 s, come una correzione
                an._wall = time.monotonic() - 1.0
            fx = an.process(f)
            if i > 300 and fx.beat and resumed is None:
                resumed = fx.t - 12.0
        self.assertAlmostEqual(an.period, 12.5, delta=0.5, msg=an.period)
        self.assertGreaterEqual(an.fx.rhythm, dsp.RHYTHM_ON)
        self.assertIsNotNone(resumed)
        self.assertLess(resumed, 1.5, resumed)


class SpeedTest(unittest.TestCase):
    def test_a_second_of_music_costs_a_tenth_of_a_second(self):
        frames = drum_loop(128, 8.0)
        an = dsp.Analyzer()
        t0 = time.perf_counter()
        for f in frames:
            an.process(f)
        self.assertLess(time.perf_counter() - t0, 1.0)


class RobustnessTest(unittest.TestCase):
    """Un errore nell'analisi non deve fermare le luci."""

    def test_estimating_with_no_onsets_is_harmless(self):
        an = dsp.Analyzer()
        an.k = 60
        an._estimate()                    # storia vuota
        self.assertEqual(an.period, 0.0)
        for f in synth(4.0, 440, amp=0.4):
            an.process(f)                # tono fermo: nessun colpo, nessuna stima possibile
        self.assertEqual(an.period, 0.0)
        self.assertEqual(an.fx.bpm, 0.0)

if __name__ == "__main__":
    unittest.main()
