"""Griglia di battiti di un brano intero (modalita' Segui), con numpy.

Il bridge in Segui ha il file del brano (lo legge da Lyrion). Invece di inseguire il tempo su
8 secondi di storia - che e' quello che fa dsp.Analyzer, e che resta la riserva per stream,
radio, player virtuale e brani non analizzabili - lo analizza tutto una volta, in background,
e ricava una griglia che vale da capo a fondo: un tempo solo, i battiti al loro posto, la
battuta a 4 tempi con il primo tempo scelto dagli accenti.

Catena (analyze):
  audio mono 22050 Hz -> spettrogramma (finestra 1024, hop 512 = 23 ms) sommato in 40 bande
  logaritmiche 30-10000 Hz -> compressione logaritmica -> flusso: di quanto ogni banda cresce
  in due fotogrammi, solo la parte positiva, meno la media locale (conta il colpo, non il
  livello) -> inviluppo degli attacchi normalizzato.

Tempo: autocorrelazione dell'inviluppo su tutto il brano tra 55 e 220 BPM. I massimi (pesati con
una preferenza log-normale per i 120 BPM), con doppio e meta', sono i candidati. Di ognuno si
seguono i battiti e vince chi ha la somma piu' alta di sostegno nell'autocorrelazione e di
battiti sul colpo come indizio leggero (_choose). Le ottave le decide l'autocorrelazione: i
battiti da soli, a un tempo piu' lento, sono un sottoinsieme e sbagliano.

Battiti: programmazione dinamica sull'inviluppo (Ellis, 2007): ogni battito vale l'attacco
che ha sotto, meno una penalita' che cresce col logaritmo della distanza dal periodo. Cosi' i
battiti seguono i colpi veri anche dove il tempo non e' metronomico.

Battuta: per ogni battito l'accento, quasi tutto dalle bande basse (la cassa); il primo tempo
e' la posizione su 4 che in media ha l'accento piu' forte.

Qualita': quanto i battiti stanno su un colpo (on_rate) e quanto il tempo spicca
nell'autocorrelazione (clarity). Ne esce rhythm, 0..1, lo stesso numero che il motore in
tempo reale chiama rhythm: sotto una soglia Auto non accende i profili a ritmo.

E' il solo modulo del bridge che usa numpy; bridge.py lo importa in modo che, se manca, tutto
continui a funzionare con il motore in tempo reale.
"""
import logging
import math
import subprocess

import numpy as np

from wledbridge.dsp import LOUD          # sotto questo livello e' silenzio o rumore di fondo

log = logging.getLogger("wled-bridge.grid")

SR = 22050
N_FFT = 1024
HOP = 512                    # 23 ms: 43 fotogrammi al secondo
NBANDS = 40
F_LO, F_HI = 30.0, 10000.0
LOW_HZ = 150.0               # le bande sotto: la cassa
CHUNK = 2048                 # fotogrammi per volta nello spettrogramma (memoria contenuta)
MEAN_S = 0.5                 # media locale tolta al flusso: mezzo secondo
BPM_MIN, BPM_MAX = 55.0, 220.0
BPM_CENTER, BPM_STD_OCT = 120.0, 0.9   # la preferenza: 120 BPM, un'ottava di deviazione tipica
TIGHTNESS = 100.0
CANDIDATES = 4              # massimi locali dell'autocorrelazione da cui si parte (con doppio e meta')
ON_WEIGHT = 0.6              # battiti sul colpo accanto al sostegno dell'autocorrelazione (peso leggero)
PREDICTED = 0.35             # battito senza colpo sotto (come nel motore in tempo reale)
MIN_SECONDS = 8.0


class TrackGrid:
    """I battiti di un brano, in secondi dall'inizio del file."""

    def __init__(self, beats, strength, pos, bpm, clarity, on_rate, duration):
        self.beats = np.asarray(beats, dtype=np.float64)         # secondi
        self.strength = np.asarray(strength, dtype=np.float32)   # 0.35..1
        self.pos = np.asarray(pos, dtype=np.int8)                # 0..3 nella battuta
        self.bpm = float(bpm)
        self.period = 60.0 / float(bpm) if bpm > 0 else 0.0
        self.clarity = float(clarity)
        self.on_rate = float(on_rate)
        self.rhythm = float(_clamp((on_rate - 0.5) / 0.4) * _clamp((clarity - 0.08) / 0.25))
        self.duration = float(duration)

    def __len__(self):
        return len(self.beats)

    def frame(self, pos_s, span_s):
        """Il battito che cade in [pos_s, pos_s + span_s): (forza, posizione in battuta)
        oppure None se in quel fotogramma non cade nessun battito."""
        i = int(np.searchsorted(self.beats, pos_s, side="left"))
        if i >= len(self.beats) or self.beats[i] >= pos_s + span_s:
            return None
        return float(self.strength[i]), int(self.pos[i])

    def apply(self, fx, pos_s, span_s):
        """Sovrascrive su un Features i campi del ritmo con quelli della griglia."""
        hit = self.frame(pos_s, span_s)
        if fx.level < LOUD:       # silenzio o rumore di fondo: niente battiti, come fa il motore in
            hit = None             # tempo reale; la griglia da sola batterebbe anche nei silenzi
        fx.beat = hit is not None
        fx.beat_strength = hit[0] if hit else 0.0
        fx.beat_pos = hit[1] if hit else self.pos_after(pos_s)
        fx.period = self.period
        fx.bpm = self.bpm
        fx.rhythm = self.rhythm

    def pos_after(self, pos_s):
        """Posizione in battuta del prossimo battito (quando il fotogramma non ne ha)."""
        i = int(np.searchsorted(self.beats, pos_s, side="left"))
        i = min(i, len(self.beats) - 1)
        return int(self.pos[i]) if i >= 0 else 0


def _clamp(v, lo=0.0, hi=1.0):
    return min(hi, max(lo, float(v)))


def band_edges(nb=NBANDS, f_lo=F_LO, f_hi=F_HI, sr=SR, n_fft=N_FFT):
    """Estremi delle bande in bin dello spettro: crescenti, bande non vuote."""
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    edges = np.geomspace(f_lo, min(f_hi, sr / 2.0 - 1.0), nb + 1)
    idx = [1]
    for e in edges[1:]:
        j = int(np.searchsorted(freqs, e, side="left"))
        idx.append(max(idx[-1] + 1, j))
    if idx[-1] >= len(freqs):                      # l'ultima banda non va oltre Nyquist
        idx[-1] = len(freqs) - 1
        for k in range(nb - 1, 0, -1):
            idx[k] = min(idx[k], idx[k + 1] - 1)
    return np.array(idx, dtype=np.int64), freqs


_EDGES, _FREQS = band_edges()
_LOW_BANDS = int(np.searchsorted(_FREQS[_EDGES[:-1]], LOW_HZ))     # bande con inizio sotto LOW_HZ


def spectrogram_bands(x, n_fft=N_FFT, hop=HOP):
    """Energia per banda (fotogrammi x bande), finestra Hann, fotogrammi centrati."""
    x = np.asarray(x, dtype=np.float32)
    n = 1 + len(x) // hop
    xp = np.zeros(n_fft + (n - 1) * hop + n_fft, dtype=np.float32)
    xp[n_fft // 2:n_fft // 2 + len(x)] = x
    win = np.hanning(n_fft).astype(np.float32)
    edges = _EDGES
    out = np.empty((n, len(edges) - 1), dtype=np.float32)
    step = xp.strides[0] * hop
    for s in range(0, n, CHUNK):
        e = min(n, s + CHUNK)
        frames = np.lib.stride_tricks.as_strided(xp[s * hop:], shape=(e - s, n_fft),
                                                 strides=(step, xp.strides[0]))
        spec = np.abs(np.fft.rfft(frames * win, axis=1))[:, :edges[-1]]
        out[s:e] = np.add.reduceat(spec, edges[:-1], axis=1)
    return out


def _flux(bands):
    """Colpi: crescita positiva in due fotogrammi, meno la media locale; normalizzata."""
    ref = float(np.max(bands)) + 1e-9
    loud = np.log1p(1000.0 * bands / ref)
    d = np.zeros_like(loud)
    d[2:] = np.maximum(loud[2:] - loud[:-2], 0.0)
    flux = d.sum(axis=1)
    w = max(3, int(round(MEAN_S * SR / HOP)))
    c = np.cumsum(np.concatenate([[0.0], flux]))
    t = np.arange(len(flux))
    lo = np.maximum(t - w // 2, 0)
    hi = np.minimum(t + w // 2 + 1, len(flux))
    env = np.maximum(flux - (c[hi] - c[lo]) / (hi - lo), 0.0)
    scale = float(np.percentile(env, 99.0)) + 1e-9
    return np.minimum(env / scale, 2.0).astype(np.float64)


def onsets(bands):
    """(inviluppo degli attacchi, inviluppo nelle bande basse)."""
    return _flux(bands), _flux(bands[:, :_LOW_BANDS])


def _autocorr(env, fps, bpm_min=BPM_MIN, bpm_max=BPM_MAX):
    """Autocorrelazione dell'inviluppo ai ritardi da bpm_max a bpm_min: (ritardi, valori non
    distorti dal numero di coppie, varianza) oppure None se e' troppo corto."""
    x = env - env.mean()
    n = len(x)
    lag_min = max(2, int(math.floor(60.0 * fps / bpm_max)))
    lag_max = min(n - 2, int(math.ceil(60.0 * fps / bpm_min)))
    if lag_max <= lag_min:
        return None
    nfft = 1 << int(math.ceil(math.log2(2 * n)))
    spec = np.fft.rfft(x, nfft)
    ac = np.fft.irfft(spec * np.conj(spec), nfft)
    lags = np.arange(lag_min, lag_max + 1)
    return lags, np.maximum(ac[lags] / (n - lags), 0.0), float(np.dot(x, x)) / n + 1e-12


def _prior(bpms, center=BPM_CENTER, std_oct=BPM_STD_OCT):
    return np.exp(-0.5 * (np.log2(bpms / center) / std_oct) ** 2)


def tempo(env, fps, center=BPM_CENTER, std_oct=BPM_STD_OCT):
    """(BPM, clarity) del massimo dell'autocorrelazione pesato con la preferenza per i 120 BPM.
    clarity = quanto spicca rispetto alla varianza (0 = niente ritmo). Lo usa solo la diagnostica:
    per la griglia il tempo lo sceglie _choose, guardando anche dove cadono i battiti."""
    res = _autocorr(env, fps)
    if res is None:
        return 0.0, 0.0
    lags, ac, variance = res
    k = int(np.argmax(ac * _prior(60.0 * fps / lags, center, std_oct)))
    return 60.0 * fps / float(lags[k]), _clamp(float(ac[k]) / variance)


PEAK_MIN = 0.10               # un picco dell'inviluppo conta da un decimo degli attacchi forti in su


def _peaks(env):
    """I fotogrammi dei picchi dell'inviluppo degli attacchi (massimi locali non trascurabili).
    Non dipendono dal tempo candidato: servono a dire se un battito sta su un colpo."""
    mid = env[1:-1]
    ok = (mid >= env[:-2]) & (mid >= env[2:]) & (mid >= PEAK_MIN)
    return np.flatnonzero(ok) + 1


def _on_beats(env, beats):
    """Quota di battiti con un picco d'attacco entro un fotogramma (0..1). Non si guarda una
    finestra proporzionale al periodo: ai tempi veloci sarebbe stretta e farebbe sembrare sul
    colpo qualsiasi battito (misura del 19/12/2026: in «Sally» sceglieva 199 BPM)."""
    if not len(beats):
        return 0.0
    peaks = _peaks(env)
    if not len(peaks):
        return 0.0
    near = peaks[np.abs(beats[:, None] - peaks[None, :]).argmin(axis=1)]
    return float(np.mean(np.abs(near - beats) <= 1))


def _at_lag(values, lag, lags):
    """Il valore di una curva definita sui ritardi interi, a un ritardo qualsiasi (interpolazione
    lineare). Non si prende il massimo dei ritardi vicini: a ritardi corti la finestra sarebbe
    larga in proporzione e gonfierebbe i tempi veloci."""
    k = int(np.clip(math.floor(lag), int(lags[0]), int(lags[-1]) - 1)) - int(lags[0])
    frac = lag - float(lags[k])
    return float(values[k] * (1.0 - frac) + values[k + 1] * frac)


def _choose(env, fps):
    """Tra i tempi candidati sceglie quello piu' sostenuto dall'autocorrelazione, con i battiti
    sul colpo come indizio leggero. Candidati: i quattro massimi locali dell'autocorrelazione
    (pesati con la preferenza per i 120 BPM) e, di ciascuno, doppio e meta'. Per ognuno:
      support = quanto il ritmo spicca nell'autocorrelazione a quel periodo, con la preferenza
                per i 120 BPM dentro (0..1): decide le ottave
      on      = battiti con un picco d'attacco entro un fotogramma (0..1): avvicina i brani con
                le terzie («Sally»: l'autocorrelazione da sola sceglieva 136 BPM, a 99-101 i
                battiti stavano meglio)
    vince support + ON_WEIGHT*on. Il peso di on resta leggero perche' ha un pregiudizio
    strutturale: a un tempo piu' lento i battiti sono un sottoinsieme, e la quota sul colpo non
    puo' che salire (misura del 19/12/2026: con peso pieno «Diamante lei e luce lui» di Annalisa
    passava da 152 a 76 BPM). Le ottave le decide l'autocorrelazione.
    Cose provate il 19/12 e scartate: la forza dei colpi a metà battito (nel pop i piatti sugli
    ottavi valgono spesso piu' della metà della cassa), l'alternanza forte-debole dei battiti (in
    un 4/4 veloce cassa e rullante alternano per conto loro), la quota di battiti deboli (stesso
    pregiudizio dei lenti), e una finestra del "sul colpo" proporzionale al periodo (favoriva i
    veloci). Ritorna (BPM, clarity, on, battiti in fotogrammi)."""
    res = _autocorr(env, fps)
    if res is None:
        return 0.0, 0.0, 0.0, np.zeros(0, dtype=np.int64)
    lags, ac, variance = res
    bpms = 60.0 * fps / lags
    weighted = ac * _prior(bpms)
    peaks = [k for k in range(len(ac))
             if (k == 0 or ac[k] >= ac[k - 1]) and (k == len(ac) - 1 or ac[k] >= ac[k + 1])]
    peaks.sort(key=lambda k: weighted[k], reverse=True)
    cands = set()
    for k in peaks[:CANDIDATES]:
        for mul in (1.0, 0.5, 2.0):
            if BPM_MIN <= bpms[k] * mul <= BPM_MAX:
                cands.add(round(float(bpms[k]) * mul, 1))
    w_max = float(weighted.max()) + 1e-12
    best = None
    for b in sorted(cands):
        period = 60.0 * fps / b
        beats = dp_beats(env, period)
        if len(beats) < 4:
            continue
        on = _on_beats(env, beats)
        support = _at_lag(weighted, 60.0 * fps / b, lags) / w_max
        score = support + ON_WEIGHT * on
        if best is None or score > best[0]:
            best = (score, b, on, beats, support)
    if best is None:
        return 0.0, 0.0, 0.0, np.zeros(0, dtype=np.int64)
    _, b, on, beats, support = best
    clarity = _clamp(_at_lag(ac, 60.0 * fps / b, lags) / variance)
    log.debug("tempo scelto %.1f BPM: autocorrelazione %.2f, sul colpo %.2f (candidati: %s)",
              b, support, on, ", ".join("%.0f" % c for c in sorted(cands)))
    return b, clarity, on, beats


def dp_beats(env, period, tightness=TIGHTNESS):
    """Fotogrammi dei battiti (programmazione dinamica): seguono gli attacchi restando
    vicini al periodo."""
    n = len(env)
    if n == 0 or period <= 0:
        return np.zeros(0, dtype=np.int64)
    lo = max(1, int(period * 0.5))
    hi = max(lo + 1, int(period * 2.0))
    lags = np.arange(lo, hi + 1)
    pen = tightness * np.log(lags / period) ** 2
    total = np.zeros(n + hi)                 # i primi "hi" sono l'inizio virtuale
    back = np.full(n, -1, dtype=np.int64)
    total[hi:] = env
    for i in range(hi, n + hi):
        seg = total[i - lags] - pen
        j = int(np.argmax(seg))
        total[i] = env[i - hi] + seg[j]
        back[i - hi] = i - lags[j] - hi
    tail = hi + max(0, n - 2 * hi)
    start = tail + int(np.argmax(total[tail:]))
    out = []
    while start >= hi:
        out.append(start - hi)
        start = hi + back[start - hi]
    out.reverse()
    beats = np.array(out, dtype=np.int64)
    if not len(beats):
        return beats
    keep = np.concatenate([[True], np.diff(beats) > 0])
    return beats[keep]


def analyze(x, sr=SR):
    """Da un brano (campioni mono) alla griglia."""
    x = np.asarray(x, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if len(x) < MIN_SECONDS * sr:
        raise ValueError("brano troppo corto per una griglia (%.1f s)" % (len(x) / float(sr)))
    bands = spectrogram_bands(x)
    fps = float(sr) / HOP
    env, low = onsets(bands)
    duration = len(x) / float(sr)
    bpm, clarity, on_rate, beats = _choose(env, fps)
    if not bpm or len(beats) < 4:
        return TrackGrid([], [], [], bpm, clarity, 0.0, duration)
    period = 60.0 * fps / bpm
    while len(beats) > 4 and env[beats[0]] < 0.05:        # la catena puo' partire prima della musica
        beats = beats[1:]
    cols = np.clip(beats[:, None] + np.arange(-1, 2), 0, len(env) - 1)
    at = env[cols].max(axis=1)
    low_at = low[cols].max(axis=1)
    strength = np.minimum(1.0, PREDICTED + (1.0 - PREDICTED) * at / (float(np.percentile(at, 60)) + 1e-9))
    # il primo tempo lo dice il basso (la cassa): il rullante sul secondo e sul quarto e' spesso
    # il colpo piu' rumoroso in valore assoluto, e non e' il primo tempo
    accent = low_at + 0.2 * at
    means = [float(accent[i::4].mean()) if len(accent[i::4]) else 0.0 for i in range(4)]
    pos = (np.arange(len(beats)) - int(np.argmax(means))) % 4
    return TrackGrid(beats * (HOP / float(sr)), strength, pos, bpm, clarity, on_rate, duration)


def analyze_source(source, sr=SR, timeout=120, ffmpeg="ffmpeg"):
    """Decodifica un file o un indirizzo con ffmpeg e lo analizza."""
    raw = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-i", source, "-vn",
                          "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if raw.returncode != 0 or not raw.stdout:
        raise RuntimeError("ffmpeg non ha dato audio per %s: %s"
                           % (source, raw.stderr.decode("utf-8", "replace").strip()[:200]))
    return analyze(np.frombuffer(raw.stdout, dtype=np.float32), sr)
