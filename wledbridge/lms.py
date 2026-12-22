"""Client minimale di Lyrion Music Server via JSON-RPC (porta 9000)."""
import json
import logging
import urllib.error
import urllib.request

log = logging.getLogger("wled-bridge.lms")


class LmsError(Exception):
    pass


class Lyrion:
    def __init__(self, base_url="http://192.168.0.10:9000", timeout=6):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._seq = 0

    def rpc(self, params, timeout=None):
        """Esegue slim.request; restituisce result (lancia LmsError se c'e' un errore)."""
        self._seq = (self._seq + 1) % 100000
        req = urllib.request.Request(
            self.base + "/jsonrpc.js",
            data=json.dumps({"id": self._seq, "method": "slim.request",
                             "params": params}).encode(),
            # identity: se Lyrion risponde compresso (capitato l'08/12/2026 alle 20:17)
            # il JSON non si decodificava e il polling saltava un giro
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                body = json.loads(r.read().decode())
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise LmsError(str(e))
        if "error" in body or "result" not in body:
            raise LmsError(str(body.get("error", body)))
        return body["result"]

    # ---------------------------------------------------------------- players
    def players(self):
        """Player collegati: lista di dict(name, id, model, connected, isplayer, playing)."""
        res = self.rpc(["", ["players", 0, 99]])
        out = []
        for p in res.get("players_loop", []) or []:
            out.append({
                "id": p.get("playerid"),
                "name": (p.get("name") or "").strip(),
                "model": p.get("model") or "",
                "connected": int(p.get("connected", 0) or 0),
                "isplayer": int(p.get("isplayer", 0) or 0),
                "playing": int(p.get("isplaying", 0) or 0),
            })
        return out

    def status(self, player_id):
        """Stato del player: dict(power, mode, time, duration, title, sync_master...)."""
        res = self.rpc([player_id, ["status", 0, 1]])
        out = dict(res)
        out["power"] = int(out.get("power", 0) or 0)
        out["mode"] = (out.get("mode") or "stop").lower()
        return out

    def now_playing(self, player_id):
        """Cosa suona il player: mode, power, time, duration, track_id, title, sync_master."""
        st = self.status(player_id)
        item = (st.get("playlist_loop") or [{}])[0] or {}
        tid = item.get("id")
        return {
            "mode": st["mode"], "power": st["power"],
            "time": float(st.get("time") or 0), "duration": float(st.get("duration") or 0),
            "track_id": None if tid in (None, "") else str(tid),
            "title": item.get("title") or "",
            "sync_master": st.get("sync_master"),
        }

    # ------------------------------------------------------------------ sync
    # In Lyrion "A sync B" fa entrare B nel gruppo di A (StreamingController::sync):
    # il comando va dato al player che deve restare master.
    def sync_group(self, player_id):
        """Gli altri player del gruppo in sync di player_id ([] se non e' sincronizzato)."""
        res = self.rpc([player_id, ["sync", "?"]])
        raw = (res or {}).get("_sync") or ""
        return [p for p in str(raw).split(",") if p and p != "-"]

    def sync(self, master_id, player_id, timeout=None):
        """player_id entra nel gruppo di master_id, che resta il master."""
        return self.rpc([master_id, ["sync", player_id]], timeout=timeout)

    def unsync(self, player_id, timeout=None):
        """Toglie player_id dal suo gruppo (Lyrion dimentica anche il gruppo salvato)."""
        return self.rpc([player_id, ["sync", "-"]], timeout=timeout)
