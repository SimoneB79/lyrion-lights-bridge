import colorsys
import types
import unittest

from wledbridge import effects
from wledbridge import dsp
from wledbridge.dsp import Analyzer, synth
from signals import drum_loop


def features(freq=120, seconds=1.2, amp=0.5):
    an = Analyzer()
    fx = None
    for f in synth(seconds, freq, amp=amp):
        fx = an.process(f)
    return fx


class RegistryTest(unittest.TestCase):
    def test_names(self):
        self.assertEqual(effects.EFFECT_NAMES,
                         ["Auto", "Ritmo", "Party", "Fuoco", "Spettro", "Intensità", "Onda",
                          "Battiti", "Colori dal suono"])
        for name in effects.EFFECT_NAMES:
            self.assertEqual(effects.make_effect(name).name, name)
        with self.assertRaises(KeyError):
            effects.make_effect("nope")


class RenderTest(unittest.TestCase):
    def check(self, frame, n):
        self.assertEqual(len(frame), n)
        for px in frame:
            self.assertEqual(len(px), 3)
            for c in px:
                self.assertTrue(0 <= c <= 255, px)

    def test_every_effect_every_size(self):
        for name in effects.EFFECT_NAMES:
            eff = effects.make_effect(name)
            for n in (1, 2, 16, 31):
                for fx in (features(90), features(3000), features(600)):
                    eff.prepare(n)
                    frame = eff.render(fx, 0.04)
                    self.check(frame, n)

    def test_resize_keeps_working(self):
        eff = effects.make_effect("Fuoco")
        eff.prepare(16)
        eff.render(features(100), 0.04)
        eff.prepare(31)
        self.check(eff.render(features(100), 0.04), 31)

    def test_dark_on_silence(self):
        fx = features(200, amp=0.0)
        for name in effects.EFFECT_NAMES:
            eff = effects.make_effect(name)
            eff.prepare(31)
            frame = eff.render(fx, 0.04)
            total = sum(sum(px) for px in frame) / (31 * 3)
            self.assertLess(total, 60, "%s troppo luminoso nel silenzio" % name)

    def test_fire_louder_with_music(self):
        quiet = effects.make_effect("Fuoco")
        loud = effects.make_effect("Fuoco")
        quiet.prepare(31)
        loud.prepare(31)
        self.assertLess(sum(map(sum, quiet.render(features(100, amp=0.0), 0.04))),
                        sum(map(sum, loud.render(features(100), 0.04))))


class RampTest(unittest.TestCase):
    def test_fire_ramp_ends(self):
        self.assertEqual(effects.fire_ramp(0.0), (0, 0, 0))
        self.assertEqual(effects.fire_ramp(1.0), (255, 250, 220))
        r, g, b = effects.fire_ramp(0.5)
        self.assertGreater(r, g)
        self.assertGreater(g, b)

    def test_hsv(self):
        self.assertEqual(effects.hsv(0.0, 1.0, 1.0), (255, 0, 0))
        self.assertEqual(effects.hsv(1.0, 1.0, 1.0), (255, 0, 0))


class ToStripTest(unittest.TestCase):
    def test_no_mirror(self):
        axis = [(i, 0, 0) for i in range(31)]
        self.assertEqual(effects.to_strip(axis, 31, False), axis)

    def test_short_axis_padded(self):
        self.assertEqual(effects.to_strip([(9, 9, 9)], 3, False),
                         [(9, 9, 9), (0, 0, 0), (0, 0, 0)])

    def test_mirror_odd(self):
        axis = [(i, 0, 0) for i in range(16)]
        out = effects.to_strip(axis, 31, True)
        self.assertEqual(out[15], (0, 0, 0))
        self.assertEqual(out[16], (1, 0, 0))
        self.assertEqual(out[14], (1, 0, 0))
        self.assertEqual(out[0], (15, 0, 0))
        self.assertEqual(out[30], (15, 0, 0))

    def test_mirror_even(self):
        axis = [(i, 0, 0) for i in range(16)]
        out = effects.to_strip(axis, 32, True)
        self.assertEqual(out[15], (0, 0, 0))
        self.assertEqual(out[16], (0, 0, 0))
        self.assertEqual(out[14], (1, 0, 0))
        self.assertEqual(out[17], (1, 0, 0))
        self.assertEqual(out[0], (15, 0, 0))
        self.assertEqual(out[31], (15, 0, 0))


class ProfileTest(unittest.TestCase):
    """I profili a ritmo: Auto, Ritmo, Party."""

    @staticmethod
    def track(bpm=120, seconds=9.0):
        an = dsp.Analyzer()
        out = []
        for f in drum_loop(bpm, seconds):
            fx = an.process(f)
            out.append(types.SimpleNamespace(**{k: getattr(fx, k) for k in fx.__slots__}))
        return out

    def test_auto_follows_the_rhythm_with_hysteresis(self):
        eff = effects.make_effect("Auto")
        eff.prepare(31)
        quiet = features(300, amp=0.0)          # silenzio: nessun ritmo
        for i in range(40):
            eff.render(quiet, 0.04)
        seen = [eff.which]
        switched = None
        for fx in self.track():
            eff.render(fx, 0.04)
            if eff.which == "Ritmo" and switched is None:
                switched = fx.t
        self.assertEqual(eff.which, "Ritmo")
        self.assertTrue(2.0 < switched < 5.0, switched)   # appena il ritmo e' riconosciuto

    def test_profiles_stay_dark_in_silence(self):
        for name in effects.PROFILES:
            eff = effects.make_effect(name)
            eff.prepare(31)
            frame = eff.render(features(200, amp=0.0), 0.04)
            total = sum(sum(px) for px in frame) / (31 * 3)
            self.assertLess(total, 60, "%s troppo luminoso nel silenzio" % name)

    def test_rhythm_and_party_use_many_colors(self):
        for name in ("Ritmo", "Party"):
            eff = effects.make_effect(name)
            eff.prepare(31)
            colors = set()
            track = self.track(120, 14.0)
            for i, fx in enumerate(track):
                frame = eff.render(fx, 0.04)
                # tre fotogrammi dopo un battito il lampo e' passato e l'onda non e' ancora
                # in fondo all'asse: l'ultimo LED mostra il colore corrente
                if i >= 3 and track[i - 3].beat and fx.t > 4.0:
                    r, g, b = frame[-1]
                    h = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)[0]
                    colors.add(min(effects._PALETTE, key=lambda p: abs(((p - h) + 0.5) % 1.0 - 0.5)))
            self.assertGreaterEqual(len(colors), 4, (name, colors))

    def test_party_flashes_at_most_twice_a_second(self):
        eff = effects.make_effect("Party")
        eff.prepare(31)
        flashes = []
        track = self.track(200, 10.0)           # 200 battiti al minuto
        for fx in track:
            frame = eff.render(fx, 0.04)
            if fx.t > 4.0 and sum(sum(px) for px in frame) > 31 * 3 * 150:
                flashes.append(fx.t)
        self.assertLessEqual(len(flashes), 2.5 * (10.0 - 4.0), flashes)

    def test_rhythm_flashes_on_the_downbeat(self):
        eff = effects.make_effect("Ritmo")
        eff.prepare(31)
        peak = 0
        for fx in self.track(120, 12.0):
            frame = eff.render(fx, 0.04)
            if fx.t > 5.0:
                peak = max(peak, max(max(px) for px in frame))
        self.assertGreater(peak, 200)          # il lampo bianco arriva al massimo

    def test_switching_look_is_a_fade_not_a_jump(self):
        eff = effects.make_effect("Auto")
        eff.prepare(31)
        eff.render(features(100), 0.04)        # un fotogramma del look di prima
        self.assertEqual(eff.fade, effects._FADE)
        loud = features(300)
        loud.rhythm = 1.0                    # il brano ha preso il ritmo
        a = eff.render(loud, 0.04)
        self.assertEqual(eff.which, "Ritmo")
        self.assertEqual(eff.fade, 1)
        self.assertEqual(a, eff.old)         # il primo fotogramma e' ancora quello del look lasciato
        loud.rhythm = 0.9                    # dentro l'isteresi: non torna indietro
        eff.render(loud, 0.04)
        self.assertEqual(eff.which, "Ritmo")
        loud.rhythm = dsp.RHYTHM_OFF - 0.01
        eff.render(loud, 0.04)
        self.assertEqual(eff.which, "Fuoco")


if __name__ == "__main__":
    unittest.main()
