"""Effetti: dalle Features ai colori dei LED (RGB 0..255).

Un effetto disegna lungo un ASSE (lista di n colori, indice 0 = inizio asse).
Il rendering decide come l'asse finisce sulla striscia: identico oppure a
specchio dal centro verso le due estremita' (vedi render.to_strip).
"""
import colorsys
import math
import random

from . import dsp


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


# rampe di colore: nero -> rosso scuro -> rosso -> arancio -> giallo -> bianco caldo
_FIRE_STOPS = [
    (0.00, (0, 0, 0)),
    (0.25, (110, 8, 0)),
    (0.50, (214, 52, 0)),
    (0.72, (255, 140, 0)),
    (0.88, (255, 214, 80)),
    (1.00, (255, 250, 220)),
]


def fire_ramp(t):
    t = clamp(t)
    for (t0, c0), (t1, c1) in zip(_FIRE_STOPS, _FIRE_STOPS[1:]):
        if t <= t1:
            k = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            return tuple(int(round(a + (b - a) * k)) for a, b in zip(c0, c1))
    return _FIRE_STOPS[-1][1]


def hsv(h, s, v):
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, clamp(s), clamp(v))
    return (int(round(r * 255)), int(round(g * 255)), int(round(b * 255)))


def to_strip(axis, n, mirror):
    """Mappa l'asse disegnato dall'effetto sulla striscia di n LED."""
    if not mirror:
        out = [tuple(p) for p in axis[:n]]
        while len(out) < n:
            out.append((0, 0, 0))
        return out
    out = [(0, 0, 0)] * n
    c = n // 2
    if n % 2:                      # dispari: il centro e' unico
        out[c] = tuple(axis[0])
        for k in range(1, c + 1):
            col = tuple(axis[k]) if k < len(axis) else (0, 0, 0)
            out[c + k] = col
            out[c - k] = col
    else:                          # pari: due LED centrali
        for k in range(c):
            col = tuple(axis[k]) if k < len(axis) else (0, 0, 0)
            out[c - 1 - k] = col
            out[c + k] = col
    return out


class Effect:
    """Base: mantiene lo stato per LED e lo ricrea se cambia la lunghezza."""
    name = "effetto"

    def __init__(self, seed=7):
        self.n = 0
        self.rng = random.Random(seed)
        self._resize(0)

    def _resize(self, n):
        pass

    def prepare(self, n):
        if n != self.n:
            self.n = n
            self._resize(n)

    def wake(self):
        """Chiamato quando l'effetto torna in uso dopo una pausa: niente di vecchio."""

    def render(self, fx, dt):
        raise NotImplementedError


class Fire(Effect):
    """Fiamma calda che sale con i bassi; gli acuti fanno scintille bianche."""
    name = "Fuoco"

    def _resize(self, n):
        rng = random.Random(11)
        self.w1 = [rng.uniform(0.9, 2.2) for _ in range(n)]
        self.w2 = [rng.uniform(3.0, 6.0) for _ in range(n)]
        self.w3 = [rng.uniform(7.0, 13.0) for _ in range(n)]
        self.p1 = [rng.uniform(0, 6.283) for _ in range(n)]
        self.p2 = [rng.uniform(0, 6.283) for _ in range(n)]
        self.p3 = [rng.uniform(0, 6.283) for _ in range(n)]
        self.state = [0.0] * n
        self.spark = [0.0] * n

    def render(self, fx, dt):
        if fx.beat and self.n:
            # il colpo accende qualche fiamma in piu', non tutta la striscia
            for _ in range(max(2, self.n // 8)):
                self.state[self.rng.randrange(self.n)] += 0.35
        out = []
        t = fx.t
        drive = min(1.25, 0.18 + 1.05 * fx.bass + 0.18 * fx.mid)
        bright = 0.45 + 0.55 * fx.energy
        w1, w2, w3, p1, p2, p3 = self.w1, self.w2, self.w3, self.p1, self.p2, self.p3
        state, spark = self.state, self.spark
        for i in range(self.n):
            f = (0.5 + 0.27 * math.sin(w1[i] * t + p1[i])
                 + 0.15 * math.sin(w2[i] * t + p2[i])
                 + 0.08 * math.sin(w3[i] * t + p3[i]))
            target = drive * (0.18 + 0.82 * f)
            s = state[i] + (target - state[i]) * 0.40
            state[i] = s
            v = clamp(s) ** 1.45 * bright
            r, g, b = fire_ramp(v)
            sp = spark[i]
            if fx.treble > 0.6 and self.rng.random() < fx.treble * 0.03:
                sp = 1.0
            else:
                sp *= 0.72
            spark[i] = sp
            if sp > 0.02:
                r = min(255, r + int(200 * sp))
                g = min(255, g + int(200 * sp))
                b = min(255, b + int(220 * sp))
            out.append((r, g, b))
        return out


class Spectrum(Effect):
    """Equalizzatore: inizio asse = bassi, fine = acuti, con picchi che scendono."""
    name = "Spettro"

    def _resize(self, n):
        self.peaks = [0.0] * n

    def render(self, fx, dt):
        spec = fx.spec
        m = len(spec) - 1
        out = []
        for i in range(self.n):
            u = i / (self.n - 1) if self.n > 1 else 0.0
            x = u * m
            j = int(x)
            frac = x - j
            v = spec[j] * (1.0 - frac) + spec[min(j + 1, m)] * frac
            # ogni LED e' una "barra": la sua altezza e' la luminosita'
            value = 0.04 + 0.96 * clamp(v) ** 1.5
            self.peaks[i] = max(v, self.peaks[i] - dt * 0.35)
            out.append(hsv(u * 0.78, 0.95, value))
        return out


class Intensity(Effect):
    """Tutta la striscia respira con il volume, colore ambra fisso."""
    name = "Intensità"

    def _resize(self, n):
        self.flash = 0.0

    def render(self, fx, dt):
        if fx.beat:
            self.flash = 0.20
        else:
            self.flash *= 0.85
        v = clamp(0.05 + 0.95 * fx.energy + self.flash)
        out = []
        for i in range(self.n):
            u = i / (self.n - 1) if self.n > 1 else 0.5
            k = v * (0.85 + 0.15 * math.sin(u * math.pi))
            out.append((int(255 * k), int(150 * k), int(40 * k)))
        return out


class Wave(Effect):
    """Arcobaleno che scorge: velocita' col ritmo dei bassi, luce col volume."""
    name = "Onda"

    def _resize(self, n):
        self.phase = 0.0

    def render(self, fx, dt):
        self.phase = (self.phase + dt * (0.10 + 0.55 * fx.bass)
                      + (0.06 if fx.beat else 0.0)) % 1.0
        value = 0.15 + 0.85 * fx.energy
        out = []
        for i in range(self.n):
            u = i / (self.n - 1) if self.n > 1 else 0.0
            out.append(hsv(u * 0.75 + self.phase, 0.95, value))
        return out


class Beats(Effect):
    """A ogni colpo parte un anello di luce che si allarga e sfuma."""
    name = "Battiti"

    def _resize(self, n):
        self.heat = [0.0] * n
        self.rings = []
        self.last_origin = 0

    def render(self, fx, dt):
        n = self.n
        if fx.beat and n:
            origin = (self.last_origin + self.rng.randint(max(1, n // 4), max(2, n // 2))) % n
            self.last_origin = origin
            self.rings.append([origin, 0.0, 1.0])
            self.rings = self.rings[-4:]
        decay = 0.82 ** (dt * 25.0)
        heat = self.heat
        for i in range(n):
            heat[i] *= decay
        sigma = 2.2
        for ring in self.rings:
            origin, radius, amp = ring
            if amp < 0.03:
                continue
            for i in range(n):
                d = abs(i - origin)
                d = min(d, n - d)
                g = math.exp(-((d - radius) ** 2) / (2.0 * sigma * sigma)) * amp
                if g > heat[i]:
                    heat[i] = g
            ring[1] += dt * 22.0
            ring[2] = amp * decay
        self.rings = [r for r in self.rings if r[2] >= 0.03]
        base = 0.10 * fx.bass + 0.05 * fx.level
        return [fire_ramp(heat[i] * 1.1 + base) for i in range(n)]


class SoundColor(Effect):
    """Un colore unico che cambia con il timbro: caldo sui bassi, freddo sugli acuti."""
    name = "Colori dal suono"

    def _resize(self, n):
        self.hue = 0.02

    def render(self, fx, dt):
        target = 0.005 + 0.62 * fx.centroid
        d = ((target - self.hue + 0.5) % 1.0) - 0.5
        self.hue = (self.hue + d * 0.12) % 1.0
        value = 0.08 + 0.92 * fx.energy
        sat = 0.92 - 0.25 * fx.treble
        out = []
        for i in range(self.n):
            u = i / (self.n - 1) if self.n > 1 else 0.0
            out.append(hsv(self.hue + 0.08 * u, sat, value))
        return out




# ------------------------------------------------------------------ profili
# i colori del ritmo: rosso, ambra, verde, ciano, blu, magenta (uno per battuta)
_PALETTE = (0.0, 0.10, 0.33, 0.50, 0.60, 0.83)
_FADE = 4             # fotogrammi di sfumatura quando Auto cambia look


def _period(fx):
    """Il tempo del brano, se e' riconosciuto e sensato; altrimenti mezzo secondo."""
    return fx.period if 0.2 < fx.period < 2.0 else 0.5


class Rhythm(Effect):
    """Profilo Ritmo: a ogni battito un'onda di luce parte dall'inizio dell'asse e corre
    fino in fondo; il colore cambia a ogni battuta e in sei battute copre tutti i colori.
    Sul primo tempo un lampo bianco, con i piatti scintille bianche."""
    name = "Ritmo"

    def __init__(self, seed=7):
        super().__init__(seed)
        self.wave_r = self.wave_amp = self.flash = self.pulse = 0.0
        self.hue, self.hue_i, self.count = _PALETTE[0], 0, 0
        self.drift = 0.0
        self.last_beat = -10.0

    def _resize(self, n):
        self.spark = [0.0] * n

    def wake(self):
        self.wave_r = self.wave_amp = self.flash = self.pulse = 0.0

    def render(self, fx, dt):
        n = self.n
        if not n:
            return []
        L = float(n - 1) if n > 1 else 1.0
        period = _period(fx)
        if fx.beat:
            s = fx.beat_strength
            self.pulse = 0.55 + 0.45 * s
            self.wave_r, self.wave_amp = 0.0, 0.55 + 0.45 * s
            self.count += 1
            first = fx.beat_pos == 0 if fx.period else self.count % 4 == 1
            if first:
                self.hue_i = (self.hue_i + 1) % len(_PALETTE)
                self.hue = _PALETTE[self.hue_i]
                self.flash = 0.35 + 0.45 * s
            self.last_beat = fx.t
        elif fx.t - self.last_beat > 2.0:
            # nessun battito da un po' (intro, passaggio senza ritmo): il colore cammina da solo
            self.hue = (self.hue + dt * 0.015) % 1.0
        self.pulse *= math.exp(-dt / 0.16)
        self.flash *= math.exp(-dt / 0.07)
        self.wave_r += dt * 1.35 * L / period          # attraversa l'asse in tre quarti di battito
        self.drift = (self.drift + dt * (0.05 + 0.25 * min(1.0, fx.bass))) % 1.0
        base = 0.07 + 0.42 * fx.level + 0.30 * self.pulse
        sigma = max(1.2, 0.07 * L) if L > 3.0 else 0.6
        two = 2.0 * sigma * sigma
        hue, wr, wa, flash, drift = self.hue, self.wave_r, self.wave_amp, self.flash, self.drift
        treble = fx.treble
        spark, out = self.spark, []
        for i in range(n):
            u = i / L
            d = u * L - wr
            g = math.exp(-(d * d) / two) * wa
            v = base * (0.80 + 0.20 * math.sin(6.283 * (0.6 * u - drift)))
            v = v + g * (0.45 + 0.55 * (1.0 - 0.5 * u)) + flash * (0.5 + 0.5 * g)
            sat = 0.93 - 0.75 * min(1.0, g) - 0.9 * min(1.0, flash)
            r, gg, b = hsv(hue + 0.10 * u, sat, v)
            sp = spark[i]
            if treble > 0.5 and self.rng.random() < treble * 0.05:
                sp = 0.5 + 0.5 * treble
            else:
                sp *= 0.72
            spark[i] = sp
            if sp > 0.02:
                r = min(255, r + int(200 * sp))
                gg = min(255, gg + int(200 * sp))
                b = min(255, b + int(220 * sp))
            out.append((r, gg, b))
        return out


class Party(Effect):
    """Profilo Party, piu' deciso: a ogni battito la striscia cambia colore con un lampo,
    la cassa fa pulsare la luce e una fila di punti corre lungo l'asse, invertendo la
    corsa ogni battuta. I lampi restano al massimo due al secondo."""
    name = "Party"

    def __init__(self, seed=7):
        super().__init__(seed)
        self.wake()
        self.hue, self.hue_i = _PALETTE[0], 0

    def wake(self):
        self.pulse = self.flash = self.pos = 0.0
        self.dir = 1.0
        self.last_beat = -10.0

    def render(self, fx, dt):
        n = self.n
        if not n:
            return []
        L = float(n - 1) if n > 1 else 1.0
        period = _period(fx)
        if fx.beat:
            s = fx.beat_strength
            self.pulse = 0.6 + 0.4 * s
            self.last_beat = fx.t
            slow = period >= 0.4 or fx.beat_pos % 2 == 0     # mai piu' di due lampi al secondo
            self.flash = (0.45 + 0.5 * s) if slow and s >= 0.45 else 0.3 * s
            self.hue_i = (self.hue_i + 1) % len(_PALETTE)
            self.hue = _PALETTE[self.hue_i]
            if fx.beat_pos == 0 or not fx.period:
                self.dir = -self.dir
        elif fx.t - self.last_beat > 1.5:
            # senza battiti (intro, brano senza ritmo): il colore segue il timbro e i colpi
            # la luce
            self.hue += dt * 0.25 * (((0.05 + 0.8 * fx.centroid) - self.hue + 0.5) % 1.0 - 0.5)
            if fx.onset > 0.5:
                self.pulse = max(self.pulse, 0.5 + 0.5 * fx.onset)
                self.hue_i = (self.hue_i + 1) % len(_PALETTE)
                self.hue = _PALETTE[self.hue_i]
        self.pulse *= math.exp(-dt / 0.14)
        self.flash *= math.exp(-dt / 0.06)
        self.pos = (self.pos + dt * self.dir * L / (2.0 * period)) % L
        spacing = L / 5.0 if L > 5.0 else 1.0
        value = 0.12 + 0.30 * fx.level + 0.55 * self.pulse
        hue, flash, treble = self.hue, self.flash, fx.treble
        out = []
        for i in range(n):
            m = (i - self.pos) % spacing
            dist = min(m, spacing - m)
            dot = math.exp(-(dist * dist) / 1.28)
            v = value * (0.45 + 0.55 * dot) + flash * (0.6 + 0.4 * dot) + 0.35 * treble * dot
            out.append(hsv(hue + 0.05 * (i / L), 0.95 - 0.9 * min(1.0, flash), v))
        return out


class Auto(Effect):
    """Profilo automatico: Fuoco finche' il brano non ha un ritmo riconosciuto, poi Ritmo
    (tutti i colori, sul battito). Il passaggio e' sfumato e ha un'isteresi, cosi' non
    saltella nei passaggi dubbi."""
    name = "Auto"

    def __init__(self, seed=7):
        super().__init__(seed)
        self.sub = {"Fuoco": Fire(seed), "Ritmo": Rhythm(seed)}
        self.which = "Fuoco"
        self.last = self.old = None
        self.fade = _FADE

    def prepare(self, n):
        if n != self.n:
            self.n = n
            for eff in self.sub.values():
                eff.prepare(n)

    def render(self, fx, dt):
        want = self.which
        if want == "Fuoco" and fx.rhythm >= dsp.RHYTHM_ON:
            want = "Ritmo"
        elif want == "Ritmo" and fx.rhythm <= dsp.RHYTHM_OFF:
            want = "Fuoco"
        if want != self.which:
            self.old = self.last              # l'ultimo fotogramma del look che si lascia
            self.sub[want].wake()
            self.which, self.fade = want, 0
        frame = self.sub[self.which].render(fx, dt)
        if self.fade < _FADE and self.old is not None and len(self.old) == len(frame):
            k = self.fade / float(_FADE + 1.0)
            self.fade += 1
            frame = [(int(o[0] + (c[0] - o[0]) * k), int(o[1] + (c[1] - o[1]) * k),
                      int(o[2] + (c[2] - o[2]) * k)) for o, c in zip(self.old, frame)]
        self.last = frame
        return frame


EFFECTS = [Auto, Rhythm, Party, Fire, Spectrum, Intensity, Wave, Beats, SoundColor]
PROFILES = [cls.name for cls in EFFECTS[:3]]     # i profili a ritmo: Auto, Ritmo, Party
EFFECT_NAMES = [cls.name for cls in EFFECTS]


def make_effect(name):
    for cls in EFFECTS:
        if cls.name == name:
            return cls()
    raise KeyError(name)
