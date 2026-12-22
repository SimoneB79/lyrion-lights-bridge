#!/usr/bin/env python3
"""
lms-wled-bridge — audio di Lyrion Music Server -> LED WLED (UDP realtime).

Catena:
  Lyrion -> player virtuale del bridge ("LED Fuoco", protocollo Squeezebox) -> ffmpeg
  -> PCM 22 kHz -> analisi in 16 bande, colpi, tempo e battito -> effetto
  -> DRGB su UDP :21324 -> WLED (e, se e' configurata, la testa mobile via DMX)

Il bridge non legge lo stream degli altri player: in Lyrion "stream.mp3?player=<id>"
e' il socket audio del player stesso e lo si toglierebbe a chi ascolta (v0.1.x).
Il player virtuale ha uno stream tutto suo:
  Musica ON   il player "LED Fuoco" si collega a Lyrion (OFF: scollegato)
  Sync ON     modalita' Segui: legge da Lyrion il file dello stesso brano che suona il
              player scelto e lo suona alla sua posizione, senza passare dal suo stream
              ne' metterlo in un gruppo. Con SYNC_MODE=lyrion usa il gruppo di Lyrion.
  Sync OFF    e' autonomo: lo si comanda da Lyrion e le luci seguono quello che suona

Comandi in Home Assistant via MQTT discovery: interruttore Musica, interruttore Sync,
menu Effetto (i profili a ritmo Auto, Ritmo e Party, poi gli effetti), menu Player
aggiornato dai player di Lyrion, interruttore Specchio. Con HEAD_HOST impostato compare
anche il dispositivo "Testa Luci" (interruttore, menu Effetto, Canale e Valore).

Variabili d'ambiente (vedi config.py): LMS_URL, MQTT_HOST, MQTT_PORT, MQTT_USER,
MQTT_PASS, MQTT_BASE, DISCOVERY_PREFIX, WLED_HOST, WLED_UDP_PORT, LED_COUNT, FPS,
POLL_PLAYERS_SECONDS, POLL_STATUS_SECONDS, PLAYER_GONE_SECONDS, EXCLUDE_PLAYERS,
EXCLUDE_MODELS, DEFAULT_EFFECT, LOG_LEVEL, PLAYER_NAME, PLAYER_MAC,
PLAYER_BUFFER_SECONDS, PLAYER_DELAY_MS, SYNC_DEFAULT, SYNC_MODE, HEAD_HOST, HEAD_UDP_PORT,
HEAD_CHANNELS, CAST_PLAYER_PREFIXES.

Modalita' diagnostica (non tocca ne' MQTT ne' i LED):
  python3 bridge.py --probe 10 --player Salotto      # 10 s sincronizzato col player "Salotto"
  python3 bridge.py --probe 10                       # 10 s del player virtuale da solo
  python3 bridge.py --probe 5 --probe-file brano.mp3 # da un file
"""
import argparse
import collections
import logging
import signal
import sys
import threading
import time

from wledbridge import VERSION
from wledbridge.audio import AudioStream
from wledbridge.config import Config
from wledbridge.effects import EFFECT_NAMES
try:
    from wledbridge import grid as _grid           # l'unico modulo che usa numpy
except Exception:                                  # noqa: BLE001 - senza numpy si va avanti senza griglia
    _grid = None
from wledbridge.follow import FollowSource, SLEW_RATE
from wledbridge.head import Head, HeadUdp, PROFILE_NAMES as HEAD_PROFILES
from wledbridge.ha import HaBridge, HeadHa, NO_PLAYER
from wledbridge.lms import LmsError, Lyrion
from wledbridge.mqtt import MqttClient
from wledbridge.render import Renderer, SR
from wledbridge.slimproto import VirtualPlayer
from wledbridge.wled import WledRealtime

log = logging.getLogger("wled-bridge")

FADE_SECONDS = 0.4        # sfumatura d'uscita verso il nero
STATUS_EVERY = 1.0        # quanto spesso aggiornare il sensore Livello in HA
STATUS_GRACE_S = 1.0      # senza un fotogramma per meno di tanto lo Stato resta "Riproduce"
SYNC_RETRY_SECONDS = 5.0  # attesa prima di ripetere una richiesta di sync non riuscita
UNSYNC_TIMEOUT = 2.0      # secondi per uscire dal gruppo (anche quando Lyrion non risponde)
# modalita' Segui
FOLLOW_LEAD_MS = 250       # a ogni avvio si parte un poco avanti (ffmpeg impiega un attimo)
DEADBAND_MS = 120          # sotto, la posizione non si corregge
RESEEK_MS = 1500.0         # errore oltre il quale il brano viene ricaricato alla posizione giusta
RESUME_TOL_MS = 250.0      # alla ripresa, oltre questo si riparte dalla posizione del player
FOLLOW_COOLDOWN_S = 2.0    # attesa minima fra due correzioni
END_GUARD_S = 4.0          # se il player seguito e' a meno di tanto dalla fine non si parte
FOLLOW_RETRIES = 5         # lettura finita senza audio: si riprova tante volte, con calma, e poi...
FOLLOW_RETRY_S = (1.0, 3.0, 8.0, 20.0, 45.0)   # ...a queste distanze; poi si rinuncia finche' il brano cambia
FOLLOW_GIVEUP_RETRY_S = 60.0   # ...ma non per sempre: ogni tanto si riprova, Lyrion puo' tornare a servire il file
RESTART_JUMP_MS = 2000.0       # il player torna indietro di tanto: il brano e' ripartito (o e' stato riavvolto)
# ...modalita' Segui, solo per i player CastBridge (Chromecast): il bridge segue il proprio orologio
CAST_START_MOVE_MS = 500   # all'avvio le luci partono quando la posizione riportata si e' mossa di tanto
CAST_BACK_MS = 2000        # un indietro fino a qui e' il dente di sega di Lyrion: si ignora
CAST_SEEK_MS = 3000        # un avanti oltre questo e' un salto vero (ma va confermato due giri)
CAST_EVENT_POLLS = 2       # giri consecutivi concordi che ci vogliono per seguire un salto vero
CAST_END_S = 3.0           # fine del brano: la posizione resta sotto i tre secondi finche' non riparte
CAST_SLEW_LOG_S = 15.0     # nel log una correzione a scivolo ogni tanto, non una per gradino
# griglia di battiti sul brano intero (modalita' Segui; serve numpy, vedi wledbridge/grid.py)
GRID_CACHE = 8              # brani di cui tenere la griglia: ripetizioni e seek non rifanno l'analisi
GRID_RETRIES = 2            # se Lyrion non serve ancora il file si riprova
GRID_RETRY_S = 3.0
GRID_MIN_RHYTHM = 0.25      # sotto, la griglia non si usa: resta il motore in tempo reale
HEAD_PARK_DELAY = 10.0      # secondi di musica ferma prima del reset della testa (il reset dura 5 s
                            # e la testa in quel tempo non segue la musica)


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.running = False
        self.renderer = Renderer(cfg.led_count, cfg.fps, cfg.default_effect)
        self.lms = Lyrion(cfg.lms_url)
        self.wled = WledRealtime(cfg.wled_host, cfg.wled_port) if cfg.wled_enabled else None
        # testa mobile: spenta finche' HEAD_HOST non dice dove sta l'ESP32
        self.head = Head(cfg.head_channels) if cfg.head_enabled else None
        self.head_udp = HeadUdp(cfg.head_host, cfg.head_port) if cfg.head_enabled else None
        self._head_last = 0.0                  # quando e' uscito l'ultimo fotogramma per la testa
        self._head_manual = 0.0               # ...l'ultimo mandato a musica ferma (profilo Manuale)
        self._head_park_at = 0.0              # quando la testa va riportata pulita (reset), se la musica non riparte
        self.player = VirtualPlayer(
            cfg.lms_host, cfg.lms_slimproto_port, cfg.player_mac, cfg.player_name,
            sr=SR,                     # lo stesso campionamento dell'analisi
            buffer_s=cfg.player_buffer_s, delay_ms=cfg.player_delay_ms,
            on_event=self._on_player_event)
        self.source = self.player       # da dove il renderer prende i campioni
        self.source_lock = threading.Lock()
        self.mode, self.power = "stop", 0     # cosa sta facendo Lyrion sul player virtuale
        self.frames = 0
        self._render_errors = 0        # fotogrammi saltati per un errore dell'analisi
        self._last_frame = None        # quando e' uscito l'ultimo fotogramma
        self._last_level = None        # il suo livello
        self.players_cache = []
        self._logged_players = None       # ultimo elenco player stampato nel log
        self.force_player = None          # solo modalita' --probe: "" = da solo, nome = sincronizzato
        self.probe_sink = None            # solo modalita' --probe: lista di righe da stampare
        self._we_synced = False           # il gruppo l'ha fatto il bridge: va sciolto
        self._need_check = False          # al prossimo giro si controlla il gruppo (dopo una connessione)
        self._next_sync_try = 0.0
        self._logged_sync = None
        self._follow = self._new_follow()
        self.follow = FollowSource(cfg.lms_url, sr=SR)
        self._grids = collections.OrderedDict()   # id del brano -> griglia (None: analisi fallita)
        self._grid_busy = set()                   # brani la cui analisi e' in corso
        self._grid_lock = threading.Lock()
        self._trace_at = 0.0
        self.head_ha = None
        if cfg.mqtt_enabled:
            self.mqtt = MqttClient(
                cfg.mqtt_host, cfg.mqtt_port, client_id=cfg.mqtt_base,
                username=cfg.mqtt_user or None, password=cfg.mqtt_pass or None,
                will=(cfg.mqtt_base + "/availability", "offline", True),
                on_connect=self._on_mqtt_connect)
            self.ha = HaBridge(self.mqtt, cfg.mqtt_base, cfg.discovery_prefix,
                               effect_names=EFFECT_NAMES, on_command=self._on_command,
                               version=VERSION, gone_seconds=cfg.player_gone_seconds,
                               sync_default=cfg.sync_default, delay_ms=cfg.player_delay_ms)
            self.mqtt.on_message = self._on_mqtt_message
            if cfg.head_enabled:
                self.head_ha = HeadHa(self.mqtt, cfg.mqtt_base, cfg.discovery_prefix,
                                      profiles=HEAD_PROFILES, on_command=self._on_head_command,
                                      version=VERSION, availability=cfg.mqtt_base + "/availability",
                                      channels=cfg.head_channels)
        else:
            self.mqtt = None
            self.ha = None

    # ------------------------------------------------------------- stato HA
    def _selection(self):
        """Il player scelto nel menu (None = nessuno)."""
        if self.force_player is not None:
            return self.force_player or None
        if not self.ha:
            return None
        state, _ = self.ha.snapshot()
        return state["player"] if state["player"] != NO_PLAYER else None

    def _music_on(self):
        if self.force_player is not None:
            return True
        return bool(self.ha) and self.ha.snapshot()[0]["music"]

    def _sync_on(self):
        if self.force_player is not None:
            return bool(self.force_player)
        return bool(self.ha) and self.ha.snapshot()[0]["sync"]

    def _player_id(self, label):
        if not label:
            return None
        if self.ha:
            return self.ha.player_id(label)
        low = label.lower()
        for name, pid in self.players_cache:
            if low in name.lower():
                return pid
        return None

    def _on_mqtt_connect(self):
        self.mqtt.publish(self.cfg.mqtt_base + "/availability", "online", retain=True)
        self.ha.attach()
        if self.head_ha is not None:
            self.head_ha.attach()            # comandi e stati della testa
        # gli stati retained arrivano subito dopo la sottoscrizione: aspetto un attimo
        # prima di ripubblicare, per non sovrascrivere la scelta precedente
        threading.Thread(target=self._after_connect, name="ha-announce", daemon=True).start()

    def _on_mqtt_message(self, topic, payload):
        self.ha.on_message(topic, payload)
        if self.head_ha is not None:
            self.head_ha.on_message(topic, payload)

    def _on_head_command(self, key, value):
        log.info("testa: %s = %r", key, value)
        if key == "reset" and self.head is not None:
            if self.head_ha is not None:
                self.head_ha.clear_channels()  # dopo il Reset i cursori ripartono da zero
                if self.head_ha.state["on"]:
                    self.head.start_reset()    # 5 s di canale 17 a 255; a testa spenta non serve
            self._head_manual = 0.0            # il fotogramma parte subito, anche a musica ferma
        if key.startswith("ch") and self.head_ha is not None and self.head_ha.state.get("value"):
            self.head_ha.state["value"] = 0     # un cursore mosso vince sulla vecchia coppia
            self.head_ha.mqtt.publish(self.head_ha.topic_state("value"), "0", retain=True)

    def _after_connect(self):
        time.sleep(0.6)
        self.ha.announce()
        self.ha.publish_states()
        if self.head_ha is not None:
            self.head_ha.announce()
            self.head_ha.publish_states()
        log.info("dispositivo HA pubblicato (%d effetti)", len(EFFECT_NAMES))

    def _on_command(self, key, value):
        log.info("comando %s = %r", key, value)
        if key in ("music", "sync", "player"):
            self._need_check = True
        if key == "delay":                        # «Ritardo luci»: vale subito, nei due modi
            self.cfg.player_delay_ms = float(value)
            self.player.delay_ms = max(0.0, float(value))
            self._follow["last_align"] = 0.0      # e ci si riallinea al piu' presto

    def _on_player_event(self, kind):
        if kind == "connected":
            self._need_check = True        # al ricollego Lyrion puo' aver ripristinato un gruppo

    # ------------------------------------------------------------- player
    def _reconcile_player(self, music):
        """Il player virtuale esiste in Lyrion solo con Musica acceso."""
        if music and not self.player.enabled:
            self.player.start()
        elif not music and self.player.enabled:
            self._leave_group()
            self.player.stop()

    def _leave_group(self):
        """Esce dal gruppo se l'aveva fatto il bridge (una sync fatta a mano da Lyrion resta)."""
        if self._we_synced and self.player.connected:
            try:
                self.lms.unsync(self.player.mac, timeout=UNSYNC_TIMEOUT)
                log.info("player virtuale uscito dal gruppo in sync")
            except LmsError as e:
                log.warning("uscita dal gruppo non riuscita: %s", e)
        self._we_synced = False
        self._need_check = True
        self._logged_sync = None

    def _sync_log(self, text):
        if text != self._logged_sync:
            self._logged_sync = text
            if text:
                log.info("%s", text)

    def _sync_tick(self, now, music, me=None):
        """Sync acceso: fa seguire al player virtuale il player scelto. Per il player seguito
        Lyrion non riceve mai play, pause o stop."""
        want = music and self._sync_on()
        if not self.player.enabled or not self.player.connected:
            self._we_synced = False
            self._need_check = False
            return
        if self.cfg.sync_mode != "lyrion":
            self._follow_tick(now, want, me or {"mode": "stop", "time": 0.0})
            return
        if not (want or self._need_check or self._we_synced):
            return
        pid = self.player.mac
        label = self._selection() if want else None
        target = self._player_id(label) if label else None
        members = self.lms.sync_group(pid)            # gli altri player del suo gruppo
        if want and target:
            if target in members:
                self._we_synced = True
                self._next_sync_try = 0.0
                self._sync_log("in sync con %s" % label)
            elif now >= self._next_sync_try:
                # "A sync B" fa entrare B nel gruppo di A: il player scelto resta il master
                self.lms.sync(target, pid)
                self._we_synced = True
                self._next_sync_try = now + SYNC_RETRY_SECONDS
                self._sync_log("richiesta di sync con %s" % label)
        else:
            if members:
                self.lms.unsync(pid)
                log.info("Sync spento o nessun player scelto: player virtuale tolto dal gruppo")
            self._we_synced = False
            self._next_sync_try = 0.0
            self._sync_log(None)
        self._need_check = False

    # ------------------------------------------------------------- polling
    # --------------------------------------------------------- modalita' Segui
    def _new_follow(self):
        return {"last_align": 0.0, "logged": None, "stop_sent": -100.0, "fail_at": 0.0, "fail_n": 0,
                "arm": None,              # CastBridge: posizione riportata da cui si aspetta la partenza
                "ended": None,            # CastBridge: brano appena finito (il modo resta "play" vicino a zero)
                "event": None,            # CastBridge: salto in sospeso [tipo, giri concordi, posizione delle luci]
                "slew_log": 0.0,
                "ms": None,               # ultima posizione riportata dal player: se torna indietro il brano e' ripartito
                "last_try": 0.0}          # quando e' stato fatto l'ultimo tentativo di lettura (la scala conta dal primo)

    def _follow_log(self, text):
        if text != self._follow["logged"]:
            self._follow["logged"] = text
            if text:
                log.info("%s", text)

    def _led_cmd(self, command):
        """Comando al solo player virtuale: il player seguito non viene mai toccato."""
        self.lms.rpc([self.player.mac, command])

    def _follow_stop(self):
        self.follow.stop()
        self._follow_log(None)

    def _read_hop(self, hop, src):
        """Campioni per un fotogramma: dalla sorgente Segui se sta seguendo, altrimenti dal
        player virtuale (o dal file, in modalita' --probe-file)."""
        if self.follow.engaged:
            return self.follow.read(hop)
        return src.read(hop) if src is not None else None

    def _follow_tick(self, now, want, me):
        """Sync acceso: le luci seguono il player scelto. Il bridge legge da Lyrion il file
        dello stesso brano e lo suona alla posizione del player scelto: non passa dal suo
        stream, non lo mette in nessun gruppo e non gli manda nessun comando. me (lo stato
        mostrato in Home Assistant) diventa quello del player seguito.

        Player normali (squeezelite): la posizione che Lyrion riporta e' un orologio e le luci
        la copiano. Player CastBridge (Chromecast, _is_cast): quella posizione non e' un
        orologio (misura del 19/12/2026: salta indietro di 0,45-0,75 s e torna avanti a gradini,
        e all'avvio del brano resta ferma per qualche secondo), quindi il riferimento e'
        l'orologio del bridge e lei e' solo un indizio (_follow_cast)."""
        src = self.follow
        if self._need_check:                         # il player virtuale deve stare fuori dai gruppi
            if self.lms.sync_group(self.player.mac):
                self.lms.unsync(self.player.mac)
                log.info("modalita' Segui: player virtuale tolto dal gruppo")
            self._need_check = False
        if not want:
            if src.engaged:
                self._follow_stop()
            return
        label = self._selection()
        target = self._player_id(label) if label else None
        if not target:
            if src.engaged:
                self._follow_stop()
            return
        m = self.lms.now_playing(target)
        active = m["power"] != 0 and m["track_id"] and m["mode"] in ("play", "pause")
        if not active:
            if src.engaged:
                self._follow_stop()
            self._follow["ended"], self._follow["arm"] = None, None   # fermo davvero: niente memoria di prima
            me["mode"], me["power"] = "stop", 1
            return
        if me["mode"] != "stop" and now - self._follow["stop_sent"] >= 5.0:
            self._led_cmd(["stop"])                  # il player virtuale resta fermo
            self._follow["stop_sent"] = now
        me["mode"], me["power"] = m["mode"], 1
        tid, master_ms = m["track_id"], m["time"] * 1000.0
        at = int(master_ms + (FOLLOW_LEAD_MS if m["mode"] == "play" else 0.0))
        last_ms, self._follow["ms"] = self._follow["ms"], master_ms
        cooled = now - self._follow["last_align"] >= FOLLOW_COOLDOWN_S
        cast = self._is_cast(target)
        if src.track != tid:
            if cast and self._follow["ended"] == tid and master_ms < CAST_END_S * 1000.0:
                return          # brano appena finito su un CastBridge: il tempo resta fermo vicino a zero
            self._follow["ended"] = None
            near_end = m["duration"] > 0 and m["time"] >= m["duration"] - END_GUARD_S
            if near_end:
                if src.engaged:
                    self._follow_stop()
                me["mode"] = "stop"
                return
            self._follow["fail_n"] = 0                # brano nuovo: i tentativi ripartono da zero
            if cast and m["mode"] == "play":
                # il Chromecast impiega qualche secondo a partire e intanto la posizione riportata sta
                # ferma: il brano si carica in attesa e le luci partono quando quella si muove
                src.play(tid, at, start=False)
                self._follow["arm"] = master_ms
            else:
                src.play(tid, at, start=(m["mode"] == "play"))
                self._follow["arm"] = None
            self._follow["last_align"] = now
            self._follow_log("segue %s: %s" % (label, m["title"] or tid))
            self._grid_start(tid, m["title"])       # griglia di battiti sul brano intero, in background
            return
        if src.failed:
            # la lettura e' finita senza audio: quasi sempre un incidente di un attimo (il brano
            # e' appena partito e Lyrion non lo serve ancora), quindi si riprova con calma, ma
            # non per sempre. Prima ci si arrendeva al primo colpo e le luci restavano ferme.
            me["mode"] = "stop"
            tries = self._follow["fail_n"]
            waited = now - self._follow["fail_at"]
            restarted = last_ms is not None and master_ms < last_ms - RESTART_JUMP_MS
            if restarted or (tries >= FOLLOW_RETRIES and m["mode"] == "play"
                             and now - self._follow["last_try"] >= FOLLOW_GIVEUP_RETRY_S):
                # 20/12/2026: letto oltre la fine del file (v. sotto), il bridge aveva rinunciato
                # «finche' il brano cambia»; Simone ha riavviato lo stesso brano e le luci sono
                # rimaste spente (testa e LED del fuoco) finche' il bridge non e' stato riavviato.
                # Se il brano riparte da capo, o dopo la rinuncia e' passato un minuto, si ricomincia.
                self._follow["fail_n"], self._follow["fail_at"] = 1, now
                self._follow_log("riprovo a leggere il brano che suona %s (%s)" % (
                    label, "e' ripartito" if restarted else "dopo la rinuncia"))
                src.play(tid, at, start=(m["mode"] == "play"))
                self._follow["last_align"] = self._follow["last_try"] = now
                return
            if tries >= FOLLOW_RETRIES:
                self._follow_log("non riesco a leggere il brano che suona %s: rinuncio finche' non cambia" % label)
            elif tries == 0:
                self._follow["fail_at"], self._follow["fail_n"] = now, 1
                self._follow_log("il brano che suona %s non ha dato audio: riprovo" % label)
                src.play(tid, at, start=(m["mode"] == "play"))
                self._follow["last_align"] = self._follow["last_try"] = now
            elif waited >= FOLLOW_RETRY_S[min(tries, len(FOLLOW_RETRY_S) - 1)]:
                self._follow["fail_n"] = tries + 1
                self._follow_log("riprovo a leggere il brano che suona %s (tentativo %d di %d)"
                                 % (label, tries + 1, FOLLOW_RETRIES))
                src.play(tid, at, start=(m["mode"] == "play"))
                self._follow["last_align"] = self._follow["last_try"] = now
            return
        end_ms = src.audio_end_ms()
        if end_ms is not None and at >= end_ms:
            # 20/12/2026: l'audio del file era finito a 262 s ma Lyrion dichiarava 332 s e il player
            # continuava a contare. Le luci, ferme in fondo, sembravano in ritardo: il bridge
            # rileggeva il file da oltre la fine, non trovava audio e rinunciava. Il player e'
            # oltre la fine vera: la coda che resta non si mostra e non si rilegge nulla.
            if not src.finished:
                src.skip_rest()
                self._follow_log("audio di «%.40s» finito a %.1f s ma il player lo dice a %.1f s: "
                                 "luci ferme finche' non cambia brano" % (m["title"] or tid, end_ms / 1000.0,
                                                                         master_ms / 1000.0))
                self._follow["arm"] = None
            return
        # positivo = le luci devono mostrare un audio piu' vecchio di tanto: sono in ritardo
        offset = src.position_ms() - master_ms + self.cfg.player_delay_ms
        log.debug("segui %s: brano %s «%.40s» in %s, riportato %.2f s (durata %.1f), luci %.2f s %s, "
                  "buffer %.1f s, scarto %+d ms", label, tid, m["title"], m["mode"],
                  master_ms / 1000.0, m["duration"], src.position_ms() / 1000.0,
                  "che corrono" if src.playing else "ferme" + (", brano da rileggere" if src.failed else ""),
                  src.buffered_s(), int(offset))
        if m["mode"] == "pause":
            self._follow["arm"] = None
            if src.playing:
                src.pause()
            elif abs(offset) > RESUME_TOL_MS and cooled:   # posizione cambiata in pausa
                src.play(tid, at, start=False)
                self._follow["last_align"] = now
            return
        if not src.playing:                          # il player seguito e' ripartito
            if cast:
                # si parte solo quando la posizione riportata si e' mossa: prima il Chromecast sta
                # ancora riempiendo il suo buffer e non esce nessun audio
                if self._follow["arm"] is None:
                    self._follow["arm"] = master_ms
                self._follow["arm"] = min(self._follow["arm"], master_ms)
                if master_ms - self._follow["arm"] < CAST_START_MOVE_MS:
                    src.seek_pending(at)      # intanto il punto da cui partire resta quello riportato
                    return
                self._follow["arm"] = None
                src.seek_pending(at)      # si parte dal punto riportato adesso, non da quello di un giro fa
                offset = src.position_ms() - master_ms + self.cfg.player_delay_ms
            if abs(offset) > RESUME_TOL_MS:
                src.play(tid, at)
            else:
                src.resume()
            self._follow["last_align"] = now
            if cast:
                log.info("parte con %s da %.1f s", label, master_ms / 1000.0)
            return
        err = offset                                 # > 0: le luci sono in anticipo
        if cast:
            self._follow_cast(now, cooled, label, tid, at, master_ms, offset, m)
            return
        if abs(err) > RESEEK_MS and cooled:
            src.play(tid, at)
            self._follow["last_align"] = now
            self._follow_log("riallineato a %s (%+.1f s)" % (label, err / 1000.0))
        elif abs(err) > DEADBAND_MS and cooled:
            # correzione a scivolo, mai a salti: se le luci fossero congelate per l'errore e poi
            # fatte saltare avanti (hold/advance, fino alla v0.8.3), con un player che riporta il
            # tempo a scatti (telefono Android, 20/12/2026: da 0,78 a 1,31 s al secondo) uscivano
            # sette correzioni in 58 s, da 120 a 330 ms l'una: lampi doppi o mancanti
            src.slew(-err)                           # err > 0: luci in anticipo, rallentano
            self._follow["last_align"] = now

    # ------------------------------------------------- griglia sul brano intero
    def _grid_start(self, tid, title=""):
        """Il Segui ha caricato un brano: in background lo si analizza tutto (wledbridge.grid)
        e i battiti, da li' in poi, vengono dalla griglia invece che dall'inseguimento su 8 s.
        Senza numpy, o se l'analisi fallisce, restano i battiti del motore in tempo reale."""
        if _grid is None or not hasattr(self, "_grids"):   # nei test il Bridge nasce senza __init__
            return
        tid = str(tid)
        with self._grid_lock:
            if tid in self._grids or tid in self._grid_busy:
                return
            self._grid_busy.add(tid)
        threading.Thread(target=self._grid_analyze, args=(tid, title), name="grid-" + tid,
                         daemon=True).start()

    def _grid_analyze(self, tid, title):
        """L'analisi di un brano; finche' Lyrion non lo serve (brano appena partito) si riprova."""
        url = "%s/music/%s/download" % (self.cfg.lms_url, tid)
        g, error = None, ""
        for attempt in range(GRID_RETRIES + 1):
            try:
                g = _grid.analyze_source(url)
                break
            except Exception as e:                        # noqa: BLE001 - qualsiasi errore: niente griglia
                error = str(e)
                if attempt < GRID_RETRIES:
                    time.sleep(GRID_RETRY_S)
        with self._grid_lock:
            self._grid_busy.discard(tid)
            self._grids[tid] = g
            self._grids.move_to_end(tid)
            while len(self._grids) > GRID_CACHE:
                self._grids.popitem(last=False)
        if g is None:
            log.warning("griglia di %s non disponibile (%s): restano i battiti del motore in tempo reale",
                        title or tid, error[:160])
        elif g.rhythm < GRID_MIN_RHYTHM:
            log.info("griglia di %s: %.0f BPM, ritmo %.2f, brano senza ritmo stabile: non la uso",
                     title or tid, g.bpm, g.rhythm)
        else:
            log.info("griglia di %s: %.0f BPM, %d battuti, primo tempo dal basso, ritmo %.2f: in uso",
                     title or tid, g.bpm, len(g), g.rhythm)

    def _grid_at(self):
        """(griglia, posizione delle luci in secondi nel brano) quando nel Segui c'e' un brano con
        la griglia; altrimenti (None, None) e i battiti vengono dal motore in tempo reale."""
        if _grid is None or not hasattr(self, "_grids"):
            return None, None
        tid = self.follow.track
        if tid is None:
            return None, None
        with self._grid_lock:
            g = self._grids.get(tid)
        if g is None or not len(g) or g.rhythm < GRID_MIN_RHYTHM:
            return None, None
        return g, self.follow.position_ms() / 1000.0

    def _is_cast(self, target):
        """Player CastBridge (Chromecast): l'indirizzo inizia con uno dei prefissi configurati."""
        return str(target).lower().startswith(tuple(getattr(self.cfg, "cast_prefixes", ("cc:cc:",))))

    def _follow_cast(self, now, cooled, label, tid, at, master_ms, offset, m):
        """Regime di un player CastBridge: il riferimento e' l'orologio del bridge.

        La posizione riportata puo' solo tirare avanti le luci, e piano (slew): gli indietro
        fino a CAST_BACK_MS sono il dente di sega di Lyrion e non contano. Un salto vero (seek,
        brano rifatto) si segue solo dopo CAST_EVENT_POLLS giri consecutivi concordi, cosi' un
        valore che saltella non sposta le luci. Fine del brano: le luci erano arrivate in fondo
        e la posizione e' tornata vicino a zero, ma il modo resta "play" (visto il 19/12/2026
        per quasi tre minuti): le luci si fermano e aspettano, senza ricominciare da capo."""
        src = self.follow
        behind = -offset                         # > 0: la posizione riportata e' piu' avanti delle luci
        ahead = src.position_ms() - master_ms    # senza ritardo: quanto le luci sono oltre la posizione riportata
        kind = "forward" if behind > CAST_SEEK_MS else "back" if ahead > CAST_BACK_MS else None
        event = self._follow["event"]
        if kind is None:
            self._follow["event"] = None
            event = None
        elif event and event[0] == kind:
            event[1] += 1
        else:
            self._follow["event"] = [kind, 1, src.position_ms()]
            event = None
        log.debug("segui %s: luci %.2f s, riportato %.2f s (%+d ms)", label,
                  src.position_ms() / 1000.0, master_ms / 1000.0, -behind)
        if event and event[1] >= CAST_EVENT_POLLS:
            self._follow["event"] = None
            if event[0] == "back" and m["duration"] > 0 and master_ms < CAST_END_S * 1000.0 and \
                    event[2] >= (m["duration"] - END_GUARD_S) * 1000.0:
                self._follow_stop()
                self._follow["ended"] = tid
                log.info("fine del brano su %s: aspetto il prossimo", label)
            else:
                src.play(tid, at)
                self._follow["last_align"] = now
                self._follow_log("riallineato a %s (%+.1f s)" % (label, offset / 1000.0))
        elif behind > DEADBAND_MS and behind <= CAST_SEEK_MS and cooled:
            # la posizione riportata e' andata avanti a gradini: le luci lo recuperano in corsa
            src.slew(behind)
            self._follow["last_align"] = now
            if now - self._follow["slew_log"] >= CAST_SLEW_LOG_S:
                self._follow["slew_log"] = now
                log.info("segui %s: le luci guadagnano %d ms (%.0f%% del tempo)", label, int(behind),
                         (SLEW_RATE - 1.0) * 100)

    def _query_players(self):
        out, seen = [], set()
        for p in self.lms.players():
            if not p["connected"] or not p["isplayer"] or not p["name"] or not p["id"]:
                continue
            if p["id"].lower() == self.player.mac:
                continue                       # il player virtuale non si sceglie
            if p["model"] in self.cfg.exclude_models or self.cfg.exclude_players.search(p["name"]):
                continue
            label = p["name"]
            if label in seen:
                label = "%s (%s)" % (label, p["id"].replace(":", "")[-4:])
            seen.add(label)
            out.append((label, p["id"]))
        out.sort(key=lambda x: x[0].lower())
        return out

    def _poll_loop(self):
        next_players = 0.0
        next_sync = 0.0
        while self.running:
            try:
                now = time.monotonic()
                music = self._music_on()
                self._reconcile_player(music)
                if now >= next_players:
                    players = self._query_players()
                    self.players_cache = players
                    names = [p[0] for p in players]
                    if self.ha:
                        self.ha.set_players(players)
                    if names != self._logged_players:      # i player collegati, non il menu di HA
                        log.info("player Lyrion: %s", ", ".join(names) or "nessuno")
                        self._logged_players = names
                    next_players = now + self.cfg.poll_players
                if music and self.player.connected:
                    st = self.lms.now_playing(self.player.mac)
                    # in un gruppo di Lyrion gli eventi che lo riavviano sono vietati (slimproto.py)
                    self.player.synced = bool(st.get("sync_master"))
                else:
                    st = {"mode": "stop", "power": 0, "time": 0.0, "track_id": None}
                    self.player.synced = False
                if now >= next_sync:
                    next_sync = now + 1.0
                    self._sync_tick(now, music, st)
                mode, power = st["mode"], st["power"]       # in Segui e' lo stato del player seguito
                if (mode, power) != (self.mode, self.power):
                    who = "player seguito" if self.follow.engaged else "player virtuale"
                    log.info("%s: modalita' %s, alimentazione %s", who, mode, power)
                    self._head_music_gone(self.mode, mode)
                    self.mode, self.power = mode, power
                self._head_park_check(mode)        # ogni giro: la musica e' ferma da abbastanza?
            except LmsError as e:
                log.warning("Lyrion non raggiungibile: %s", e)
            except Exception:
                log.exception("errore nel polling")
            time.sleep(self.cfg.poll_status)

    # ------------------------------------------------------------- rendering
    def _send(self, frame):
        if self.wled is not None:
            self.wled.send(frame)

    def _head_music_gone(self, before, mode):
        """Pausa o stop: la testa sara' riportata pulita (reset) e restera' ferma, invece di
        continuare a girare al buio. Ma non subito: il reset dura 5 s e in quel tempo la testa
        non segue la musica, e Lyrion riporta pause di 2-3 s intorno a un avvio (visto il
        20/12/2026): se partisse subito, la testa resterebbe cieca mentre il brano e' gia'
        avanti. Quindi il reset si fissa a HEAD_PARK_DELAY secondi di distanza e si fa solo se
        la musica non riparte (_head_park_check). Nel profilo Manuale no: li' comanda Simone."""
        if mode == "play":
            self._head_park_at = 0.0            # riprende: niente reset, la testa e' dov'era
            return
        if mode not in ("pause", "stop") or before != "play":
            return
        self._head_park_at = time.monotonic() + HEAD_PARK_DELAY
        log.debug("testa: musica in %s: la riporto pulita fra %.0f s, se non riparte", mode, HEAD_PARK_DELAY)

    def _head_park_check(self, mode):
        """La musica e' ferma da abbastanza: la testa torna pulita (reset) e resta ferma.
        Nel profilo Manuale no: li' comanda Simone con i cursori."""
        at = getattr(self, "_head_park_at", 0.0)
        if not at or mode not in ("pause", "stop") or time.monotonic() < at:
            return
        self._head_park_at = 0.0
        if self.head is None or self.head_ha is None:
            return
        s = self.head_ha.state
        if not s["on"] or s["effect"] in ("Manuale", "Spenta"):
            return
        self.head.start_reset()
        self._head_manual = 0.0                 # il fotogramma del reset parte subito
        log.info("testa: musica ferma da %.0f s (%s), la riporto pulita e ferma (reset)", HEAD_PARK_DELAY, mode)

    def _sync_head(self):
        """Porta in Head cio' che dice Home Assistant: profilo, coppia Canale/Valore e cursori."""
        state = self.head_ha.state
        s = state if isinstance(state, dict) else vars(state)
        self.head.profile = s["effect"]
        self.head.manual = (s["channel"], s["value"])
        self.head.set_manual([s.get("ch%d" % ch, 0) for ch in range(1, self.head.n + 1)])

    def _head_frame(self, fx):
        """Un fotogramma di musica: la testa (se accesa in HA) riceve i suoi canali."""
        if self.head_udp is None or self.head_ha is None:
            return
        if not self.head_ha.state["on"]:
            self._head_blackout()
            return
        self._sync_head()
        self.head_udp.send(self.head.render(fx, 1.0 / self.cfg.fps))
        self._head_last = time.monotonic()

    def _head_blackout(self):
        """Testa spenta o niente musica. Con il profilo Manuale i canali si mandano lo
        stesso, 25 volte al secondo: serve a provare i canali sulla testa a musica ferma.
        Con gli altri profili per un secondo e mezzo si manda il nero (basta che ne arrivi
        qualcuno), poi si tace: senza pacchetti l'ESP32 spegne da solo."""
        if self.head_udp is None or self.head_ha is None:
            return
        now = time.monotonic()
        state = self.head_ha.state
        s = state if isinstance(state, dict) else vars(state)
        manuale = s["on"] and s["effect"] == "Manuale"
        resetting = s["on"] and self.head.reset_left > 0.0     # il Reset vale con ogni profilo
        if manuale or resetting:
            if now - self._head_manual >= 0.8 / self.cfg.fps:
                self._sync_head()
                self.head_udp.send(self.head.render(self.renderer.analyzer.fx, 1.0 / self.cfg.fps))
                self._head_manual = now
                self._head_last = 0.0
            return
        if self._head_last <= 0.0:
            return
        if now - self._head_last < 1.5:
            self.head_udp.send(self.head.blackout())
        else:
            self._head_last = 0.0

    def _status_text(self, active):
        if active:
            return "Riproduce"
        if not self._music_on():
            return "Spento"
        if not self.player.connected:
            return "Collegamento"
        if self.power == 0:
            return "Spento in Lyrion"
        if self._sync_on() and self._player_id(self._selection()) is None:
            return "In attesa del player"    # nessuna scelta, o il player scelto non e' collegato
        if self.mode == "pause":
            return "In pausa"
        if self.mode == "stop":
            return "Fermo"
        # in riproduzione un fotogramma puo' mancare (brano che si carica, orologio in attesa):
        # per meno di STATUS_GRACE_S lo Stato non cambia
        if self._last_frame is not None and time.monotonic() - self._last_frame < STATUS_GRACE_S:
            return "Riproduce"
        return "Collegamento"

    def _publish(self, text, level):
        if self.ha:
            self.ha.status(text, level)
        if self.probe_sink is not None and level is not None:
            self.probe_sink.append((text, level))

    def _render_loop(self):
        period = 1.0 / self.cfg.fps
        hop = self.renderer.hop
        fade = 0.0
        last = None
        last_pub = 0.0
        last_text = None
        next_t = time.monotonic()
        while self.running:
            with self.source_lock:
                src = self.source if self._music_on() else None
            grid, pos = self._grid_at()                # la posizione si prende prima di leggere l'hop
            frame = fx = None
            if src is not None:
                samples = self._read_hop(hop, src)
                if samples is not None:
                    if self.ha:
                        state, _ = self.ha.snapshot()
                        effect, mirror = state["effect"], state["mirror"]
                    else:
                        effect, mirror = self.cfg.probe_effect, self.cfg.probe_mirror
                    try:
                        frame, fx = self.renderer.frame(samples, effect, mirror, grid, pos)
                    except Exception:
                        # un errore nell'analisi non deve fermare le luci: si salta il fotogramma
                        self._render_errors += 1
                        if self._render_errors == 1 or self._render_errors % 200 == 0:
                            log.exception("errore nell'analisi (fotogrammi saltati: %d)", self._render_errors)
                    if frame is not None:
                        last, fade = frame, 1.0
                    self.frames += 1
                    self._last_frame, self._last_level = time.monotonic(), fx.level
            if frame is not None:
                self._send(frame)
                self._head_frame(fx)
            elif last is not None and fade > 0.0:
                fade -= period / FADE_SECONDS
                self._send(self.renderer.scaled(last, max(0.0, fade)))
                if fade <= 0.0:
                    last = None
            if frame is None:
                self._head_blackout()
            now = time.monotonic()
            if self._trace_at <= 0.0 or now - self._trace_at >= 5.0:
                self._trace_at = now
                hs = self.head_ha.state if self.head_ha is not None else None
                hs = hs if isinstance(hs, dict) or hs is None else vars(hs)
                log.debug("luci: fotogrammi %d, ultimo %s fa, griglia %s, posizione %s, battito %s "
                          "forza %.2f in battuta %s, bpm %.1f ritmo %.2f, testa %s profilo %s reset %.1f",
                          self.frames, ("%.2f s" % (now - self._last_frame)) if self._last_frame else "mai",
                          "si" if grid is not None else "no", ("%.2f s" % pos) if pos is not None else "-",
                          "si" if fx is not None and fx.beat else "no",
                          fx.beat_strength if fx is not None else 0.0,
                          fx.beat_pos if fx is not None else "-", fx.bpm if fx is not None else 0.0,
                          fx.rhythm if fx is not None else 0.0,
                          (hs or {}).get("on"), (hs or {}).get("effect"),
                          getattr(self.head, "reset_left", 0.0))
            text = self._status_text(fx is not None)
            level = fx.level if fx is not None else None
            if level is None and text == "Riproduce" and self.ha:
                level = self._last_level    # fotogramma mancante: il Livello resta quello che era
            if text != last_text or now - last_pub >= STATUS_EVERY:
                self._publish(text, level)
                last_text, last_pub = text, now
            next_t += period
            delay = next_t - time.monotonic()
            if delay < -1.0:
                next_t = time.monotonic()
            elif delay > 0.0:
                time.sleep(delay)

    # ------------------------------------------------------------- avvio
    def run(self, seconds=None):
        self.running = True
        log.info("griglia sul brano intero: %s", "attiva (numpy)" if _grid is not None
                 else "non disponibile (manca numpy): restano i battiti del motore in tempo reale")
        if self.mqtt is not None:
            self.mqtt.start()
        threading.Thread(target=self._poll_loop, name="poll", daemon=True).start()
        if seconds is None:
            signal.signal(signal.SIGTERM, self._stop_signal)
            signal.signal(signal.SIGINT, self._stop_signal)
            self._render_loop()
        else:
            rt = threading.Thread(target=self._render_loop, name="render", daemon=True)
            rt.start()
            time.sleep(seconds)
            self.running = False
            rt.join(timeout=3)
        self.shutdown()

    def _stop_signal(self, *_):
        log.info("arresto richiesto")
        self.running = False

    def shutdown(self):
        self.running = False
        self._leave_group()
        self.player.stop()
        self.follow.stop()
        if self.head_udp is not None:            # la testa resta spenta
            for _ in range(3):
                self.head_udp.send(self.head.blackout())
            self.head_udp.close()
        with self.source_lock:
            if isinstance(self.source, AudioStream):
                self.source.stop()


def ascii_bars(values, width=16):
    blocks = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
    return "".join(blocks[min(len(blocks) - 1, int(v * (len(blocks) - 1)))] for v in values[:width])


def probe(cfg, seconds, player, file_path, effect, mirror, to_wled):
    """Modalita' diagnostica: nessun MQTT, LED solo se richiesto."""
    cfg.mqtt_host = ""
    if not to_wled:
        cfg.wled_host = ""
    cfg.probe_effect = effect or cfg.default_effect
    cfg.probe_mirror = mirror
    b = Bridge(cfg)
    b.probe_sink = []
    src = b.source
    if file_path:
        src = AudioStream(file_path, target_s=0.6, max_s=4.0)
        with b.source_lock:
            b.source = src
        b.force_player = file_path
        src.start()
    else:
        b.force_player = player or ""
    log.info("PROBE %d s: sorgente=%s effetto=%s specchio=%s wled=%s", seconds,
             file_path or ("player virtuale" + (" sincronizzato con " + player if player else " da solo")),
             cfg.probe_effect, mirror, bool(b.wled))
    t0 = time.monotonic()
    cpu0 = time.process_time()
    beats = [0]                      # i battiti si contano su ogni fotogramma, non una volta al secondo
    real_frame = b.renderer.frame

    def counting_frame(samples, effect, mirror, *rest):     # rest: eventuali griglia e posizione
        frame, fx = real_frame(samples, effect, mirror, *rest)
        if fx.beat:
            beats[0] += 1
        return frame, fx

    b.renderer.frame = counting_frame
    last_sec = -1
    b._status_text = lambda active: "Riproduce"
    rt = threading.Thread(target=b._render_loop, name="render", daemon=True)
    b.running = True
    if not file_path:
        threading.Thread(target=b._poll_loop, name="poll", daemon=True).start()
    rt.start()
    fx = b.renderer.analyzer.fx
    while time.monotonic() - t0 < seconds:
        time.sleep(0.2)
        sec = int(time.monotonic() - t0)
        if sec != last_sec:
            last_sec = sec
            buf = ("%.2fs" % src.buffered_s()) if hasattr(src, "buffered_s") else src.buffered()
            log.info("t=%2ds frames=%4d buf=%-6s level=%.2f bass=%.2f mid=%.2f treble=%.2f "
                     "cent=%.2f bpm=%5.1f ritmo=%.2f batt=%d |%s|", sec, b.frames, buf,
                     fx.level, fx.bass, fx.mid, fx.treble, fx.centroid, fx.bpm, fx.rhythm,
                     beats[0], ascii_bars(fx.spec))
    b.shutdown()
    rt.join(timeout=3)
    wall = time.monotonic() - t0
    if wall > 0:
        log.info("PROBE: CPU usata dal processo (ffmpeg compreso): %.0f ms per secondo d'audio",
                 (time.process_time() - cpu0) / wall * 1000.0)
    return b.frames


def main(argv=None):
    ap = argparse.ArgumentParser(description="Lyrion -> WLED bridge")
    ap.add_argument("--probe", type=int, default=0, metavar="SECONDI",
                    help="modalita' diagnostica: analizza per N secondi (senza MQTT)")
    ap.add_argument("--probe-file", metavar="FILE",
                    help="con --probe: analizza un file audio invece del player virtuale")
    ap.add_argument("--player",
                    help="con --probe: nome (o frazione) del player Lyrion a cui sincronizzarsi "
                         "per la prova (se sta suonando Lyrion lo riavvia per un istante)")
    ap.add_argument("--effect", choices=EFFECT_NAMES, help="con --probe: profilo o effetto da usare")
    ap.add_argument("--mirror", action="store_true", help="con --probe: effetto a specchio")
    ap.add_argument("--wled", action="store_true", help="con --probe: invia davvero al WLED")
    ap.add_argument("--no-mqtt", action="store_true", help="avvia senza MQTT/HA (test)")
    args = ap.parse_args(argv)
    cfg = Config()
    logging.basicConfig(level=cfg.log_level,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("lms-wled-bridge v%s avvio", VERSION)
    if args.probe:
        frames = probe(cfg, args.probe, args.player, args.probe_file, args.effect,
                       args.mirror, args.wled)
        log.info("PROBE finita: %d fotogrammi", frames)
        return 0
    if args.no_mqtt:
        cfg.mqtt_host = ""
    Bridge(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
