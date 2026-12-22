"""Player Squeezebox virtuale (slimproto): il bridge si presenta a Lyrion Music
Server come un player vero ("LED Fuoco") e riceve il proprio stream.

Perche' serve: in Lyrion "stream.mp3?player=<id>" e' il socket audio del player, uno
solo per player. La v0.1.x lo apriva al posto del player scelto e gli rubava l'audio
(diagnosi del 10/12/2026). Un player virtuale ha un socket tutto suo: con la sync di
Lyrion segue il player scelto, da solo suona quello che gli si manda.

Come e' fatto:
  sorgente   ffmpeg legge lo stream e scrive PCM nel buffer; quando il buffer e'
             pieno si ferma (backpressure) e non scarta niente.
  uscita     un orologio che avanza in tempo reale solo finche' c'e' audio. Il
             renderer chiede read(hop) e riceve i campioni che l'orologio ha
             raggiunto: la posizione dichiarata a Lyrion e' quella davvero riprodotta.

Protocollo (stesso comportamento di squeezelite, nella parte che Lyrion usa per la
sync: _CheckSync in /lms/Slim/Player/StreamingController.pm):
  HELO   deviceid 12, Model=squeezelite, AccuratePlayPoints=1
  STAT   jiffies = orologio del player (ms), elapsed_milliseconds = posizione riprodotta;
         Lyrion li confronta tra i player del gruppo ogni secondo e corregge con
         "strm a" (salta avanti) oppure "strm p" con intervallo (pausa di N ms).
  STMf/STMc all'arrivo di "strm s" | STMl buffer pronto | STMs inizio riproduzione
  STMt ogni secondo mentre suona | STMd sorgente finita | STMu buffer vuoto a fine brano
  STMp/STMr pausa e ripresa | "strm u" con jiffies = inizia a quell'istante | "strm t"
         = richiesta di orologio, si risponde con STMt riportando il suo timestamp.

Regola di sicurezza: il player virtuale non deve mai tenere in attesa un gruppo in
sync. Se lo stream non parte, dopo FAIL_OPEN_S si dichiara comunque pronto (STMl); a
fine brano manda sempre STMd; quando e' in sync non manda mai STMn ne' STMo (Lyrion
li applicherebbe a tutto il gruppo). Nel caso peggiore le luci stanno ferme e la
musica degli altri player non ne risente.
"""
import array
import logging
import socket
import struct
import subprocess
import sys
import threading
import time

from . import VERSION

log = logging.getLogger("wled-bridge.player")

STAT_FMT = ">4sBBBIIIIHIIIIHIIH"     # struct STAT_packet di squeezelite (53 byte)
HELO_FMT = ">BB6s16sHII2s"
DEVICE_ID = 12                      # squeezeplay: Lyrion lo tratta come SqueezePlay/squeezelite
BASE_CAPS = ("Model=squeezelite,AccuratePlayPoints=1,HasDigitalOut=1,Firmware=" + VERSION
             + ",ModelName=lms-wled-bridge,MaxSampleRate=384000")
CODECS = "aac,ogg,ops,ogf,flc,alc,wav,aif,pcm,mp3"

READY_MS = 200.0        # audio nel buffer per dichiararsi pronto
EARLY_FRACTION = 4         # un fotogramma in anticipo di meno di 1/4 di hop non si perde
FAIL_OPEN_S = 2.0       # oltre, pronto comunque: il gruppo non aspetta il player virtuale
TAIL_MS = 1000.0        # con meno audio in coda la sorgente conta come finita (STMd)
STALLED_S = 30.0        # stream aperto senza un byte per tanto: si chiude come finito
TICK_S = 0.05
STMT_EVERY_MS = 1000
MASK = 0xFFFFFFFF


def clock_ms():
    """Orologio del player (i jiffies di slimproto): ms monotoni modulo 2^32."""
    return int(time.monotonic() * 1000.0) & MASK


def since(now, then):
    """Millisecondi passati da then a now, con l'azzeramento modulo 2^32."""
    dt = (now - then) & MASK
    return 0 if dt >= 0x80000000 else dt


def reached(now, target):
    """True se now ha raggiunto target (l'azzeramento modulo 2^32 non conta)."""
    return ((now - target) & MASK) < 0x80000000


def remaining(target, now):
    """Millisecondi che mancano a target (0 se e' gia' passato)."""
    left = (target - now) & MASK
    return left if left < 0x80000000 else 0


def pack_msg(op, payload=b""):
    return op.encode("ascii") + struct.pack(">I", len(payload)) + payload


class VirtualPlayer:
    def __init__(self, host, port=3483, mac="02:00:00:0d:04:04", name="LED Fuoco", sr=8000,
                 buffer_s=20.0, delay_ms=0.0, ffmpeg="ffmpeg", on_event=None):
        self.host, self.port = host, int(port)
        self.mac = mac.lower()
        self.macb = bytes(int(x, 16) for x in self.mac.split(":"))
        self.name, self.sr, self.ffmpeg = name, int(sr), ffmpeg
        self.caps = BASE_CAPS + "," + CODECS
        self.capacity = int(float(buffer_s) * self.sr * 2)
        self.delay_ms = max(0.0, float(delay_ms))    # ritardo fisso dell'uscita (taratura)
        self.on_event = on_event or (lambda kind: None)
        self.synced = False          # messo dal bridge: in sync gli eventi che riavviano il gruppo sono vietati
        self.connected = False
        self._lock = threading.Condition()           # protegge tutto lo stato qui sotto
        self._send_lock = threading.Lock()
        self._sock = None
        self._thread = None
        self._want = False
        # stream corrente
        self._gen = 0                # identificativo dello stream: i thread vecchi si accorgono di essere fuori
        self._proc = None
        self._stream = False
        self.buf = bytearray()
        self.pos_s = 0               # campione (dall'inizio dello stream) del primo byte nel buffer
        self.rx_bytes = 0
        # orologio di riproduzione: posizione = run_pos + (ora - run_t) quando running
        self.running = False
        self.run_pos = 0.0
        self.run_t = 0
        self.out = "stopped"         # stopped | buffer | start_at | running | paused | pause_for
        self.autostart = 0
        self._need_cont = False
        self.start_at = 0
        self.pause_until = 0
        self.skip_ms = 0.0           # audio in arrivo ancora da scartare dopo "strm a"
        self._strm_t = 0.0
        self._last_rx = 0.0
        self._ready = self._stms = self._stmo = self._stmu = self._stmd = False
        self._decode_done = self._decode_ok = False
        self._last_stmt = 0

    # ------------------------------------------------------------- esterno
    @property
    def enabled(self):
        return self._want

    @property
    def playing(self):
        return self.running

    def buffered_s(self):
        with self._lock:
            return (len(self.buf) // 2) / float(self.sr)

    def elapsed_ms(self):
        with self._lock:
            return self._pos_locked(clock_ms())

    def start(self):
        """Si collega a Lyrion e resta collegato (con riconnessione automatica)."""
        self._want = True
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._net_loop, name="slimproto", daemon=True)
            self._thread.start()

    def stop(self):
        """Scollega il player: sparisce dall'elenco di Lyrion."""
        self._want = False
        self._drop(self._sock)
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)

    def read(self, n):
        """n campioni (hop) se l'orologio di riproduzione e' in moto, altrimenti None.

        Il fotogramma mostrato tra T e T + hop e' l'audio da T in avanti: le luci sono
        allineate all'orologio dichiarato a Lyrion (niente un hop di ritardo)."""
        need = n * 2
        now = clock_ms()
        with self._lock:
            if not self._stream or not self.running:
                return None
            due = self._pos_locked(now)
            start_s = int(due * self.sr / 1000.0)
            if start_s < self.pos_s - n // EARLY_FRACTION:
                return None                 # l'orologio e' rimasto indietro: si aspetta
            start_s = max(start_s, self.pos_s)      # in anticipo di poco: l'hop non si perde
            if len(self.buf) < need + (start_s - self.pos_s) * 2:
                return None
            off = (start_s - self.pos_s) * 2
            if off:
                del self.buf[:off]
            if len(self.buf) < need:
                return None
            data = bytes(self.buf[:need])
            del self.buf[:need]
            self.pos_s = start_s + n
            self._lock.notify_all()
        a = array.array("h")
        a.frombytes(data)
        if sys.byteorder == "big":
            a.byteswap()
        return a

    def stat(self, event, server_ts=0):
        """Manda un STAT: jiffies e posizione sono letti nello stesso istante."""
        with self._lock:
            now = clock_ms()
            elapsed = int(self._pos_locked(now))
            full = len(self.buf)
            rx = self.rx_bytes
            payload = struct.pack(STAT_FMT, event.encode("ascii"), 0, 0, 0, self.capacity, full,
                                  (rx >> 32) & MASK, rx & MASK, 0xFFFF, now,
                                  self.capacity, full, elapsed // 1000, 0, elapsed,
                                  server_ts & MASK, 0)
        self._send("STAT", payload)

    # ---------------------------------------------------------- connessione
    def _net_loop(self):
        backoff, first = 1.0, True
        while self._want:
            sock = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=5.0)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._sock = sock
                self._hello(sock, reconnect=not first)
                first = False
                self.connected = True
                backoff = 1.0
                log.info("player virtuale \"%s\" collegato a Lyrion (%s:%d, mac %s)",
                         self.name, self.host, self.port, self.mac)
                self._event("connected")
                self._read_loop(sock)
            except Exception as e:
                if self._want:
                    log.info("Lyrion (slimproto) scollegato: %s; riprovo tra %.0f s", e, backoff)
            finally:
                self._drop(sock)
            if not self._sleep(backoff):
                break
            backoff = min(backoff * 2, 10.0)

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while self._want and time.monotonic() < end:
            time.sleep(0.05)
        return self._want

    def _hello(self, sock, reconnect):
        payload = struct.pack(HELO_FMT, DEVICE_ID, 0, self.macb, b"\x00" * 16,
                              0x4000 if reconnect else 0, 0, 0, b"en") + self.caps.encode("ascii")
        sock.sendall(pack_msg("HELO", payload))
        sock.sendall(pack_msg("SETD", b"\x00" + self.name.encode("utf-8")))

    def _drop(self, sock):
        was = self.connected
        if sock is not None and self._sock is sock:
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self.connected = False
        self._close_stream()
        if was:
            log.info("player virtuale scollegato da Lyrion")
            self._event("disconnected")

    def _send(self, op, payload=b""):
        with self._send_lock:
            s = self._sock
            if s is None:
                return False
            try:
                s.sendall(pack_msg(op, payload))
                return True
            except OSError as e:
                log.debug("invio %s fallito: %s", op, e)
                return False

    def _event(self, kind):
        try:
            self.on_event(kind)
        except Exception as e:
            log.exception("on_event(%s): %s", kind, e)

    def _read_loop(self, sock):
        sock.settimeout(TICK_S)
        buf = b""
        while self._want and self._sock is sock:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                chunk = None
            except OSError as e:
                raise ConnectionError(str(e))
            if chunk == b"":
                raise ConnectionError("connessione chiusa da Lyrion")
            if chunk:
                buf += chunk
                buf = self._dispatch(buf)
            self._tick()

    def _dispatch(self, buf):
        while len(buf) >= 2:
            length = struct.unpack(">H", buf[:2])[0]        # include i 4 byte del comando
            if length < 4:
                raise ConnectionError("frame slimproto non valido")
            if len(buf) < 2 + length:
                break
            op = buf[2:6].decode("latin1").lower()
            payload = buf[6:2 + length]
            buf = buf[2 + length:]
            handler = getattr(self, "_on_" + op, None)
            if handler is not None:
                handler(payload)
            else:
                log.debug("comando slimproto ignorato: %s (%d byte)", op, len(payload))
        return buf

    # ------------------------------------------------------------ comandi
    def _on_setd(self, p):
        if len(p) == 1 and p[0] == 0:
            self._send("SETD", b"\x00" + self.name.encode("utf-8"))

    def _on_audg(self, p):
        pass                                            # il volume non cambia le luci

    def _on_cont(self, p):
        with self._lock:
            self._need_cont = False

    def _on_byec(self, p):
        raise ConnectionError("Lyrion ha chiesto la disconnessione (byec)")

    def _on_strm(self, p):
        if not p:
            return
        cmd = chr(p[0])
        value = struct.unpack(">I", p[14:18])[0] if len(p) >= 18 else 0
        log.debug("strm %c (%d byte, valore %d)", cmd, len(p), value)
        if cmd == "s":
            self._open(p)
        elif cmd == "q":
            self._close_stream()
            self.stat("STMf")
        elif cmd == "f":
            if self._close_stream():
                self.stat("STMf")
        elif cmd == "p":
            self._pause(value)
        elif cmd == "u":
            self._unpause(value)
        elif cmd == "a":
            self._skip(value)
        elif cmd == "t":
            self.stat("STMt", value)
        else:
            log.debug("strm %c non gestito", cmd)

    def _open(self, p):
        autostart, fmt = chr(p[1]), chr(p[2])
        url = self._stream_url(p)
        if self._close_stream():
            self.stat("STMf")                           # come squeezelite: chiuso il vecchio, poi si apre
        with self._lock:
            self._gen += 1
            gen = self._gen
            self.buf = bytearray()
            self.pos_s = 0
            self.rx_bytes = 0
            self.running = False
            self.run_pos, self.run_t = 0.0, clock_ms()
            self.out = "buffer"
            try:
                auto = int(autostart)
            except ValueError:
                auto = 1
            self._need_cont = auto >= 2
            self.autostart = max(0, auto - 2) if auto >= 2 else auto
            self.skip_ms = 0.0
            self._strm_t = self._last_rx = time.monotonic()
            self._ready = self._stms = self._stmo = self._stmu = self._stmd = False
            self._decode_done = self._decode_ok = False
            self._stream = True
        log.info("stream: %s (formato %s, autostart %s)", url, fmt, autostart)
        cmd = [self.ffmpeg, "-nostdin", "-loglevel", "error", "-i", url,
               "-vn", "-ac", "1", "-ar", str(self.sr), "-f", "s16le", "-"]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        except OSError as e:
            log.error("impossibile avviare ffmpeg: %s", e)
            self._decode_finished(gen, 127)
            self.stat("STMc")
            return
        with self._lock:
            self._proc = proc
        threading.Thread(target=self._pump, args=(proc, gen), name="player-pump", daemon=True).start()
        threading.Thread(target=self._errors, args=(proc, gen), name="player-err", daemon=True).start()
        self.stat("STMc")

    def _stream_url(self, p):
        req = p[24:].split(b"\x00")[0].decode("latin1").strip() if len(p) > 24 else ""
        if req and not req.lower().startswith("get "):
            return req                                 # URL diretto (sorgenti remote)
        port = struct.unpack(">H", p[18:20])[0] if len(p) >= 20 else 0
        ip = socket.inet_ntoa(p[20:24]) if len(p) >= 24 else "0.0.0.0"
        if ip in ("0.0.0.0", "127.0.0.1"):
            ip = self.host
        path = req.split()[1] if req else "/stream.mp3?player=" + self.mac
        return "http://%s:%d%s" % (ip, port or 80, path)

    def _pause(self, interval):
        with self._lock:
            self._freeze_locked(clock_ms())
            if interval:
                self.out = "pause_for"
                self.pause_until = (clock_ms() + interval) & MASK
            else:
                self.out = "paused"
        if not interval:
            self.stat("STMp")
        else:
            log.info("pausa di %d ms (correzione di sync)", interval)

    def _unpause(self, jiffies):
        with self._lock:
            self._ready = True
            starts = None
            if jiffies and remaining(jiffies, clock_ms()) > 2:
                self.out = "start_at"
                self.start_at = jiffies
            else:
                starts = self._start_locked(None)
        self.stat("STMr")
        if starts:
            self.stat(starts)

    def _skip(self, interval):
        with self._lock:
            drop = min(len(self.buf) // 2, int(interval * self.sr / 1000.0))
            del self.buf[:drop * 2]
            self.pos_s += drop
            self.skip_ms = max(0.0, interval - drop * 1000.0 / self.sr)
            if self.running:
                self.run_pos, self.run_t = self.pos_s * 1000.0 / self.sr, clock_ms()
            self._lock.notify_all()
        log.info("salto avanti di %d ms (correzione di sync)", interval)

    # ------------------------------------------------------------- orologio
    def _pos_locked(self, now):
        """Posizione dell'orologio di riproduzione, in ms. Oltre l'ultimo campione
        disponibile si ferma li': la posizione dichiarata a Lyrion e' sempre audio
        davvero riprodotto."""
        pos = self.run_pos + (since(now, self.run_t) if self.running else 0)
        end = (self.pos_s + len(self.buf) // 2) * 1000.0 / self.sr
        if pos > end:
            pos = end
            self.run_pos, self.run_t = end, now
        return pos

    def _freeze_locked(self, now):
        if self.running:
            self.run_pos = self._pos_locked(now)
        self.running = False

    def _start_locked(self, at):
        """Mette in moto l'orologio dal primo campione del buffer (at = istante di partenza)."""
        now = clock_ms()
        at = now if at is None else (at + int(self.delay_ms)) & MASK
        self.run_pos = self.pos_s * 1000.0 / self.sr
        self.run_t = at
        self.running = True
        self.out = "running"
        self._stmo = False
        self._last_stmt = now
        first = not self._stms
        self._stms = True
        return "STMs" if first else None

    def _tick(self):
        """Chiamato ogni TICK_S dal thread di rete: avvii e pause a tempo, stato, STAT periodici."""
        send, sleep, stalled = [], 0.0, None
        try:
            with self._lock:
                now = clock_ms()
                if not self._stream:
                    return
                if self.out == "start_at":
                    left = remaining(self.start_at, now)
                    if left <= 2:
                        ev = self._start_locked(self.start_at)
                        if ev:
                            send.append(ev)
                    elif left <= 250:
                        sleep = left / 1000.0            # attesa precisa, fuori dal lock
                elif self.out == "pause_for" and reached(now, self.pause_until):
                    ev = self._start_locked(None)
                    if ev:
                        send.append(ev)
                buffered_ms = (len(self.buf) // 2) * 1000.0 / self.sr
                late = time.monotonic() - self._strm_t >= FAIL_OPEN_S
                if self.out == "buffer" and not self._ready and (not self._need_cont or late):
                    if buffered_ms >= READY_MS or (self._decode_done and self.rx_bytes):
                        self._ready = True
                        if self.autostart == 1:
                            ev = self._start_locked(None)
                            if ev:
                                send.append(ev)
                        else:
                            send.append("STMl")
                    elif late or self._decode_done:
                        # sorgente lenta o rotta: pronto comunque, ma l'uscita parte solo con l'audio
                        self._ready = True
                        if self.autostart != 1:
                            send.append("STMl")
                if self.running:
                    self._pos_locked(now)
                    if (len(self.buf) // 2) * 1000.0 >= 50 * self.sr:   # almeno mezzo fotogramma
                        self._stmo = False
                    elif self._decode_done:
                        if not self._stmu:
                            self._stmu = True
                            self.running = False
                            self.out = "stopped"
                            send.append("STMu")
                    elif self.rx_bytes and not self._stmo and not self.synced:
                        self._stmo = True          # e' un vero calo a meta' brano: Lyrion ribuffera
                        send.append("STMo")
                if self.out == "running" and since(now, self._last_stmt) >= STMT_EVERY_MS:
                    self._last_stmt = now
                    send.append("STMt")
                if self._decode_done:
                    if not self._stmd and (buffered_ms <= TAIL_MS or not self.rx_bytes):
                        self._stmd = True
                        send.append("STMd" if (self.rx_bytes or self.synced) else "STMn")
                elif not self.rx_bytes and time.monotonic() - self._strm_t >= STALLED_S:
                    log.warning("stream senza dati da %.0f s: lo chiudo", STALLED_S)
                    self._decode_done, self._decode_ok = True, False
                    self._stmd = True
                    send.append("STMd")
                    self._gen += 1                  # il thread della sorgente si ferma
                    proc, self._proc = self._proc, None
                    stalled = proc
            self._kill(stalled)
        except Exception:
            log.exception("errore nel ciclo del player")
            return
        if sleep:
            time.sleep(sleep)
            with self._lock:
                if self.out == "start_at":
                    ev = self._start_locked(self.start_at)
                    if ev:
                        send.append(ev)
        for ev in send:
            self.stat(ev)

    # ------------------------------------------------------------ sorgente
    def _put(self, gen, data):
        """Scrive PCM nel buffer; aspetta se e' pieno. False = lo stream e' stato chiuso."""
        with self._lock:
            while gen == self._gen and self._stream:
                if self.skip_ms > 0.0 and len(data) >= 2:
                    n = min(len(data) // 2, int(self.skip_ms * self.sr / 1000.0)) * 2
                    if n:
                        self.skip_ms -= n / 2 * 1000.0 / self.sr
                        data = data[n:]
                    else:
                        self.skip_ms = 0.0
                    if not data:
                        return True
                space = self.capacity - len(self.buf)
                if space >= 2:
                    n = min(len(data), space)
                    n -= n % 2
                    self.buf += data[:n]
                    self.rx_bytes += n
                    self._last_rx = time.monotonic()
                    self._lock.notify_all()
                    data = data[n:]
                    if not data:
                        return True
                self._lock.wait(0.2)
            return False

    def _pump(self, proc, gen):
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                if not self._put(gen, chunk):
                    return
        except Exception as e:
            log.debug("lettura dello stream: %s", e)
        finally:
            self._decode_finished(gen, proc.wait())
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except Exception:
                    pass

    def _errors(self, proc, gen):
        try:
            for line in proc.stderr:
                with self._lock:
                    current = gen == self._gen
                if current:
                    log.info("ffmpeg: %s", line.decode("utf-8", "replace").strip()[:200])
        except Exception:
            pass

    def _decode_finished(self, gen, rc):
        with self._lock:
            if gen != self._gen or self._decode_done:
                return
            self._decode_done = True
            self._decode_ok = rc == 0
            got = self.rx_bytes / (self.sr * 2)
        log.info("sorgente finita (ffmpeg rc=%s, %.1f s di audio)", rc, got)

    def _close_stream(self):
        """Chiude lo stream corrente e svuota il buffer. True se c'era qualcosa di aperto."""
        with self._lock:
            proc, self._proc = self._proc, None
            if not (self._stream or proc is not None or self.buf):
                return False
            self._gen += 1
            self._stream = False
            self.buf = bytearray()
            self.pos_s = 0
            self.skip_ms = 0.0
            self._freeze_locked(clock_ms())
            self.out = "stopped"
            self._ready = self._stms = self._stmo = self._stmu = self._stmd = False
            self._decode_done = self._decode_ok = False
            self._lock.notify_all()
        self._kill(proc)
        return True

    @staticmethod
    def _kill(proc):
        """Chiude subito la sorgente: un ffmpeg da fermare non deve ritardare lo stream
        nuovo (con SIGTERM ci metteva piu' di un secondo e Lyrion chiudeva il nuovo).
        I thread che lo leggono trovano EOF e fanno il loro wait()."""
        if proc is None:
            return
        try:
            proc.kill()
        except Exception:
            pass
