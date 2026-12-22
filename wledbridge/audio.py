"""Sorgente audio: stream MP3 di Lyrion -> ffmpeg -> PCM 16 bit mono 22050 Hz.

Lezione di lms-cam-bridge: Lyrion serve stream.mp3 piu' veloce del tempo reale.
Qui la backpressure e' nel thread lettore: legge dal socket solo quando il
buffer e' sotto il target, cosi' ffmpeg (e dietro di lui Lyrion) si fermano da
soli e non si butta via nessun audio.
"""
import logging
import subprocess
import sys
import threading
import time
from array import array

from . import dsp

log = logging.getLogger("wled-bridge.audio")

SR = dsp.SR          # il campionamento lo decide l'analisi


class AudioStream:
    def __init__(self, url, sr=SR, target_s=0.12, max_s=1.5, ffmpeg="ffmpeg"):
        self.url = url
        self.sr = sr
        self.ffmpeg = ffmpeg
        self.target_bytes = int(sr * target_s) * 2
        self.max_bytes = int(sr * max_s) * 2
        self.proc = None
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.alive = False
        self.started_at = 0.0
        self.dropped = 0
        self.last_error = ""
        self.closing = False        # stop() chiesto: il thread lettore non logga l'errore di chiusura

    # ------------------------------------------------------------------- life
    def start(self):
        cmd = [self.ffmpeg, "-nostdin", "-loglevel", "error", "-i", self.url,
               "-vn", "-ac", "1", "-ar", str(self.sr), "-f", "s16le", "-"]
        log.info("avvio ffmpeg: %s", " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.closing = False
        self.alive = True
        self.started_at = time.monotonic()
        # i thread tengono il loro riferimento al processo: stop() azzera self.proc
        # mentre loro possono ancora leggerlo ( prima: 'NoneType' has no attribute 'stdout')
        proc = self.proc
        threading.Thread(target=self._reader, args=(proc,), name="audio-reader", daemon=True).start()
        threading.Thread(target=self._stderr, args=(proc,), name="audio-stderr", daemon=True).start()

    def stop(self):
        self.closing = True
        self.alive = False
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.terminate()
            p.wait(timeout=2)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        for pipe in (p.stdout, p.stderr):
            try:
                pipe.close()
            except Exception:
                pass
        with self.lock:
            self.buf = bytearray()

    @property
    def age(self):
        return time.monotonic() - self.started_at if self.proc is not None else 0.0

    # ---------------------------------------------------------------- threads
    def _stderr(self, proc=None):
        proc = proc if proc is not None else self.proc
        if proc is None:
            return
        try:
            for line in proc.stderr:
                self.last_error = line.decode("utf-8", "replace").strip()[:200]
                log.info("ffmpeg: %s", self.last_error)
        except Exception:
            pass

    def _reader(self, proc=None):
        proc = proc if proc is not None else self.proc
        if proc is None:
            return
        try:
            while True:
                with self.lock:
                    n = len(self.buf)
                if n >= self.target_bytes:
                    time.sleep(0.02)          # backpressure: non leggo finche' c'e' roba da suonare
                    continue
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                with self.lock:
                    self.buf.extend(chunk)
                    if len(self.buf) > self.max_bytes:
                        cut = len(self.buf) - self.target_bytes
                        cut -= cut % 2
                        del self.buf[:cut]
                        self.dropped += cut
        except Exception as e:
            # una stop() che chiude le pipe mentre si legge entra qui: non e' un problema
            log.debug("lettore stream: %s", e)
        finally:
            self.alive = False
            level = logging.DEBUG if self.closing else logging.INFO
            log.log(level, "stream terminato (%s)", self.last_error or "fine dati")

    # ------------------------------------------------------------------- read
    def buffered(self):
        with self.lock:
            return len(self.buf) / 2.0 / self.sr

    def read(self, n):
        """Preleva n campioni (int s16) oppure None se non ci sono ancora."""
        need = n * 2
        with self.lock:
            if len(self.buf) < need:
                return None
            data = bytes(self.buf[:need])
            del self.buf[:need]
        a = array("h")
        a.frombytes(data)
        if sys.byteorder == "big":
            a.byteswap()
        return a
