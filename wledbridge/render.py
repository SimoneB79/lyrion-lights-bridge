"""Catena completa: campioni -> Features -> effetto -> fotogramma per WLED."""
from . import dsp
from . import effects

SR = dsp.SR


class Renderer:
    def __init__(self, led_count=31, fps=25, default_effect="Fuoco"):
        self.n = int(led_count)
        self.fps = float(fps)
        self.hop = int(round(SR / self.fps))
        self.analyzer = dsp.Analyzer(hop=self.hop, fps=self.fps)
        self.default_effect = default_effect
        self._effects = {}

    def axis_len(self, mirror):
        return (self.n // 2 + 1) if mirror else self.n

    def effect(self, name):
        name = name if name in effects.EFFECT_NAMES else self.default_effect
        eff = self._effects.get(name)
        if eff is None:
            eff = effects.make_effect(name)
            self._effects[name] = eff
        return eff

    def frame(self, samples, effect_name, mirror, grid=None, pos_s=None):
        """Restituisce (frame, fx): frame = lista di n tuple RGB, fx = Features.
        Con una griglia (wledbridge.grid.TrackGrid) i campi del ritmo di fx vengono da li', alla
        posizione pos_s nel brano; altrimenti dall'inseguimento in tempo reale."""
        fx = self.analyzer.process(samples)
        if grid is not None:
            grid.apply(fx, pos_s, self.hop / float(SR))
        eff = self.effect(effect_name)
        eff.prepare(self.axis_len(mirror))
        axis = eff.render(fx, 1.0 / self.fps)
        return effects.to_strip(axis, self.n, mirror), fx

    def black(self):
        return [(0, 0, 0)] * self.n

    @staticmethod
    def scaled(frame, k):
        if k >= 1.0:
            return frame
        if k <= 0.0:
            return [(0, 0, 0)] * len(frame)
        return [(int(r * k), int(g * k), int(b * k)) for r, g, b in frame]
