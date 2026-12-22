"""Analisi dell'audio in tempo reale, solo libreria standard.

Audio in ingresso: mono, 22050 Hz, campioni interi a 16 bit. Un frame = hop
(882 campioni = 40 ms a 25 fps).

Spettro: FFT (radix-2, in Python puro) su una finestra Hann di 2048 campioni
(93 ms), poi i bin vengono sommati in 16 bande a spaziatura logaritmica
(50-10000 Hz). E' un vero analizzatore: un tono a 100 Hz non "macchia" le bande
sopra i 160 Hz e nessuna frequenza cade tra due bande (le DFT a frequenze
sparse perdevano i toni intermedi). Costa circa 60 ms di CPU al secondo d'audio,
piu' una ventina per il tempo.

Colpi, su due strade:
  - flusso spettrale: quanto ogni banda cresce rispetto al fotogramma precedente,
    in misura relativa (conta il salto, non il volume assoluto), rapportato alla
    sua media recente. Su musica vera e' la misura affidabile, e serve a
    riconoscere il tempo; la finestra di 93 ms fa vedere il colpo nel fotogramma
    in cui entra, o in quello dopo;
  - colpi rapidi sull'ultimo hop, senza finestra: arrivano subito e servono agli
    effetti (cassa, rullante) e ai battiti finche' il tempo non e' riconosciuto.

Tempo. Sulla storia degli ultimi 8 secondi si cerca la griglia periodica su cui
i colpi stanno meglio (da 55 a 220 BPM); a parita' di griglia si preferiscono i
tempi usuali della musica popolare, 80-160 BPM. Il battito lo tiene poi un
inseguitore: esce sul momento previsto (cosi' la luce non arriva in ritardo) e i
colpi veri lo correggono, piano piano.

Da qui escono le "feature" che usano gli effetti:
  level, bass, mid, treble   0..1, normalizzate con un AGC lento (si adattano
                             al volume del brano: 1 = "forte" per quel brano)
  energy                     0..1 come level ma rispetto alla MEDIA del volume
                             (~6 s): 0.5 = forte come al solito, sotto nei piani
  spec                       16 bande 0..1 con picchi che scendono lentamente
  centroid                   0..1, baricentro dello spettro (0 = bassi, 1 = acuti)
  onset, kick, snare         0..1 salto di energia in questo fotogramma: su tutte
                             le bande, sui bassi (cassa), sugli alti (rullante, piatti)
  beat                       True nel fotogramma di un battito
  beat_strength              0..1 quanto e' marcato (0.35 se previsto senza un colpo)
  beat_pos                   0..3 posizione nella battuta (0 = primo tempo)
  period, bpm                tempo del brano (secondi per battito, battuti al minuto;
                             0 finche' non e' riconosciuto)
  rhythm                     0..1 quanto la musica ha un ritmo costante e riconosciuto
"""
import math
import operator
import random
import time
from collections import deque

SR = 22050
NBANDS = 16
F_LO = 50.0
F_HI = 10000.0       # piatti e hi-hat stanno qui: sotto Nyquist (11025 Hz)
WINDOW = 2048        # finestra Hann di 93 ms
FLOOR = 0.012        # ampiezza minima per la normalizzazione (evita rumore esaltato)
PEAK_DECAY = 0.9975  # il riferimento di picco scende: meta' in ~11 s
REL_FLOOR = 0.20     # una banda non puo' essere gonfiata oltre 5x rispetto al totale

# percorso rapido (sull'hop, senza finestra)
SUB_BLOCKS = 4       # l'hop e' diviso in sotto-blocchi da ~10 ms: un colpo corto non si diluisce
HP_HZ = 2500.0       # passa-alta (12 dB/ottava) per gli alti

# colpi dal flusso spettrale
FLUX_REF = 0.02      # una banda conta da 50 volte sotto il livello del fotogramma in su
FLUX_FLOOR = 1e-5
FLUX_MEAN_S = 1.2    # il flusso e' rapportato alla sua media su ~1.2 s (1 = attivita' normale)
FLUX_EPS = 0.08
ODF_MIN = 0.25       # sotto, nella storia del tempo non vale la pena di tenerlo
HIT_MIN = 0.8        # colpo: il flusso deve superare di tanto la mediana recente...
HIT_K = 1.0          # ...piu' la mediana stessa (con musica fitta la soglia sale)
HIT_MAX = 3.0
HIT_LAG = 0.4        # fotogrammi: il colpo inizia un poco prima del picco del flusso
STRONG = 1.5         # da questa forza in su un colpo e' un accento (cassa, rullante)
LOUD = 0.006         # sotto questo livello non ci sono colpi: rumore di fondo

# colpi rapidi (effetti, battiti prima del tempo)
FLUX_CAP = 2.0       # il salto e' il logaritmo del rapporto (1 = raddoppiato), saturato
FAST_REL = 1.5       # forte se l'energia supera di tanto la media recente della sua banda
FAST_MEAN_S = 3.0
FAST_MIN = 0.45

# tempo
BPM_MIN, BPM_MAX = 55.0, 220.0
TEMPO_WIN_S = 8.0    # storia su cui si cerca la griglia del tempo
TEMPO_MIN_S = 2.0    # ma dopo 2 s di musica si prova gia'
TEMPO_EVERY_S = 0.32 # una stima ogni 320 ms
LAG_STEP = 0.25      # ricerca larga: da 55 a 220 BPM a passi di un quarto di fotogramma...
LAG_FINE = 0.03      # ...poi fine: in 8 s di storia un decimo di fotogramma di errore...
                    # ...perde l'allineamento
TEMPO_TOP = 4        # ...attorno ai quattro periodi migliori della ricerca larga
TEMPO_RECENT_S = 4.0 # ...che si fa solo sugli ultimi 4 secondi
TEMPO_TOL = 0.08     # due tempi "uguali" differiscono meno dell'8%
TEMPO_AGREE = 2      # il primo tempo vuole 2 stime che concordano...
TEMPO_SWITCH = 3     # ...un cambio di tempo ne vuole 3
TEMPO_CLARITY = 2.5  # e sulla griglia i colpi devono spiccare: 2 volte e mezza la media
TEMPO_RATE = 0.6     # con un accento sul 60% dei suoi punti, per almeno 3 battiti...
TEMPO_CLARITY_SURE = 3.5   # ...che con solo tre battiti devono essere il 90%, e spiccare di piu'
TEMPO_RATE_SURE = 0.9

TEMPO_BEATS = 3      # bastano tre battiti sulla griglia: anche i brani lenti partono presto
TEMPO_KEEP = 1.15    # il tempo gia' seguito si cambia solo se un altro e' nettamente migliore
PRIOR_BPM = 112.0    # a parita' di griglia si preferiscono gli 80-160 BPM: li' sta quasi
PRIOR_OCTAVES = 0.7  # sempre il battito (a meta' tempo o sugli ottavi si cade facilmente)
DP_TIGHT = 60.0      # quanto costa allontanarsi dal periodo (logaritmo della distanza, al quadrato)
DP_BONUS = 0.3       # piccolo vantaggio del flusso attorno alla fase gia' seguita (isteresi)
CONF_MIN = 0.30      # sotto questa fiducia i battiti previsti non si emettono
PREDICTED = 0.35     # forza minima di un battito
RHYTHM_ON = 0.65     # Auto passa a Ritmo sopra questo valore...
RHYTHM_OFF = 0.40    # ...e torna al Fuoco sotto questo

_FAR = -10 ** 6      # "mai successo" per i numeri di fotogramma


class Features:
    __slots__ = ("t", "level", "energy", "bass", "mid", "treble", "spec", "centroid", "beat",
                 "beat_strength", "beat_pos", "period", "bpm", "rhythm", "onset", "kick", "snare")

    def __init__(self):
        self.t = 0.0
        self.level = self.energy = self.bass = self.mid = self.treble = 0.0
        self.spec = [0.0] * NBANDS
        self.centroid = 0.0
        self.beat = False
        self.beat_strength = 0.0
        self.beat_pos = 0
        self.period = self.bpm = 0.0
        self.rhythm = self.onset = self.kick = self.snare = 0.0


def band_edges(nbands=NBANDS, f_lo=F_LO, f_hi=F_HI):
    return [f_lo * (f_hi / f_lo) ** (k / nbands) for k in range(nbands + 1)]


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def smooth(current, target, attack=0.6, release=0.10):
    k = attack if target > current else release
    return current + (target - current) * k


def _flux(e, prev, floor):
    """Salto di energia da un fotogramma al successivo: 0 se non cresce, altrimenti il
    logaritmo del rapporto (1.0 = raddoppiato), saturato a FLUX_CAP."""
    if e <= prev:
        return 0.0
    return min(FLUX_CAP, math.log(max(e, floor) / max(prev, floor)))


def _prior(bpm):
    d = math.log2(bpm / PRIOR_BPM) / PRIOR_OCTAVES
    return math.exp(-0.5 * d * d)


def fft(a):
    """FFT iterativa in-place (radix-2, lista di complessi, lunghezza potenza di 2)."""
    n = len(a)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        step = _twiddles(length)
        half = length >> 1
        for i in range(0, n, length):
            for k in range(half):
                t = step[k] * a[i + k + half]
                u = a[i + k]
                a[i + k] = u + t
                a[i + k + half] = u - t
        length <<= 1
    return a


_TWIDDLES = {}


def _twiddles(length):
    tw = _TWIDDLES.get(length)
    if tw is None:
        ang = -2.0 * math.pi / length
        tw = [complex(math.cos(ang * k), math.sin(ang * k)) for k in range(length // 2)]
        _TWIDDLES[length] = tw
    return tw


class Analyzer:
    """Trasforma blocconi di campioni in Features (uno per hop)."""

    def __init__(self, hop=SR // 25, sr=SR, nbands=NBANDS, fps=25.0, window=WINDOW, seed=1):
        self.hop = int(hop)
        self.sr = sr
        self.n = nbands
        self.fps = float(fps)
        self.N = int(window)
        if self.N & (self.N - 1):
            raise ValueError("window deve essere una potenza di 2")
        self.edges = band_edges(nbands)
        self.centers = [math.sqrt(self.edges[k] * self.edges[k + 1]) for k in range(nbands)]
        self.hann = [0.5 - 0.5 * math.cos(2.0 * math.pi * n / (self.N - 1)) for n in range(self.N)]
        self.hann_sum = sum(self.hann)
        hz_per_bin = sr / float(self.N)
        # fasce di bin dell'FFT per ogni banda: (primo bin, ultimo bin) inclusi
        self.bin_range = []
        for k in range(nbands):
            lo = max(1, int(math.ceil(self.edges[k] / hz_per_bin - 0.5)))
            hi = min(self.N // 2 - 1, int(math.floor(self.edges[k + 1] / hz_per_bin - 0.5)))
            self.bin_range.append((lo, hi))
        self.buf = [0.0] * self.N
        # percorso rapido (sull'hop, senza finestra): passa-basso a 150 Hz (2 poli) per i
        # bassi, passa-alta a HP_HZ (2 stadi) per gli alti
        self._ba = 1.0 - math.exp(-2.0 * math.pi * 150.0 / sr)
        self._bh = 1.0 / (1.0 + sr / (2.0 * math.pi * HP_HZ))
        self._y1 = self._y2 = self._h1 = self._h2 = 0.0
        self._sub = max(1, self.hop // SUB_BLOCKS)
        self.e_b = self.e_bh = self.e_h = self.e_f = 0.0
        self.p_b = self.p_bh = self.p_h = self.p_f = [0.0, 0.0]   # energia dei due fotogrammi prima
        self.m_b = self.m_h = self.m_f = 0.0                       # media recente per banda
        self.fm_k = 1.0 / max(1.0, FAST_MEAN_S * fps)
        self.pa = None                         # spettro del fotogramma precedente (in scala log)
        self.fl_mean = 0.0                     # media recente del flusso spettrale
        self.fl_k = 1.0 / max(1.0, FLUX_MEAN_S * fps)
        self.env = deque(maxlen=3)             # flusso degli ultimi fotogrammi: per vedere i picchi
        self.recent = deque(maxlen=int(fps * 1.2))   # ...e la loro mediana
        self.quiet = 0
        self.peak = {"bass": FLOOR, "mid": FLOOR, "treble": FLOOR, "level": FLOOR}
        self.peak_spec = [FLOOR] * nbands
        self.sm = {"bass": 0.0, "mid": 0.0, "treble": 0.0, "level": 0.0}
        self.spec = [0.0] * nbands
        self.rng = random.Random(seed)
        self.fx = Features()
        # media lenta del volume (~6 s): serve a far vedere i piani e i forti
        # anche sulla musica compressa, dove il livello e' quasi sempre alto
        self.mean_level = 0.0
        self.mean_k = 1.0 / max(1.0, 6.0 * fps)
        self.bands_of = {
            "bass": [k for k, c in enumerate(self.centers) if c < 160.0],
            "mid": [k for k, c in enumerate(self.centers) if 160.0 <= c < 2000.0],
            "treble": [k for k, c in enumerate(self.centers) if c >= 2000.0],
        }
        # tempo e battito
        fps_i = max(1, int(round(fps)))
        self.k = 0                       # fotogrammi visti finora
        self.gap_s = 4.0 * self.hop / float(sr)      # piu' fotogrammi saltati di tanti: l'audio e' saltato
        self.quiet_max = max(1, fps_i)               # un secondo di quiete e il ritmo si perde
        self.tempo_win = max(4, int(TEMPO_WIN_S * fps))
        self.tempo_min = max(4, int(TEMPO_MIN_S * fps))
        self.tempo_every = max(1, int(round(TEMPO_EVERY_S * fps)))
        self.tempo_recent = max(8, int(TEMPO_RECENT_S * fps))
        self.odf = deque(maxlen=self.tempo_win)      # flusso spettrale, un valore per fotogramma
        self.hits = deque(maxlen=self.tempo_win)     # nei fotogrammi in cui il flusso ha un picco
        self.period = 0.0               # fotogrammi per battito (0 = tempo non riconosciuto)
        self.clarity = 0.0              # quanto la griglia fa spiccare i colpi (1 = nessun ritmo)
        self.cand, self.cand_n = 0.0, 0
        self.next_beat = None           # quando e' previsto il prossimo battito (in fotogrammi)
        self.conf = 0.0                 # quota dei battiti confermati da un colpo vero
        self.last_fire = _FAR
        self.beat_idx, self.beat_pos = 0, 0
        self.beat_hist = deque(maxlen=12)            # forza degli ultimi battiti (per la battuta)
        self.bar_off, self.bar_cand, self.bar_votes = 0, 0, 0
        self.pos_s = [0.6] * 4               # forza abituale di ciascun tempo della battuta
        self.pending = deque()                # battiti usciti da poco: fra due fotogrammi si sapra' quanto erano forti
        self.rhythm = 0.0
        self._wall = None
        self.t = 0.0

    # ------------------------------------------------------------------ spettro
    def amplitudes(self, norm):
        """Ampiezza (0..1 come il segnale) di ogni banda sull'ultima finestra."""
        buf = self.buf
        buf.extend(norm)
        if len(buf) > self.N:
            del buf[:len(buf) - self.N]
        spec = fft(list(map(operator.mul, buf, self.hann)))
        gain = 1.0 / self.hann_sum
        out = []
        for lo, hi in self.bin_range:
            acc = 0.0
            for k in range(lo, hi + 1):
                acc += abs(spec[k])
            # somma dei moduli diviso W(0): un tono di ampiezza A da' sempre ~A
            # sia che cada su un bin (A/2*W(0) sul centrale + A/4*W(0) sui due
            # vicini) sia tra due bin. Con la somma delle potenze oscillerebbe del 20%.
            out.append(gain * acc)
        return out

    def _fast(self, norm):
        """Energie dell'ultimo hop, senza finestra (un colpo si vede nel fotogramma in cui
        inizia). Alti (sopra HP_HZ) e banda intera: massimo fra i sotto-blocchi di ~10 ms,
        cosi' un colpo corto non viene diluito. Bassi (sotto i 150 Hz): per misurare una
        cassa servono almeno 20 ms, quindi massimo fra le finestre di 20 ms; l'energia
        dell'intero hop serve al colpo come conferma."""
        a, h, sub = self._ba, self._bh, self._sub
        y1, y2, h1, h2 = self._y1, self._y2, self._h1, self._h2
        last = len(norm) - 1
        b = hi = fu = 0.0
        m = 0
        bh = bf = b1 = bb = bt = 0.0
        for j, x in enumerate(norm):
            y1 += a * (x - y1)
            y2 += a * (y1 - y2)
            h1 += h * (x - h1)
            h2 += h * (h1 - h2)
            v = x - h2
            b += y2 * y2
            hi += v * v
            fu += x * x
            m += 1
            if m == sub and j < last:
                if hi > bh:
                    bh = hi
                if fu > bf:
                    bf = fu
                if b1 + b > bb:
                    bb = b1 + b
                b1 = b
                bt += b
                b = hi = fu = 0.0
                m = 0
        self._y1, self._y2, self._h1, self._h2 = y1, y2, h1, h2
        if m:
            k = sub / float(m)          # riportato a un sotto-blocco pieno
            b *= k
            hi *= k
            fu *= k
            if hi > bh:
                bh = hi
            if fu > bf:
                bf = fu
            if b1 + b > bb:
                bb = b1 + b
            bt += b
        self.e_b = math.sqrt(bb / (2.0 * sub))
        self.e_bh = math.sqrt(bt / max(1, len(norm)))
        self.e_h = math.sqrt(bh / sub)
        self.e_f = math.sqrt(bf / sub)

    @staticmethod
    def _agc(store, key, value, reference=None):
        p = store[key]
        if value > p:
            p = value
        else:
            p = max(value, p * PEAK_DECAY, FLOOR)
        if reference is not None:
            p = max(p, REL_FLOOR * reference)
        store[key] = p
        # cancello assoluto: sotto FLOOR*2.5 (-34 dBFS) e' rumore, non va gonfiato
        gate = min(1.0, value / (FLOOR * 2.5))
        return min(1.0, value / p) * gate

    # ------------------------------------------------------------------- colpi
    def _onsets(self):
        """Forza dei colpi rapidi su bassi, alti e banda intera: quanto l'energia e'
        salita rispetto al piu' alto dei due fotogrammi precedenti (cosi' il tremolio
        di un suono tenuto non diventa una raffica di colpi), pesata per quanto il colpo
        supera la media recente della sua banda (uno strumento piano con l'attacco
        secco non e' un colpo forte). Per i bassi ci vogliono sia la finestra di 20 ms
        sia l'hop intero."""
        e_b, e_bh, e_h, e_f = self.e_b, self.e_bh, self.e_h, self.e_f
        m_b, m_h, m_f = self.m_b, self.m_h, self.m_f
        o_b = min(_flux(e_b, max(self.p_b), 0.004), _flux(e_bh, max(self.p_bh), 0.003)) \
            * min(1.0, e_b / (FAST_REL * m_b + 1e-4))
        o_h = _flux(e_h, max(self.p_h), 0.001) * min(1.0, e_h / (FAST_REL * m_h + 1e-4))
        o_f = _flux(e_f, max(self.p_f), 0.005) * min(1.0, e_f / (FAST_REL * m_f + 1e-4))
        self.p_b, self.p_bh = [e_b, self.p_b[0]], [e_bh, self.p_bh[0]]
        self.p_h, self.p_f = [e_h, self.p_h[0]], [e_f, self.p_f[0]]
        self.m_b += (e_b - m_b) * self.fm_k
        self.m_h += (e_h - m_h) * self.fm_k
        self.m_f += (e_f - m_f) * self.fm_k
        return o_b, o_h, o_f

    def _flux(self, amps, level_raw):
        """Flusso spettrale: crescita di ogni banda rispetto al fotogramma precedente, in
        scala logaritmica (misura relativa: conta il salto, non il volume). Le bande
        sotto il 2% del livello del fotogramma non contano: e' rumore di fondo."""
        ref = FLUX_REF * level_raw + FLUX_FLOOR
        la = [math.log(a + ref) for a in amps]
        pa = self.pa
        self.pa = la
        if pa is None:
            return 0.0
        return sum(a - b for a, b in zip(la, pa) if a > b) / self.n

    # ------------------------------------------------------ tempo e battito
    def reset_phase(self):
        """Fotogrammi saltati, pausa o quiete: il punto della musica non e' continuo con il
        precedente, quindi la fase va ricalcolata. La storia dei colpi resta: se e' lo
        stesso brano (di solito lo e') tempo e fase tornano buoni in un attimo."""
        self.pa = None
        self.p_b = self.p_bh = self.p_h = self.p_f = [0.0, 0.0]
        self.env.clear()
        self.next_beat = None
        self.cand, self.cand_n = 0.0, 0
        self.conf *= 0.8
        self.pending.clear()

    def reset(self):
        """Un altro brano: si riparte senza sapere niente del tempo."""
        self.reset_phase()
        self.period, self.clarity = 0.0, 0.0
        self.conf = self.rhythm = 0.0
        self.beat_idx, self.beat_pos = 0, 0
        self.beat_hist.clear()
        self.bar_off, self.bar_cand, self.bar_votes = 0, 0, 0

    @property
    def clar(self):
        """Il ritmo che spicca, da 0 (nessuno) a 1 (marciata)."""
        return clamp((self.clarity - 1.5) / 2.5)

    @staticmethod
    def _fold(nz, hits, lag):
        """Piega la storia dei colpi su una griglia di periodo lag (anche frazionario): ogni
        colpo finisce nel suo punto del battito. Restituisce energia e numero di colpi per
        punto, in bin da mezzo fotogramma. nz = [(fotogramma, forza)] dei soli colpi."""
        B = max(4, int(round(2.0 * lag)))
        scale = B / lag
        e = [0.0] * B
        c = [0] * B
        for i, v in nz:
            b = int((i % lag) * scale) % B
            e[b] += v
            if hits[i]:
                c[b] += 1
        return e, c

    def _grid(self, nz, hits, lag, total, n, span=1):
        """Quanto i colpi stanno su una griglia di periodo lag. Restituisce (punteggio,
        fase, quanto la griglia spicca, quota dei punti con un accento, energia raccolta).
        Il punteggio cresce con lo spicco (quanto la griglia concentra i colpi rispetto
        alla media), con l'energia che raccoglie e col quadrato della quota dei suoi punti
        che hanno un accento. Cosi' una griglia ogni due battiti non vince solo perche'
        evita i battiti deboli, e una sugli ottavi non vince solo perche' li prende tutti.
        Ogni punto copre span mezzi fotogrammi per lato, piu' il proprio."""
        e, c = self._fold(nz, hits, lag)
        B = len(e)
        b = max(range(B), key=e.__getitem__)
        on = co = 0.0
        for d in range(-span, span + 1):
            on += e[(b + d) % B]
            co += c[(b + d) % B]
        points = n / lag
        captured = on / total if total else 0.0
        contrast = (on / points) / (total / n)
        phi = (b + 0.5) * lag / B
        reach = (span + 0.5) * lag / B
        g = {}
        half = lag / 2.0
        for i, v in nz:
            if abs(((i - phi + half) % lag) - half) <= reach:
                m = int(math.floor((i - phi) / lag + 0.5))
                g[m] = g.get(m, 0.0) + v
        count = max(1, int(math.ceil((n - phi) / lag)))
        acc = 0.0
        for m in range(count):
            acc += min(1.0, g.get(m, 0.0) / STRONG)
        rate = acc / count
        return contrast * math.sqrt(captured) * rate * rate, phi, contrast, rate, captured

    def _estimate(self):
        """Il tempo: il periodo per cui i colpi stanno meglio su una griglia. Prima una
        ricerca larga (da 55 a 220 BPM, a quarti di fotogramma) sugli ultimi 4 secondi, poi
        una fine attorno ai quattro migliori su tutta la storia. Un tempo nuovo si adotta
        solo se e' confermato da due stime (tre se ne cambia uno gia' noto) e se sulla
        sua griglia i colpi spiccano, con un accento su buona parte dei battiti."""
        o = self.odf
        n = len(o)
        hits = self.hits
        fps = self.fps
        l_min = max(3.0, fps * 60.0 / BPM_MAX)
        l_max = max(l_min + 1.0, fps * 60.0 / BPM_MIN)
        recent = min(n, self.tempo_recent)
        r_o, r_h = list(o)[-recent:], list(hits)[-recent:]
        r_nz = [(i, v) for i, v in enumerate(r_o) if v]
        r_total = sum(r_o)
        if r_total <= 1e-9:
            return                         # nessun colpo (tono fermo, silenzio): niente da stimare
        coarse = []
        lag = l_min
        while lag <= l_max + 1e-9:
            coarse.append((self._grid(r_nz, r_h, lag, r_total, recent)[0], round(lag, 4)))
            lag += LAG_STEP
        coarse.sort(reverse=True)
        o_l, h_l = list(o), list(hits)
        total = sum(o_l) or 1.0
        nz = [(i, v) for i, v in enumerate(o_l) if v]
        best, tried = None, set()
        for _, base in coarse[:TEMPO_TOP]:
            for j in range(-5, 6):
                cand = round(base + LAG_FINE * j, 4)
                if cand < l_min or cand > l_max or cand in tried:
                    continue
                tried.add(cand)
                score, phi, contrast, rate, captured = self._grid(nz, h_l, cand, total, n)
                s = score * _prior(fps * 60.0 / cand)
                if self.period and abs(cand - self.period) <= TEMPO_TOL * self.period:
                    s *= TEMPO_KEEP          # il tempo seguito si cambia solo se un altro spicca
                if best is None or s > best[0]:
                    best = (s, cand, phi, contrast, rate)
        s, cand, phi, self.clarity, rate = best
        if self.period and abs(cand - self.period) <= TEMPO_TOL * self.period:
            self.period += (cand - self.period) * 0.25       # aggiustamento fine
            self.cand_n = 0
            self._dp_phase()
            return
        if self.cand and abs(cand - self.cand) <= TEMPO_TOL * self.cand:
            self.cand_n += 1
        else:
            self.cand, self.cand_n = cand, 1
        needed = TEMPO_SWITCH if self.period else TEMPO_AGREE
        beats_on_grid = rate * n / cand
        # con pochi battiti sulla griglia si vuole piu' certezza (altrimenti anche il rumore
        # trova un tempo)
        few = beats_on_grid < TEMPO_BEATS + 1
        if (self.cand_n >= needed and beats_on_grid >= TEMPO_BEATS
                and self.clarity >= (TEMPO_CLARITY_SURE if few else TEMPO_CLARITY)
                and rate >= (TEMPO_RATE_SURE if few else TEMPO_RATE)):
            self.period, self.cand_n = self.cand, 0
            self.next_beat = None
            self._dp_phase()

    def _dp_phase(self):
        """La fase del battito: sulla storia dei colpi cerca il percorso di battiti che
        raccoglie piu' flusso tenendo le distanze vicine al periodo (programmazione
        dinamica, come in librosa). Dall'ultimo battito dice quando andra' il prossimo,
        e da quanto i battiti stanno sui colpi viene la fiducia. La fase gia' seguita
        ha un piccolo vantaggio, per non saltare da un battito all'altro a meta' tempo."""
        o = self.odf
        n, P = len(o), self.period
        if n < 3 * P:
            return
        first = self.k - n + 1                 # fotogramma piu' vecchio nella storia
        nb = self.next_beat
        values = list(o)
        fresh = n - 2                           # negli ultimi due fotogrammi un colpo non si vede ancora
        if nb is not None:
            t = nb + P * math.ceil((first + HIT_LAG - nb) / P) - HIT_LAG
            while t < first + fresh:
                for q in (int(math.floor(t)), int(math.floor(t)) + 1):
                    if first <= q < first + fresh and abs(q - t) <= 1.0:
                        values[q - first] += DP_BONUS
                t += P
        lo = max(1, int(round(P / 2.0)))
        hi = int(2.0 * P) + 1
        lp = math.log(P)
        pen = [0.0] * (hi + 2)
        for d in range(lo, hi + 1):
            x = math.log(d) - lp
            pen[d] = DP_TIGHT * x * x
        score = [0.0] * n
        back = [-1] * n
        for i in range(n):
            best, where = 0.0, -1
            jmax = min(hi, i)
            for d in range(lo, jmax + 1):
                s = score[i - d] - pen[d]
                if s > best:
                    best, where = s, i - d
            score[i] = values[i] + best
            back[i] = where
        start = max(0, n - int(math.ceil(P)) - 1)
        last = max(range(start, fresh), key=score.__getitem__)
        path = []
        while last >= 0:
            path.append(last)
            last = back[last]
        path.reverse()
        tail = path[-8:]
        q = sum(min(1.0, o[t] / STRONG) for t in tail) / len(tail)
        self.conf += (q - self.conf) * 0.4
        beat = first + path[-1] - HIT_LAG       # l'ultimo battito: quando e' iniziato
        want = beat + P * math.ceil((self.k - beat) / P)
        if want < self.k:
            want += P
        if -0.3 * P < want - self.last_fire < 0.5 * P:
            want += P                          # e' il battito uscito poco fa, non uno nuovo
        if nb is None or abs(want - nb) > 0.25 * P:
            self.next_beat = want               # fase nuova (o persa)
        else:
            self.next_beat = nb + (want - nb) * 0.5

    def _bar(self, s):
        """Il primo tempo della battuta e' il battito che di solito e' il piu' forte."""
        hist = self.beat_hist
        if len(hist) < 8:
            return
        tot = [0.0] * 4
        cnt = [0] * 4
        for idx, w in hist:
            r = idx % 4
            tot[r] += w
            cnt[r] += 1
        means = [tot[r] / cnt[r] for r in range(4)]
        best = max(range(4), key=means.__getitem__)
        if best == self.bar_cand:
            self.bar_votes += 1
        else:
            self.bar_cand, self.bar_votes = best, 1
        if (self.bar_votes >= 3 and best != self.bar_off
                and means[best] >= 1.15 * means[self.bar_off]):
            self.bar_off = best

    def _emit(self, s):
        s = min(1.0, max(PREDICTED, s))
        self.beat_idx += 1
        self.last_fire = self.k
        self.beat_hist.append((self.beat_idx, s))
        self._bar(s)
        self.beat_pos = (self.beat_idx - self.bar_off) % 4
        return True, s

    def _track(self, fast):
        """Emette i battiti. fast = forza del colpo rapido di questo fotogramma. Col tempo
        riconosciuto il battito esce sul momento previsto (cosi' la luce non arriva in
        ritardo); senza, ogni colpo rapido e' un battito. Restituisce (c'e' un battito, la
        sua forza) oppure None."""
        target = self.conf * (0.45 + 0.55 * self.clar) if self.period else 0.0
        self.rhythm += (target - self.rhythm) * (0.18 if target > self.rhythm else 0.035)
        k, P = self.k, self.period
        if not P:
            if fast >= FAST_MIN and k - self.last_fire >= 2:
                return self._emit(fast / 1.2)
            return None
        nb = self.next_beat
        if nb is None:
            return None                       # fase da ricalcolare: ci pensa la prossima stima
        while nb < k:                         # mai battiti nel passato
            nb += P
        if nb >= k + 1 or self.conf < CONF_MIN:
            self.next_beat = nb
            return None
        self.next_beat = nb + P
        # quanto sara' forte questo battito non si sa ancora: si sa come sono di solito i
        # battiti nella sua posizione della battuta (la cassa sul primo tempo, il rullante
        # sul secondo...) e se un colpo rapido sta arrivando adesso
        pos = (self.beat_idx + 1 - self.bar_off) % 4
        self.pending.append((self.k + 2, pos))
        return self._emit(0.4 + 0.6 * (0.7 * self.pos_s[pos] + 0.3 * min(1.0, fast)))

    # ------------------------------------------------------------------- frame
    def process(self, samples):
        """samples: sequenza di interi s16 (hop campioni). Restituisce Features."""
        now = time.monotonic()
        if self._wall is not None and now - self._wall > self.gap_s:
            self.reset_phase()       # fotogrammi saltati: l'audio e' saltato
        self._wall = now
        self.k += 1
        self.t = self.k * self.hop / float(self.sr)
        if not samples:
            return self.fx
        norm = [s / 32768.0 for s in samples]
        fx = self.fx

        # i bassi vengono dal percorso rapido (sull'ultimo hop): 40 ms di ritardo invece
        # di 93 ms, cosi' la cassa si vede subito
        self._fast(norm)
        e_bh = self.e_bh
        amps = self.amplitudes(norm)
        level_raw = math.sqrt(sum(v * v for v in norm) / len(norm))
        macro = {"level": max(level_raw, 2.0 * math.sqrt(sum(a * a for a in amps) / self.n)),
                 "bass": e_bh}
        for key in ("mid", "treble"):
            idx = self.bands_of[key]
            macro[key] = math.sqrt(sum(amps[k] * amps[k] for k in idx) / max(1, len(idx)))

        rms = macro["level"]
        self.mean_level = self.mean_level + (rms - self.mean_level) * self.mean_k
        if self.mean_level < FLOOR:
            self.mean_level = min(FLOOR, rms)
        ratio = rms / max(self.mean_level, FLOOR)
        fx.energy = min(1.0, 0.5 * ratio ** 1.6) * min(1.0, rms / (FLOOR * 2.5))
        self.peak["level"] = max(macro["level"], self.peak["level"] * PEAK_DECAY, FLOOR)
        for key in ("bass", "mid", "treble", "level"):
            ref = self.peak["level"]
            target = self._agc(self.peak, key, macro[key], ref if key != "level" else None)
            self.sm[key] = smooth(self.sm[key], target)
            setattr(fx, key, self.sm[key])

        num = den = 0.0
        for k in range(self.n):
            value = self._agc(self.peak_spec, k, amps[k], macro["level"])
            num += k * value
            den += value
            self.spec[k] = max(value, self.spec[k] * 0.88)
        fx.spec = list(self.spec)
        fx.centroid = (num / den) / (self.n - 1) if den > 1e-6 else fx.centroid

        # --- colpi ---
        o_b, o_h, o_f = self._onsets()
        flux = self._flux(amps, level_raw)
        self.fl_mean += (flux - self.fl_mean) * self.fl_k
        env = flux / (self.fl_mean + FLUX_EPS)
        if self.e_f < LOUD:          # troppo piano: rumore di fondo, non musica
            o_b = o_h = o_f = 0.0
            env = 0.0
            self.quiet += 1
            if self.quiet == self.quiet_max:
                self.reset_phase()
        else:
            self.quiet = 0
        self.env.append(env)
        while self.pending and self.pending[0][0] <= self.k:      # quanto e' stato forte il battito di prima
            _, pos = self.pending.popleft()
            v = min(1.0, max(self.env) / 3.0)
            self.pos_s[pos] += (v - self.pos_s[pos]) * 0.5

        self.recent.append(env)
        self.odf.append(env if env > ODF_MIN else 0.0)
        self.hits.append(False)
        if len(self.env) == 3 and self.env[1] >= self.env[0] and self.env[1] >= self.env[2]:
            # il picco del fotogramma precedente: il colpo e' iniziato un poco prima
            med = sorted(self.recent)[len(self.recent) // 2]
            if self.env[1] >= min(HIT_MAX, HIT_MIN + HIT_K * med):
                self.hits[-2] = True          # il picco sta nel fotogramma appena passato
        if self.k % self.tempo_every == 0 and len(self.odf) >= self.tempo_min:
            self._estimate()
        fired = self._track(max(o_b, o_h, 0.8 * o_f))
        fx.beat = fired is not None
        fx.beat_strength = fired[1] if fired else 0.0
        fx.beat_pos = self.beat_pos
        fx.period = self.period / self.fps if self.period else 0.0
        fx.bpm = self.fps * 60.0 / self.period if self.period else 0.0
        fx.rhythm = self.rhythm
        fx.onset = min(1.0, max(o_b, o_h, o_f) / FLUX_CAP)
        fx.kick, fx.snare = min(1.0, o_b / FLUX_CAP), min(1.0, o_h / FLUX_CAP)
        fx.t = self.t
        return fx


def synth(duration, freq, sr=SR, amp=0.6, hop=None, noise=0.0, seed=3):
    """Genera hop di campioni s16 con un tono puro (per i test)."""
    hop = sr // 25 if hop is None else hop
    rng = random.Random(seed)
    frames = []
    n = int(duration * sr)
    buf = []
    for i in range(n):
        v = amp * math.sin(2 * math.pi * freq * i / sr)
        if noise:
            v += rng.uniform(-noise, noise)
        buf.append(int(max(-1.0, min(1.0, v)) * 32767))
        if len(buf) == hop:
            frames.append(buf)
            buf = []
    return frames
