"""Lyrion finto per i test: server slimproto (TCP), sorgente HTTP che serve un WAV e il
minimo di JSON-RPC che il bridge usa (players, status, sync e i comandi al player LED).
C'e' anche un player "Salotto" (id aa) che fa da master seguito."""
import http.server
import io
import json
import math
import os
import socket
import struct
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wledbridge.slimproto import clock_ms    # noqa: E402

STAT_FMT = ">4sBBBIIIIHIIIIHIIH"
IP = "127.0.0.1"
MAC, MASTER = "02:00:00:0d:04:04", "aa"


def wav_pcm(seconds=6.0, sr=8000, amp=12000.0):
    """WAV mono s16 con un tono a 440 Hz."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(
            struct.pack("<h", int(amp * math.sin(2 * math.pi * 440 * i / sr)))
            for i in range(int(seconds * sr))))
    return buf.getvalue()


class _Stream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_GET(self):
        srv = self.server
        srv.hits += 1
        srv.owner.downloads.append((self.path, self.headers.get("Range")))
        data, mode = srv.data, srv.mode
        try:
            if mode == "none":
                self.send_response(500)
                self.end_headers()
                return
            rng = self.headers.get("Range")
            if rng and mode == "full":            # seek: come /music/<id>/download di Lyrion
                first, last = rng.split("=", 1)[1].split("-", 1)
                start = int(first or 0)
                stop = min(int(last), len(data) - 1) if last else len(data) - 1
                part = data[start:stop + 1]
                self.send_response(206)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, stop, len(data)))
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if mode == "full":
                self.wfile.write(data)
                srv.sent = len(data)
            elif mode == "trickle":               # in tempo reale: 100 ms di audio ogni 100 ms
                step = srv.sr * 2 // 10
                for i in range(0, len(data), step):
                    time.sleep(0.1)
                    self.wfile.write(data[i:i + step])
                    srv.sent = min(len(data), i + step)
            # mode "stall": intestazioni e poi piu' niente
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        srv = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        req = json.loads(body)
        result = srv.owner.rpc(req.get("params", []))
        payload = json.dumps({"method": req.get("method"), "params": req.get("params"),
                             "result": result, "id": req.get("id")}).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass


class _Http(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeLms:
    """Accetta un player slimproto, registra quello che manda e gli invia comandi."""

    def __init__(self, wav, mode="full", sr=8000):
        self.httpd = _Http((IP, 0), _Stream)
        self.httpd.data, self.httpd.mode, self.httpd.sr = wav, mode, sr
        self.httpd.sent, self.httpd.hits = 0, 0
        self.httpd.owner = self
        self.http_port = self.httpd.server_address[1]
        self.downloads = []                       # (path, range) richiesti al server HTTP
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.lsock = socket.socket()
        self.lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsock.bind((IP, 0))
        self.lsock.listen(2)
        self.lsock.settimeout(0.2)
        self.port = self.lsock.getsockname()[1]
        self.client = None
        self.frames = []            # (op, payload) ricevuti dal player
        self.stats = []             # STAT decodificati, in ordine di arrivo
        self.helos = []             # payload HELO
        self.mac = MAC
        self.master, self.led = self._new_state(), self._new_state()
        self.members, self.rpcs = [], []
        self.target_playing, self._armed, self._seek_pending = False, False, False
        self._cond = threading.Condition()
        self.running = True
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    # ------------------------------------------------------------ stato dei player
    @staticmethod
    def _new_state():
        return {"mode": "stop", "time": 0.0, "track": None, "start": None}

    @staticmethod
    def _time(st):
        if st["mode"] == "play" and st["start"] is not None:
            return st["time"] + (time.monotonic() - st["start"])
        return st["time"]

    def _set_mode(self, st, mode):
        st["time"] = self._time(st)
        st["start"] = time.monotonic() if mode == "play" else None
        st["mode"] = mode

    def _to_player(self, cmd, **kw):
        try:
            self.strm(cmd, **kw)
        except Exception:
            pass                                # nessun player collegato: come Lyrion, aspetta

    # ------------------------------------------------------ lato "Salotto" (master)
    def master_load(self, track, at=0.0):
        self.master.update(track=track, time=at, start=time.monotonic(), mode="play")

    def master_mode(self, mode):
        self._set_mode(self.master, mode)

    def master_seek(self, at):
        self.master["time"] = at
        self.master["start"] = time.monotonic() if self.master["mode"] == "play" else None

    def master_stop(self):
        self.master = self._new_state()

    # ------------------------------------------------------------ JSON-RPC finto
    def rpc(self, params):
        self.rpcs.append(params)
        pid, cmd = params[0], params[1]
        name = cmd[0] if cmd else ""
        if name == "players":
            return {"players_loop": [
                {"playerid": self.mac, "name": "LED Fuoco", "model": "squeezelite",
                 "connected": 1, "isplayer": 1},
                {"playerid": MASTER, "name": "Salotto", "model": "squeezelite",
                 "connected": 1, "isplayer": 1}]}
        if name == "status":
            st = self.master if pid == MASTER else self.led
            out = {"power": 1, "mode": st["mode"], "time": self._time(st), "duration": 252.5}
            if st["track"]:
                out["playlist_loop"] = [{"id": int(st["track"]), "playlist index": 0,
                                         "title": "Brano " + st["track"]}]
            if pid == self.mac and self.members:
                out["sync_master"] = self.members[0]
            return out
        if name == "sync":
            arg = cmd[1]
            if arg == "?":
                return {"_sync": ",".join(self.members) or "-"}
            if arg == "-":
                self.members = []
                self._set_mode(self.led, "stop")
                return {}
            # "<master> sync <player>": il gruppo del master assorbe il player (come fa Lyrion);
            # se il master sta suonando Lyrion riavvia lo stream di tutti e li fa partire insieme
            self.members = [pid]
            if self.target_playing:
                if self.master["mode"] != "play":
                    self.master_load("95633")
                self._armed = True
                self._set_mode(self.led, "play")
                self._to_player("s", autostart=b"0")
            return {}
        if pid == self.mac and name in ("playlistcontrol", "pause", "time", "stop"):
            self._led_command(cmd)
            return {"count": 1} if name == "playlistcontrol" else {}
        return {}

    def _led_command(self, cmd):
        """Comandi al player LED: aggiorna lo stato e manda gli strm come farebbe Lyrion."""
        st, name = self.led, cmd[0]
        if name == "playlistcontrol":            # cmd:load track_id:N -> suona da 0
            st.update(track=cmd[2].split(":", 1)[1], time=0.0, start=time.monotonic(), mode="play")
            self._seek_pending = False
            self._to_player("s", autostart=b"1")
        elif name == "pause":
            if str(cmd[1]) == "0":
                self._set_mode(st, "play")
                if self._seek_pending:           # dopo un seek in pausa lo stream si riapre
                    self._seek_pending = False
                    self._to_player("s", autostart=b"0")
                self._to_player("u")
            else:
                self._set_mode(st, "pause")
                self._to_player("p")
        elif name == "time":
            st["time"] = float(cmd[1])
            st["start"] = time.monotonic() if st["mode"] == "play" else None
            self._to_player("q")
            self._seek_pending = True
        elif name == "stop":
            st.update(mode="stop", time=0.0, track=None, start=None)
            self._to_player("q")

    def _on_stat(self, stat):
        if stat["event"] == "STMl" and self._armed:
            self._armed = False
            self.strm("u", gain=clock_ms() + 300)

    # ------------------------------------------------------------------ lato server
    def _serve(self):
        while self.running:
            try:
                client, _ = self.lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.settimeout(10.0)
            with self._cond:
                self.client = client
            try:
                self._read(client)
            except Exception:
                pass
            finally:
                try:
                    client.close()
                except OSError:
                    pass
                with self._cond:
                    if self.client is client:
                        self.client = None
                    self._cond.notify_all()

    def _read(self, client):
        buf = b""
        while self.running:
            try:
                chunk = client.recv(65536)
            except socket.timeout:
                continue                                # player fermo: nessun traffico, va bene
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 8:
                op = buf[:4]
                length = struct.unpack(">I", buf[4:8])[0]
                if len(buf) < 8 + length:
                    break
                payload = buf[8:8 + length]
                buf = buf[8 + length:]
                with self._cond:
                    self.frames.append((op, payload))
                    if op == b"HELO":
                        self.helos.append(payload)
                    elif op == b"STAT":
                        self.stats.append(self.parse_stat(payload))
                        self._on_stat(self.stats[-1])
                    self._cond.notify_all()

    @staticmethod
    def parse_stat(payload):
        f = struct.unpack(STAT_FMT, payload)
        return {"event": f[0].decode("ascii"), "stream_size": f[4], "stream_full": f[5],
                "jiffies": f[9], "out_size": f[10], "out_full": f[11],
                "elapsed_s": f[12], "elapsed_ms": f[14], "server_ts": f[15]}

    # ------------------------------------------------------------------ lato test
    def send(self, op, payload=b""):
        with self._cond:
            client = self.client
        if client is None:
            raise AssertionError("nessun player collegato al Lyrion finto")
        client.sendall(struct.pack(">H", 4 + len(payload)) + op.encode("ascii") + payload)

    def strm(self, cmd, autostart=b"1", fmt=b"m", gain=0,
             req=b"GET /stream.mp3?player=" + MAC.encode() + b" HTTP/1.0"):
        def code(v):
            return v[0] if isinstance(v, (bytes, bytearray)) else (ord(v) if isinstance(v, str) else v)

        head = bytes(bytearray([ord(cmd), code(autostart), code(fmt)] + [0] * 11))
        port = self.http_port if req.lower().startswith(b"get ") else 0
        ip = struct.unpack(">I", socket.inet_aton(IP))[0] if port else 0
        self.send("strm", head + struct.pack(">IHI", gain, port, ip) + req)

    def wait_for(self, pred, timeout=6.0):
        end = time.monotonic() + timeout
        with self._cond:
            while True:
                if pred(self):
                    return True
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(0.05, left))

    def events(self):
        with self._cond:
            return [s["event"] for s in self.stats]

    def of(self, code):
        with self._cond:
            return [s for s in self.stats if s["event"] == code]

    def has(self, code):
        return bool(self.of(code))

    def count(self, code):
        return len(self.of(code))

    def wait_helo(self, timeout=5.0):
        return self.wait_for(lambda s: len(s.helos) >= 1, timeout)

    def drop(self):
        """Chiude la connessione slimproto come farebbe un riavvio di Lyrion."""
        with self._cond:
            client = self.client
        if client is not None:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.close()

    def close(self):
        self.running = False
        self.drop()
        try:
            self.lsock.close()
        except OSError:
            pass
        self.httpd.shutdown()
        self.httpd.server_close()
