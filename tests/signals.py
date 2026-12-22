"""Segnali di prova per i test: batteria sintetica a tempo (solo libreria standard)."""
import math
import random

from wledbridge import dsp


def _kick(sr, amp):
    """Cassa: tono che scende da 120 a 48 Hz e si spegne in circa 150 ms."""
    n = int(0.16 * sr)
    ph = 0.0
    out = []
    for j in range(n):
        f = 120.0 * (48.0 / 120.0) ** (j / n)
        ph += 2.0 * math.pi * f / sr
        out.append(amp * math.exp(-j / (0.055 * sr)) * math.sin(ph))
    return out


def _noise(sr, amp, seconds, tau, rng):
    n = int(seconds * sr)
    return [amp * math.exp(-j / (tau * sr)) * rng.uniform(-1.0, 1.0) for j in range(n)]


def _frames(out, hop):
    frames, buf = [], []
    for v in out:
        buf.append(int(max(-1.0, min(1.0, v)) * 32767))
        if len(buf) == hop:
            frames.append(buf)
            buf = []
    return frames


def drum_loop(bpm, seconds, sr=dsp.SR, hop=None, seed=5, kick=0.9, snare=0.55, hat=0.07,
              bed=0.0):
    """Cassa su ogni battito, rullante sul 2 e sul 4, hi-hat sugli ottavi.
    bed = rumore di fondo continuo (0 = nessuno)."""
    hop = sr // 25 if hop is None else hop
    rng = random.Random(seed)
    n = int(seconds * sr)
    out = [0.0] * n

    def add(at, sig):
        s = int(at)
        for j, v in enumerate(sig):
            if s + j >= n:
                break
            out[s + j] += v

    k = _kick(sr, kick)
    s = _noise(sr, snare, 0.12, 0.035, rng)
    h = _noise(sr, hat, 0.05, 0.012, rng)
    step = 60.0 / bpm * sr / 2.0          # un ottavo
    b = 0
    while b * step < n:
        if b % 2 == 0:
            add(b * step, k)
        if b % 8 in (2, 6):
            add(b * step, s)
        add(b * step, h)
        b += 1
    if bed:
        for i in range(n):
            out[i] += bed * rng.uniform(-1.0, 1.0)
    return _frames(out, hop)


def noise_bed(seconds, amp=0.2, sr=dsp.SR, hop=None, seed=9):
    """Rumore bianco costante: nessun ritmo."""
    hop = sr // 25 if hop is None else hop
    rng = random.Random(seed)
    return _frames([amp * rng.uniform(-1.0, 1.0) for _ in range(int(seconds * sr))], hop)


def chords(seconds, bpm=90, sr=dsp.SR, hop=None):
    """Armonici a tre voci, ciascuna raddoppiata un poco scordata e con vibrato: un suono
    tenuto che cambia accordo ogni battuta. Musica senza batteria."""
    hop = sr // 25 if hop is None else hop
    n = int(seconds * sr)
    beat = 60.0 / bpm
    roots = (220.0, 261.6, 174.6, 196.0)
    out = []
    for i in range(n):
        t = i / sr
        root = roots[int(t / (4.0 * beat)) % 4]
        v = 0.0
        for mult in (1.0, 1.2599, 1.4983):
            for det in (0.997, 1.003):
                f = root * mult * det * (1.0 + 0.004 * math.sin(2.0 * math.pi * 5.5 * t + mult))
                v += math.sin(2.0 * math.pi * f * t)
        out.append(0.04 * v)
    return _frames(out, hop)
