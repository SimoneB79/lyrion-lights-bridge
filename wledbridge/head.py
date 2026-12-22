"""Testa mobile: i 22 canali DMX calcolati dal bridge e spediti in UDP all'ESP32 dentro
la testa, che li scrive sul bus DMX512.

Pacchetto (6 + N byte):
  0-3  firma "HDM1"
  4    progressivo (0..255, poi ricomincia)
  5    quanti canali seguono (N)
  6..  valore dei canali 1..N
L'ESP32 senza pacchetti per piu' di un secondo spegne da solo dimmer, strobo, colori e laser.

Mappa dei 22 canali (verificata da Simone sulla testa il 13/12/2026; quella dei 17
comunicata l'8/12 era sbagliata):
   1 pan del corpo        2 rotazione satellite 1   3 rotazione satellite 2   4 niente, per ora
                         (2 e 3: 128-191 rotazione in un senso, la velocita' cresce; 192-255 nell'altro)
   5 luci colorate di entrambi i satelliti on/off      6 strobo luci satellite 1
   7-10 rosso, verde, blu, bianco satellite 1 (intensita')   11 laser rosso satellite 1 (intermittenza)
  12 strobo dorato satellite 1   13 strobo luci satellite 2   14-16 rosso, verde, blu satellite 2
  17 reset (255 per qualche secondo)   18 laser verde satellite 2   19 strobo dorato satellite 2
  20 programma: movimenti e scambio colori (accende anche il rosso del satellite 2)
  21 programma: rotazione combinata e luci preimpostate      22 da capire

Profili (quello che fa la testa a ritmo):
  Auto    sceglie da solo: Party quando il brano va a tempo, Mood altrimenti (con isteresi)
  Party   a tempo: un accento su ogni battito (lampo bianco, laser, colore nuovo); strobo bianco
          sulla cassa e dorato sul rullante (se il colpo non c'e': bianco sui battiti pari e dorato
          sui dispari), mai piu' di tre lampi al secondo; ogni quattro accenti i satelliti invertono
          il giro, ogni due il corpo cambia lato
  Ritmo   sobrio: colore nuovo e strobo dorato all'inizio della battuta, laser su ogni battito e dai colpi
          solo se sono forti; i colpi fra un battito e l'altro hanno lo strobo se sotto i tre lampi
          al secondo (a finestra: una coppia di colpi ravvicinati passa)
  Con il silenzio (livello sotto dsp.LOUD per mezzo secondo) la testa si spegne e sta ferma.          laser e strobo solo sui colpi piu' forti
  Mood    brani lenti: colore che segue il timbro, satelliti lenti, niente strobo ne' laser
  Laser   luci basse e laser rosso in primo piano: un battito acceso e uno no, fisso nelle frasi forti
  Spenta, Manuale (i cursori di Home Assistant)

Sicurezza: il canale 17 esce a 255 solo dal pulsante Reset, con la testa accesa. Strobi (6 e 13),
strobo dorato (12 e 19) e laser (11 rosso, 18 verde) escono solo dai profili che li usano, per lampi
brevi. I canali 4, 20, 21 (i programmi preimpostati) e 22 escono sempre a zero. Non c'e' un dimmer: la luce e'
l'intensita' dei singoli colori. Il pan si muove nella parte centrale dell'escursione, lontano
dai fine corsa.
"""
import colorsys
import math
import socket

from . import dsp

MAGIC = b"HDM1"
DEFAULT_PORT = 21326
CHANNELS = 22                      # la testa ha 22 canali (mappa verificata il 13/12/2026)
PAN, SAT1_SPIN, SAT2_SPIN = 1, 2, 3                         # 4: niente, per ora
LIGHTS_ON, SAT1_STROBE = 5, 6                          # il 5 accende le luci colorate di entrambi i satelliti
SAT1_R, SAT1_G, SAT1_B, SAT1_W, SAT1_LASER = range(7, 12)
GOLD, SAT2_STROBE, SAT2_R, SAT2_G, SAT2_B, RESET = range(12, 18)     # il satellite 2: rosso, verde, blu, senza bianco
SAT2_LASER, SAT2_GOLD, MACRO_COLOR, MACRO_SHOW, CH22 = 18, 19, 20, 21, 22   # il 22: da capire
# canali che nei profili escono sempre a zero: il 4, i programmi preimpostati (20, 21), il 22 e il reset
NEVER_IN_PROFILES = (4, MACRO_COLOR, MACRO_SHOW, CH22, RESET)
PROFILE_NAMES = ["Auto", "Spenta", "Party", "Ritmo", "Strong", "Mood", "Laser", "Manuale"]
# quali effetti ogni profilo puo' accendere (gli altri restano sempre a zero)
_PROFILE_FX = {"Party": ("strobe", "gold", "laser"), "Ritmo": ("strobe", "gold", "laser"),
               "Strong": ("strobe", "gold", "laser"), "Mood": (), "Laser": ("laser",)}
# Strong (richiesta di Simone, 20/12/2026): strobo dorato che marca battiti e colpi, anche nelle
# rullate, con laser e luci. E' l'unico profilo SENZA il limite dei tre lampi al secondo: scelta
# esplicita di Simone, che conosce il rischio per chi e' fotosensibile (oltre i tre lampi al
# secondo cresce). Sopra i tre lampi al secondo non si esce negli altri profili.
STRONG_HIT_S = 0.18             # raffica dorata su ogni battito e su ogni colpo (e bianco sulla cassa)
STRONG_ROLL_S = 0.30            # rullata: lo strobo dorato resta acceso tanto, e si rinnova finche' dura
STRONG_ROLL_MIN = 0.4           # rullante almeno cosi' forte...
STRONG_ROLL_FRAMES = 5          # ...in almeno tre degli ultimi cinque fotogrammi: e' una rullata
STRONG_ROLL_NEED = 3            # (il bridge va a 25 fotogrammi al secondo: non segue un colpo alla volta)

_PALETTE = (0.0, 0.10, 0.33, 0.50, 0.60, 0.83)      # rosso, ambra, verde, ciano, blu, magenta
_PAN_LO, _PAN_HI = 51, 204                           # 20%-80% dell'escursione


def _rgb(hue):
    r, g, b = colorsys.hsv_to_rgb(hue % 1.0, 1.0, 1.0)
    return r * 255.0, g * 255.0, b * 255.0


def _hue_of(fx):
    """Colore dal timbro: caldo sui bassi, freddo sugli acuti."""
    return 0.02 + 0.62 * max(0.0, min(1.0, fx.centroid))


def _circular(phases):
    """Fase media e concentrazione dei colpi rispetto alla griglia, a mezzo battito di
    risoluzione: un colpo sul battere e uno in levare contano come allineati (ottavi)."""
    c = s = 0.0
    for p in phases:
        a = 4.0 * math.pi * p
        c += math.cos(a)
        s += math.sin(a)
    c /= len(phases)
    s /= len(phases)
    mu = math.atan2(s, c) / (4.0 * math.pi)     # fra -0.25 e +0.25 battito
    if -0.05 < mu <= 0.0:
        mu = 0.0          # colpo un attimo prima del battito (spesso solo arrotondamento): sta sul battito
    elif mu <= -0.05:
        mu += 0.5         # colpo poco prima del battito prossimo: si sposta li'
    return math.hypot(c, s), mu


class Head:
    """Da Features ai canali DMX (byte, uno per canale)."""

    def __init__(self, channels=CHANNELS):
        self.n = int(channels)
        self.profile = "Auto"
        self.manual = (1, 0)                 # (canale, valore) per il profilo Manuale
        self.manual_channels = [0] * self.n    # i cursori di HA, un valore per canale (1..16)
        self.reset_left = 0.0                   # secondi di reset (canale 17) ancora da mandare
        self.last_frame = None              # gli ultimi canali mandate: il nero ne tiene la posizione
        self.reset()

    def reset(self):
        """Stato di partenza dei profili (all'avvio): tutto neutro, nessun effetto acceso."""
        self.pulse = self.flash = 0.0          # respiro sul battito e lampo bianco: svaniscono da soli
        self.strobe = self.gold = 0.0          # secondi di strobo (6 e 13) e di strobo dorato (12) da mandare
        self.laser = self.laser_hold = 0.0     # laser rosso (11): impulso che svanisce e secondi acceso fisso
        self.laser_gate = False
        self.strong_side = False                   # Strong: rosso un battito, verde il dopo
        self.snare_hist = []                    # Strong: il rullante degli ultimi fotogrammi (rullata)
        self.hue_i = 0
        self.hue = _PALETTE[0]
        self.spin1_dir, self.spin2_dir = 1, -1
        self.pan_phase, self.pan_dir = 0.0, 1
        self.bars = 0
        self.flip_at = 0.0
        self.accents = 0                      # accenti usciti (battiti o colpi)
        self.last_accent = self.last_strobe = -10.0
        self.last_flash = -10.0                # ultimo lampo delle luci
        self.strobe_times, self.flash_times = [], []   # lampi nell'ultimo secondo: mai piu' di tre, a finestra
        self.accent_beat = -10.0              # l'ultimo battito della griglia gia' accentato
        self.last_beat_t = -10.0              # quando e' uscito l'ultimo battito della griglia
        self.beat_index, self.beat_period = 0, 0.5
        self.phases = []                      # fase degli ultimi colpi forti rispetto alla griglia
        self.on_grid, self.mu = None, 0.0     # None: non lo sa ancora; True: accenti sulla griglia
        self.prev_hit = False
        self.pan_side = 1
        self.beat_hit = None                    # che colpo c'e' stato sull'ultimo battito della griglia
        self.quiet_t, self.quiet = 10.0, True   # finche' non sente suono la testa sta ferma e spenta
        self.last = "Mood"                     # il profilo scelto da Auto
        self.reset_left = 0.0

    def blackout(self):
        """Nero senza muovere la testa: restano pan, rotazioni e accensione (i canali 1..5)."""
        c = bytearray(self.last_frame) if self.last_frame else bytearray(self.n)
        for ch in range(SAT1_STROBE, self.n + 1):
            c[ch - 1] = 0
        return bytes(c)

    @staticmethod
    def _spin(speed, direction):
        """Valore del canale di rotazione: 128-191 un senso, 192-255 l'altro; la velocita' cresce."""
        speed = max(0.0, min(1.0, speed))
        return (128 if direction > 0 else 192) + 63 * speed

    def _room_for_extra(self, fx):
        """C'e' spazio per accennare un colpo in piu' senza sovrapporlo a un accento? Sulla griglia
        si conosce anche quando esce l'accento prossimo."""
        if fx.t - self.last_accent < 0.15:
            return False
        if self.on_grid and self.beat_period:
            to_next = self.last_beat_t + self.beat_period + self.mu * self.beat_period - fx.t
            return to_next >= 0.15
        return True

    def _room_for_offbeat_strobe(self, fx):
        """Uno strobo in piu' fra due accenti senza superare i tre lampi al secondo e senza
        togliere lo strobo al battito prossimo (sulla griglia se ne conosce l'istante)."""
        if fx.t - self.last_accent < 0.08:
            return False
        if self.on_grid and self.beat_period:
            to_next = self.last_beat_t + self.beat_period + self.mu * self.beat_period - fx.t
            return to_next >= 0.12
        return True

    def _drift(self, fx, dt, rate):
        """Il colore cammina piano verso quello del timbro (caldo sui bassi, freddo sugli acuti)."""
        target = _hue_of(fx)
        self.hue = (self.hue + dt * rate * ((target - self.hue + 0.5) % 1.0 - 0.5)) % 1.0

    def _follow(self, fx, dt, name):
        """Aggiorna lo stato del profilo sul ritmo: accenti, lampi, colore, giri, laser.

        Gli accenti stanno sui colpi veri. Se i colpi cadono sui battiti della griglia (lo si
        misura dalle fasi degli ultimi dodici colpi) c'e' un accento su ogni battito; se non
        ci cadono si parte da ogni colpo forte. Cosi' la testa non suona in controtempo."""
        period = fx.period if 0.2 < fx.period < 2.0 else 0.0
        energy = max(0.0, min(1.0, fx.energy))
        # silenzio (o solo rumore di fondo) per mezzo secondo: la testa tace, non insegue il rumore
        self.quiet_t = self.quiet_t + dt if fx.level < dsp.LOUD else 0.0
        self.quiet = self.quiet_t >= 0.5
        if self.quiet:
            return
        self.strobe = max(0.0, self.strobe - dt)
        self.gold = max(0.0, self.gold - dt)
        self.laser_hold = max(0.0, self.laser_hold - dt)
        self.pulse *= math.exp(-dt / 0.09)
        self.flash *= math.exp(-dt / 0.07)
        self.laser *= math.exp(-dt / 0.10)
        cycle = {"Ritmo": 16.0, "Mood": 32.0}.get(name, 24.0)     # battiti per giro del pan (Party fa i passi)
        self.pan_phase = (self.pan_phase + dt * self.pan_dir * 6.283 / (cycle * (period or 0.5))) % 6.283
        if fx.beat and period:
            self.last_beat_t = fx.t
            self.beat_index = fx.beat_pos or 0
            self.beat_period = period
            self.beat_hit = ("kick" if fx.kick >= 0.5 else "snare" if fx.snare >= 0.5
                             else "colpo" if fx.onset >= 0.5 else None)

        def fire(seconds, golden):
            # mai piu' di tre lampi di strobo in un secondo, a finestra scorrevole: una coppia di
            # colpi ravvicinati («tum tum») passa, una raffica no. Un colpo a meno di 80 ms dal
            # precedente e' lo stesso colpo.
            if fx.t - self.last_strobe < 0.08:
                return False
            self.strobe_times = [t for t in self.strobe_times if fx.t - t < 1.0]
            if len(self.strobe_times) >= 3:
                return False
            self.strobe_times.append(fx.t)
            self.last_strobe = fx.t
            if golden:
                self.gold = max(self.gold, seconds)
            else:
                self.strobe = max(self.strobe, seconds)
            return True

        if name == "Mood":
            self._drift(fx, dt, 0.05)
            if fx.beat and fx.onset > 0.5:
                self.pulse = max(self.pulse, 0.3 * fx.onset)   # solo un respiro sui colpi
            if fx.t >= self.flip_at:                    # ogni dodici secondi i satelliti cambiano verso
                self.spin1_dir, self.spin2_dir = -self.spin1_dir, -self.spin2_dir
                self.flip_at = fx.t + 12.0
            return
        if name == "Laser":
            self._drift(fx, dt, 0.12)

        # 1) i colpi forti stanno sulla griglia? Fase di ogni colpo rispetto all'ultimo battito
        if period and (fx.onset >= 0.5 or fx.kick >= 0.5 or fx.snare >= 0.5):
            age = fx.t - self.last_beat_t
            if 0.0 <= age <= period:
                self.phases.append((age / period) % 1.0)
        if len(self.phases) >= 12:
            r, mu = _circular(self.phases)
            if r >= 0.6:
                if self.on_grid is not True and self.last_accent >= self.last_beat_t - 1e-6:
                    self.accent_beat = self.last_beat_t    # il battito in corso l'ha gia' segnato il modo a colpi
                self.on_grid, self.mu = True, mu
            elif r < 0.45:
                self.on_grid = False
            self.phases = []
        # 2) da dove esce l'accento: dalla griglia (spostato di mu) oppure dal colpo
        accent = None
        hit = fx.onset >= 0.5
        if self.on_grid and period and fx.t - self.last_beat_t < 1.5 * period:
            if self.last_beat_t > self.accent_beat and fx.t >= self.last_beat_t + self.mu * self.beat_period:
                self.accent_beat = self.last_beat_t
                accent = "battito"
        elif hit and not self.prev_hit and fx.t - self.last_accent >= 0.22:
            accent = "colpo"
        self.prev_hit = hit
        if name == "Ritmo" and accent == "colpo" and fx.kick < 0.6 and fx.snare < 0.6:
            accent = None                          # nel profilo sobrio contano solo i colpi forti
        if accent:
            self.accents += 1
            self.last_accent = fx.t
            grid = accent == "battito"
            bar = (self.beat_index == 0) if grid else (self.accents % 4 == 1)   # il primo accento apre una battuta
            hit = bool(self.beat_hit) if grid else True       # sulla griglia: solo se c'e' un colpo vero
            if not hit and (fx.onset >= 0.5 or fx.kick >= 0.5 or fx.snare >= 0.5):
                hit = True                                       # il colpo e' arrivato sul fotogramma dell'accento
            # ogni colpo vero ha lo strobo bianco pieno, il dorato solo a inizio battuta: il bridge
            # non distingue bene cassa e rullante, e colori diversi colpo per colpo sembrano casuale
            self.flash_times = [t for t in self.flash_times if fx.t - t < 1.0]
            lit = len(self.flash_times) < 3         # lampi di luce (respiro e lampo bianco): tre al secondo
            if lit:
                self.flash_times.append(fx.t)
                self.last_flash = fx.t
                self.pulse = max(self.pulse, 1.0 if name == "Party" else 0.9)
            self.laser = 1.0
            if name == "Party":
                self.hue_i = (self.hue_i + 1) % len(_PALETTE)
                self.hue = _PALETTE[self.hue_i]   # colore nuovo a ogni accento
                if lit:
                    self.flash = max(self.flash, 0.9 if bar else 0.7)
                if bar:                           # ogni quattro accenti i satelliti invertono il giro
                    self.spin1_dir, self.spin2_dir = -self.spin1_dir, -self.spin2_dir
                    if energy >= 0.85:
                        self.laser_hold = 4.0 * (period or 0.5)   # frase forte: laser acceso per la battuta
                if self.accents > 1 and self.accents % 2 == 1:
                    self.pan_side = -self.pan_side             # il corpo cambia lato ogni due accenti
                if hit and fire(0.2, False) and bar:          # colpo vero: strobo pieno; a inizio battuta
                    self.gold = max(self.gold, 0.3)             # anche il dorato, ma solo se il lampo e' stato ammesso
            elif name == "Ritmo":
                if lit:
                    self.flash = max(self.flash, 0.5)
                if bar:
                    self.hue_i = (self.hue_i + 1) % len(_PALETTE)
                    self.hue = _PALETTE[self.hue_i]             # un colore per battuta
                    self.bars += 1
                    if self.bars % 4 == 0:
                        self.spin1_dir = self.spin2_dir = -self.spin1_dir
                    pass
                if (hit or bar) and fire(0.12, False) and bar:  # bianco su ogni battito con un colpo; a inizio
                    self.gold = max(self.gold, 0.3)              # battuta anche il dorato (se il lampo e' ammesso)
            elif name == "Strong":
                # senza freni: dorato su ogni accento a prescindere da quanti lampi sono gia' usciti
                self.pulse = max(self.pulse, 1.0)
                self.flash = max(self.flash, 0.5 if bar else 0.35)
                self.gold = max(self.gold, STRONG_HIT_S)
                if fx.kick >= 0.5 or bar:                     # bianco sulla cassa e a inizio battuta
                    self.strobe = max(self.strobe, STRONG_HIT_S)
                self.strong_side = not self.strong_side      # laser rosso un battito, verde il dopo
                if bar:
                    self.hue_i = (self.hue_i + 1) % len(_PALETTE)
                    self.hue = _PALETTE[self.hue_i]
                    self.spin1_dir, self.spin2_dir = -self.spin1_dir, -self.spin2_dir
                    self.bars += 1
                    if energy >= 0.85:
                        self.laser_hold = 4.0 * (period or 0.5)   # frase forte: tutti e due i laser
                if self.accents % 2 == 1:
                    self.pan_side = -self.pan_side
            else:                                               # Laser
                self.laser_gate = not self.laser_gate          # un accento acceso e uno no
                if not self.laser_gate and energy < 0.75:
                    self.laser = 0.0
                if bar and energy >= 0.75:
                    self.laser_hold = 4.0 * (period or 0.5)
        elif name == "Strong" and not fx.beat:
            # colpo fra un battito e l'altro: anche qui dorato, senza chiedersi quanti lampi sono usciti
            hit = fx.onset >= 0.5 or fx.kick >= 0.5 or fx.snare >= 0.5
            if hit:
                self.gold = max(self.gold, STRONG_HIT_S)
                if fx.kick >= 0.5:
                    self.strobe = max(self.strobe, STRONG_HIT_S)
                self.pulse = max(self.pulse, 0.8)
                self.laser = 1.0
        elif name in ("Party", "Ritmo") and not fx.beat:
            # colpo fra un battito e l'altro (rullante in sincope, cassa sincopata, riempimenti):
            # lo strobo lo accende anche lui, se resta spazio sotto i tre lampi al secondo e non si
            # ruba quello del battito che viene; altrimenti solo un piccolo rialzo di luce
            hit = fx.onset >= 0.5 or fx.kick >= 0.5 or fx.snare >= 0.5
            if hit and self._room_for_offbeat_strobe(fx):
                self.laser = max(self.laser, 0.8)
                fire(0.2, False)                        # colpo in mezzo ai battiti: strobo pieno anche lui
            elif hit and self._room_for_extra(fx):
                self.pulse = max(self.pulse, 0.35)
        if name == "Strong":
            # rullata: il rullante resta forte per fotogrammi di fila; lo strobo dorato resta acceso
            # per tutta la rullata (non si possono seguire i colpi uno a uno) e i laser stanno con lui
            self.snare_hist.append(fx.snare >= STRONG_ROLL_MIN)
            self.snare_hist = self.snare_hist[-STRONG_ROLL_FRAMES:]
            if sum(self.snare_hist) >= STRONG_ROLL_NEED:
                self.gold = max(self.gold, STRONG_ROLL_S)
                self.laser_hold = max(self.laser_hold, STRONG_ROLL_S)
        if fx.t - self.last_accent > 2.0:
            # nessun accento da un po' (intro, passaggio senza ritmo)
            if name == "Laser":
                if fx.onset > 0.45:
                    self.laser = 1.0                # il laser segue i colpi
            else:
                self._drift(fx, dt, 0.25)          # il colore segue il timbro
                if fx.onset > 0.5:
                    self.pulse = max(self.pulse, 0.5 + 0.5 * fx.onset)
                    if name == "Party":
                        self.hue_i = (self.hue_i + 1) % len(_PALETTE)
                        self.hue = _PALETTE[self.hue_i]

    def set_manual(self, values):
        """I cursori di Home Assistant, un valore per canale (tutti tranne il 17: e' il reset)."""
        self.manual_channels = [0] * self.n
        for i, v in enumerate(values[:self.n]):
            if i + 1 != RESET:               # il 17 non si tocca: e' il reset
                self.manual_channels[i] = max(0, min(255, int(v)))

    def start_reset(self, seconds=5.0):
        """Reset della testa (canale 17 a 255): vale per i prossimi `seconds` di fotogrammi."""
        self.reset_left = float(seconds)
        self.last_frame = bytes(self.n)       # dopo il reset la testa sta in posizione di riposo

    def render(self, fx, dt):
        """Canali per questo fotogramma. fx.t e' il tempo del brano, dt i secondi dal precedente."""
        c = bytearray(self.n)
        name = self.profile
        if name == "Auto":                   # sceglie da solo, con isteresi: non saltella nei passaggi dubbi
            if fx.rhythm >= dsp.RHYTHM_ON:
                self.last = "Party"           # il brano va a tempo
            elif fx.rhythm <= dsp.RHYTHM_OFF:
                self.last = "Mood"
            name = self.last
        if name not in PROFILE_NAMES:
            name = "Spenta"                # profilo non conosciuto: spenta
        if self.reset_left > 1e-6 and self.n >= RESET:
            self.reset_left -= dt           # il reset vale con ogni profilo (se la testa e' accesa)
            c[RESET - 1] = 255
            return bytes(c)                 # tutti gli altri canali a zero
        if name == "Spenta":
            return self.blackout()          # luce spenta, ma la testa resta dov'e'
        if name == "Manuale":
            c[:] = bytes(self.manual_channels)      # i cursori: piu' canali insieme
            ch, value = self.manual                 # la coppia Canale/Valore, sopra i cursori
            if value and 1 <= ch <= self.n and ch != RESET:   # a zero la coppia non copre i cursori
                c[int(ch) - 1] = max(0, min(255, int(value)))
            return bytes(c)
        if self.n < CHANNELS:
            return bytes(c)                 # meno di 22 canali: i profili non si rischiano
        self._follow(fx, dt, name)
        if self.quiet:
            c = bytearray(self.blackout())       # silenzio: luci spente, testa ferma dov'e'
            c[SAT1_SPIN - 1] = c[SAT2_SPIN - 1] = 128     # satelliti alla rotazione piu' lenta
            self.last_frame = bytes(c)
            return bytes(c)
        level = max(0.0, min(1.0, fx.level))
        energy = max(0.0, min(1.0, fx.energy))
        if name == "Party":
            v = 0.25 + 0.45 * level + 0.6 * self.pulse
            speed = 0.45 + 0.55 * energy    # i satelliti corrono quanto piu' il brano tira
        elif name == "Ritmo":
            v = 0.2 + 0.4 * level + 0.4 * self.pulse
            speed = 0.3 + 0.2 * energy
        elif name == "Laser":
            v = 0.1 + 0.25 * level + 0.2 * self.pulse
            speed = 0.2
        elif name == "Strong":
            v = 0.3 + 0.5 * level + 0.6 * self.pulse
            speed = 0.6 + 0.4 * energy     # i satelliti corrono
        else:                               # Mood
            v = 0.15 + 0.6 * level
            speed = 0.08
        v = max(0.0, min(1.0, v))
        r, g, b = _rgb(self.hue)
        k = min(1.0, self.flash)            # il lampo porta verso il bianco
        fx_on = _PROFILE_FX[name]           # quali effetti questo profilo puo' accendere
        laser = max(self.laser, 1.0 if self.laser_hold > 0.0 else 0.0)

        def put(ch, value):
            c[ch - 1] = max(0, min(255, int(value)))

        mid = (_PAN_LO + _PAN_HI) // 2
        span = (_PAN_HI - _PAN_LO) // 2
        if name in ("Party", "Strong"):
            put(PAN, mid + 30 * self.pan_side)    # il corpo fa passi piccoli a sinistra e a destra, a tempo
        else:
            put(PAN, mid + span * math.sin(self.pan_phase))
        put(SAT1_SPIN, self._spin(speed, self.spin1_dir))
        put(SAT2_SPIN, self._spin(speed, self.spin2_dir))
        put(LIGHTS_ON, 255)                     # luci colorate dei due satelliti: accese
        strobe = 255 if self.strobe > 0.0 and "strobe" in fx_on else 0
        put(SAT1_STROBE, strobe)                # i due strobi insieme, per lampi brevi
        put(SAT2_STROBE, strobe)
        gold = 255 if self.gold > 0.0 and "gold" in fx_on else 0
        put(GOLD, gold)                          # strobo dorato: un lampo su tutti e due i satelliti
        put(SAT2_GOLD, gold)
        beam = 255 * laser if "laser" in fx_on else 0
        both = name != "Strong" or self.laser_hold > 0.0
        put(SAT1_LASER, beam if both or not self.strong_side else 0)   # laser rosso sul satellite 1...
        put(SAT2_LASER, beam if both or self.strong_side else 0)       # ...e verde sul satellite 2; in Strong si alternano
        put(SAT1_R, v * r + 255 * k)            # satellite 1: colore pieno
        put(SAT1_G, v * g + 255 * k)
        put(SAT1_B, v * b + 255 * k)
        put(SAT2_R, v * r + 255 * k)            # satellite 2: rosso, verde e blu (il lampo bianco li accende tutti)
        put(SAT2_G, v * g + 255 * k)
        put(SAT2_B, v * b + 255 * k)
        for ch in NEVER_IN_PROFILES:             # il 4, i programmi preimpostati, il 22 e il reset: sempre a zero
            c[ch - 1] = 0
        self.last_frame = bytes(c)
        return self.last_frame


class HeadUdp:
    """Manda i canali all'ESP32 in UDP (senza connessione: se un pacchetto si perde, arriva il
    successivo 40 ms dopo)."""

    def __init__(self, host, port=DEFAULT_PORT):
        self.addr = (host, int(port))
        self.seq = 0
        self.sent = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def packet(self, channels):
        self.seq = (self.seq + 1) & 0xFF
        return MAGIC + bytes([self.seq, len(channels)]) + bytes(channels)

    def send(self, channels):
        self.sock.sendto(self.packet(channels), self.addr)
        self.sent += 1

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
