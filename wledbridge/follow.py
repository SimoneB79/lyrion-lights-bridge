"""Sorgente d'audio per la modalita' Segui.

Legge il file del brano direttamente da Lyrion (music/<id>/download, con Range) e lo suona
da una posizione scelta. Non passa dallo stream del player ne' dai gruppi di Lyrion: chi
ascolta non se ne accorge, e le partenze a meta' brano non dipendono dal plugin SqueezeDSP
(che sullo stream a musica avviata produce zero campioni).

L'orologio della posizione parte quando arriva il primo campione: posizione = partenza +
tempo trascorso, mai oltre l'audio disponibile. Fermare l'uscita per N ms (hold) ritarda le
luci senza perdere audio; saltare N ms (advance) le anticipa scartando audio. Guadagnare N ms in corsa (slew) le
anticipa di poco alla volta, senza fermate ne' salti: per un player la cui posizione
declarata non e' un orologio affidabile (CastBridge) e' l'unico modo di correggersi.
"""
import array
import logging
import subprocess
import sys
import threading
import time

log = logging.getLogger("wled-bridge.follow")

MAX_BUFFER_S = 12.0        # audio tenuto in memoria; oltre, ffmpeg aspetta sulla pipe
MAX_HOLD_MS = 5000.0
EARLY_FRACTION = 4         # un fotogramma in anticipo di meno di 1/4 di hop non si perde
SLEW_RATE = 1.10           # quando deve correggersi l'orologio corre al 10% in piu' o in meno (non si vede)
MAX_SLEW_MS = 3000.0       # al massimo corregge di tanto senza salti
END_EPSILON_S = 0.05       # a fine brano resta sempre un fondo di meno di un fotogramma (40 ms): non si vedra' mai


class FollowSource:
    def __init__(self, lms_url, sr=8000, ffmpeg="ffmpeg"):
        self.base = lms_url.rstrip("/")
        self.sr = int(sr)
        self.ffmpeg = ffmpeg
        self._lock = threading.Lock()
        self._proc = None
        self._gen = 0                # identificativo della sorgente: i thread vecchi si fermano
        self._buf = bytearray()      # campioni (2 byte ciascuno) non ancora mostrati
        self._buf_ms = 0.0           # posizione nel brano del primo campione nel buffer
        self._start_ms = 0.0         # orologio: posizione = _start_ms + (ora - _t0)
        self._t0 = None              # None finche' non arriva il primo campione
        self._running = False
        self._slew_ms = 0.0          # correzione in corso: da guadagnare (> 0) o da perdere (< 0)
        self._pending = None         # (brano, posizione) caricato e in pausa
        self.track = None            # brano caricato (id di Lyrion), None se nessuno
        self.failed = False          # il brano non si puo' leggere: non ci sono audio da Lyrion
        self._complete = False        # ffmpeg e' uscito senza errori: tutto l'audio del file e' stato consegnato

    # ------------------------------------------------------------------ esterno
    @property
    def engaged(self):
        """True mentre questa sorgente guida le luci (brano caricato, anche in pausa)."""
        return self.track is not None

    @property
    def playing(self):
        with self._lock:
            return self._running

    def position_ms(self):
        """Posizione mostrata dalle luci, in ms nel brano."""
        with self._lock:
            if self._proc is None and self._pending:
                return self._pending[1]      # caricato e in pausa: la posizione da cui partira'
            return self._pos_locked(time.monotonic())

    def buffered_s(self):
        with self._lock:
            return (len(self._buf) // 2) / float(self.sr)

    def audio_end_ms(self):
        """Posizione in cui finisce l'audio del file, in ms nel brano; None se non si sa (lettura
        in corso, fallita, o interrotta da un errore). E' la fine vera: la durata che Lyrion
        dichiara per un MP3 a bitrate variabile puo' essere sbagliata, e allora il player
        continua a contare oltre la fine dell'audio (20/12/2026: file finito a 262 s, durata
        dichiarata 332 s, player arrivato a 286 s)."""
        with self._lock:
            if self._complete:
                return self._buf_ms + (len(self._buf) // 2) * 1000.0 / self.sr
            return None

    @property
    def finished(self):
        """Tutto l'audio del file e' stato anche mostrato: da qui in avanti solo silenzio."""
        with self._lock:
            return self._complete and (len(self._buf) // 2) / float(self.sr) <= END_EPSILON_S

    def skip_rest(self):
        """Il player seguito e' gia' oltre la fine dell'audio: la coda che resta non si mostra,
        le luci restano ferme in fondo finche' non cambia brano."""
        with self._lock:
            if not self._complete:
                return
            end = self._buf_ms + (len(self._buf) // 2) * 1000.0 / self.sr
            self._buf = bytearray()
            self._buf_ms = self._start_ms = end
            self._t0 = None
            self._running = False
            self._slew_ms = 0.0

    def play(self, track_id, at_ms, start=True):
        """Carica il brano (id di Lyrion) alla posizione at_ms. Con start=False resta in pausa
        e la sorgente parte davvero alla ripresa."""
        self.stop()
        track = str(track_id)
        at = max(0.0, float(at_ms))
        with self._lock:
            self.track = track
            self._pending = (track, at)
            if start:
                self._start_locked(track, at)

    def pause(self):
        with self._lock:
            if self._running:
                self._start_ms = self._pos_locked(time.monotonic())
                self._running = False

    def resume(self):
        with self._lock:
            if self._running:
                return
            if self._proc is None:
                if self._pending:
                    self._start_locked(*self._pending)
                elif len(self._buf) >= 2:
                    # ffmpeg ha gia' consegnato tutto (fine del brano) e resta il buffer da suonare
                    self._t0 = time.monotonic()
                    self._running = True
                return
            self._t0 = time.monotonic()
            self._running = True

    def hold(self, ms):
        """Ritarda le luci di ms millisecondi: per un po' non escono fotogrammi."""
        with self._lock:
            if self._running and self._t0 is not None:
                self._t0 += min(float(ms), MAX_HOLD_MS) / 1000.0

    def advance(self, ms):
        """Anticipa le luci di ms millisecondi scartando altrettanto audio."""
        with self._lock:
            k = min(len(self._buf) // 2, int(float(ms) * self.sr / 1000.0))
            del self._buf[:k * 2]
            step = k * 1000.0 / self.sr
            self._buf_ms += step
            self._start_ms += step

    def slew(self, ms):
        """Corregge la posizione delle luci di ms millisecondi senza salti: positivo le
        anticipa (l'orologio corre al 10% in piu' veloce: mezzo secondo in cinque), negativo le
        ritarda (al 10% in meno: mezzo secondo in cinque e mezzo)."""
        with self._lock:
            if self._running and self._t0 is not None:
                self._start_ms, self._t0 = self._pos_locked(time.monotonic()), time.monotonic()
                self._slew_ms = max(-MAX_SLEW_MS, min(self._slew_ms + float(ms), MAX_SLEW_MS))

    def seek_pending(self, at):
        """Brano caricato e in attesa: sposta il punto da cui partira'."""
        with self._lock:
            if self._proc is None and self._pending:
                self._pending = (self._pending[0], max(0.0, float(at)))

    def stop(self):
        with self._lock:
            proc, self._proc = self._proc, None
            self._gen += 1
            self.track = None
            self._pending = None
            self._running = False
            self.failed = False
            self._complete = False
            self._buf = bytearray()
            self._buf_ms = self._start_ms = 0.0
            self._t0 = None
            self._slew_ms = 0.0
        if proc is not None:
            try:
                proc.kill()          # i thread che lo leggono trovano EOF e fanno il loro wait()
            except Exception:
                pass

    def read(self, n):
        """n campioni (hop) se l'orologio e' in moto, altrimenti None. Il fotogramma mostrato
        tra T e T + hop e' l'audio da T in avanti."""
        need = n * 2
        now = time.monotonic()
        with self._lock:
            if not self._running or self._t0 is None:
                return None
            due = self._pos_locked(now)
            off = (int(due * self.sr / 1000.0) - int(self._buf_ms * self.sr / 1000.0)) * 2
            if off < 0:
                # l'orologio e' rimasto indietro (hold, avvio): si aspetta. Se pero' lo e' per
                # poco - fotogramma arrivato qualche millisecondo in anticipo - l'hop non si
                # perde e si mostra l'audio che c'e'
                if -off > (n // EARLY_FRACTION) * 2:
                    return None
                off = 0
            if len(self._buf) - off < need:
                return None
            if off:
                del self._buf[:off]
                self._buf_ms += (off // 2) * 1000.0 / self.sr
            data = bytes(self._buf[:need])
            del self._buf[:need]
            self._buf_ms += n * 1000.0 / self.sr
        a = array.array("h")
        a.frombytes(data)
        if sys.byteorder == "big":
            a.byteswap()
        return a

    # ------------------------------------------------------------------ interno
    def _pos_locked(self, now):
        if not self._running or self._t0 is None:
            return self._start_ms
        if self._slew_ms != 0.0 and now > self._t0:
            # correzione a scivolo: finche' c'e' da correggere, il tempo trascorso vale il 10% in
            # piu' (le luci guadagnano) o l'equivalente in meno (le luci perdono), senza salti
            elapsed = (now - self._t0) * 1000.0
            if self._slew_ms > 0.0:
                extra = min(elapsed * (SLEW_RATE - 1.0), self._slew_ms)
            else:
                extra = -min(elapsed * (1.0 - 1.0 / SLEW_RATE), -self._slew_ms)
            self._start_ms += elapsed + extra       # il tempo normale, piu' o meno la quota corretta
            self._slew_ms -= extra
            self._t0 = now
        pos = self._start_ms + (now - self._t0) * 1000.0
        end = self._buf_ms + (len(self._buf) // 2) * 1000.0 / self.sr
        if pos > end:                 # l'orologio non va mai oltre l'audio disponibile
            pos = end
            self._start_ms, self._t0 = end, now
        return pos

    def _start_locked(self, track, at):
        url = "%s/music/%s/download" % (self.base, track)
        cmd = [self.ffmpeg, "-nostdin", "-loglevel", "error", "-ss", "%.3f" % (at / 1000.0),
               "-i", url, "-vn", "-ac", "1", "-ar", str(self.sr), "-f", "s16le", "-"]
        self._gen += 1
        gen = self._gen
        self.failed = False
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        except OSError as e:
            log.error("impossibile avviare ffmpeg: %s", e)
            self._proc, self._running, self.failed = None, False, True
            return
        self._proc = proc
        # da qui in poi la sorgente non e' piu' "caricata in attesa": quando ffmpeg avra'
        # consegnato tutto e sara' uscito (brano corto, o ultimi secondi di un brano), la
        # posizione dovrà continuare a essere quella vera e non il punto di partenza
        # (difetto fino alla v0.8.4: a fine brano la posizione si congelava sul punto di
        # caricamento e il bridge ricaricava ogni 2 s fino a "nessun audio")
        self._pending = None
        self._buf = bytearray()
        self._buf_ms = self._start_ms = at
        self._t0 = None
        self._slew_ms = 0.0
        self._running = True
        threading.Thread(target=self._reader, args=(proc, gen), name="follow-reader",
                         daemon=True).start()
        threading.Thread(target=self._errors, args=(proc, gen), name="follow-err",
                         daemon=True).start()

    def _reader(self, proc, gen):
        limit = int(MAX_BUFFER_S * self.sr * 2)
        got = 0
        try:
            while True:
                with self._lock:
                    if gen != self._gen:
                        return
                    full = len(self._buf) >= limit
                if full:
                    time.sleep(0.1)   # la sorgente corre avanti: ffmpeg aspetta sulla pipe
                    continue
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                got += len(chunk)
                with self._lock:
                    if gen != self._gen:
                        return
                    if self._t0 is None:
                        self._t0 = time.monotonic()
                    self._buf += chunk
        except Exception:
            pass
        finally:
            rc = proc.wait()
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except Exception:
                    pass
            with self._lock:
                if gen == self._gen:
                    self._proc = None
                    if got == 0:
                        log.info("brano %s: nessun audio da Lyrion (ffmpeg rc=%s)", self.track, rc)
                        self.failed = True
                        self._running = False
                    elif rc == 0:
                        self._complete = True       # finito bene: da qui la fine dell'audio e' quella vera

    def _errors(self, proc, gen):
        try:
            for line in proc.stderr:
                with self._lock:
                    current = gen == self._gen
                if current:
                    log.info("ffmpeg: %s", line.decode("utf-8", "replace").strip()[:200])
        except Exception:
            pass
