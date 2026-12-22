"""Comandi e stati in Home Assistant via MQTT discovery.

Il bridge espone un dispositivo "LED Fuoco" con:
  switch  Musica     on/off della reazione alla musica
  switch  Sync       acceso: il player virtuale segue il player scelto; spento: autonomo
  select  Effetto    i profili a ritmo (Auto, Ritmo, Party) e poi gli effetti (EFFECT_NAMES)
  select  Player     "Nessuno" + i player visti da Lyrion (elenco aggiornato da solo; il player
                      scelto resta anche da scollegato: quando torna lo si segue di nuovo)
  switch  Specchio   effetto dal centro verso le due estremita'
  sensor  Stato      Spento / In attesa / In pausa / Riproduce / Collegamento
  sensor  Livello    loudness 0..100 (diagnostica)
"""
import json
import logging
import threading
import time

log = logging.getLogger("wled-bridge.ha")

NO_PLAYER = "Nessuno"
VERSION = "0.6.2"
DELAY_MIN_MS, DELAY_MAX_MS = -1000, 2000     # «Ritardo luci» in Home Assistant: negativo = anticipo
RESET_CHANNEL = 17                            # il canale del reset non ha un cursore


class HaBridge:
    KEYS = ("music", "sync", "effect", "player", "mirror", "delay")

    def __init__(self, mqtt, base="lms-wled-bridge", discovery_prefix="homeassistant",
                 device_name="LED Fuoco", effect_names=None, on_command=None, version="",
                 gone_seconds=30.0, sync_default=False, delay_ms=0):
        self.mqtt = mqtt
        self.base = base.rstrip("/")
        self.prefix = discovery_prefix.rstrip("/")
        self.on_command = on_command
        self.version = version or VERSION
        self.effect_names = list(effect_names or [])
        self.state = {"music": False, "sync": bool(sync_default),
                      "effect": self.effect_names[0] if self.effect_names else "",
                      "player": NO_PLAYER, "mirror": False, "delay": int(round(float(delay_ms)))}
        self.players = []            # [(label, player_id)] come lo vede HA (menu Player)
        self._players_sig = None
        self._missing_since = {}    # label -> primo istante in cui manca da Lyrion
        self.gone_seconds = float(gone_seconds)   # quanto resta in elenco un player sparito
        self._waiting = False       # a log: il player scelto e' scollegato da oltre gone_seconds
        self._status = None
        self._level = None
        self._lock = threading.RLock()
        self.device = {
            "identifiers": ["lms-wled-bridge"],
            "name": device_name,
            "manufacturer": "Simone AI",
            "model": "lms-wled-bridge",
            "sw_version": self.version,
        }

    # ------------------------------------------------------------------ topic
    def topic_cmd(self, key):
        return "%s/%s/set" % (self.base, key)

    def topic_state(self, key):
        return "%s/%s/state" % (self.base, key)

    @property
    def availability(self):
        return self.base + "/availability"

    @property
    def will(self):
        return (self.availability, "offline", True)

    def attach(self):
        """Sottoscrive i comandi e gli stati (retained) per ripartire da dove si era."""
        for key in self.KEYS:
            self.mqtt.subscribe(self.topic_cmd(key))
            self.mqtt.subscribe(self.topic_state(key))

    # --------------------------------------------------------------- discovery
    def _entity(self, component, suffix, cfg):
        cfg = dict(cfg)
        cfg["unique_id"] = "lms-wled-bridge-" + suffix
        cfg["availability_topic"] = self.availability
        cfg["device"] = self.device
        return json.dumps(cfg, ensure_ascii=False)

    def announce(self, only=None):
        with self._lock:
            self._announce(only)

    def _announce(self, only=None):
        m = self.mqtt
        d = self.prefix
        onoff = {"payload_on": "ON", "payload_off": "OFF", "state_on": "ON", "state_off": "OFF",
                 "retain": True}
        entities = {
            "music": ("switch", self._entity("switch", "music", dict(
                onoff, name="Musica", state_topic=self.topic_state("music"),
                command_topic=self.topic_cmd("music"), icon="mdi:music-note-eighth"))),
            "sync": ("switch", self._entity("switch", "sync", dict(
                onoff, name="Sync", state_topic=self.topic_state("sync"),
                command_topic=self.topic_cmd("sync"), icon="mdi:link-variant"))),
            "effect": ("select", self._entity("select", "effect", dict(
                name="Effetto", state_topic=self.topic_state("effect"),
                command_topic=self.topic_cmd("effect"), options=self.effect_names,
                retain=True, icon="mdi:palette-swatch-variant"))),
            "player": ("select", self._entity("select", "player", dict(
                name="Player", state_topic=self.topic_state("player"),
                command_topic=self.topic_cmd("player"),
                options=[NO_PLAYER] + [p[0] for p in self.players],
                retain=True, icon="mdi:speaker-wireless"))),
            "mirror": ("switch", self._entity("switch", "mirror", dict(
                onoff, name="Specchio", state_topic=self.topic_state("mirror"),
                command_topic=self.topic_cmd("mirror"), icon="mdi:flip-horizontal",
                entity_category="config"))),
            "delay": ("number", self._entity("number", "delay", {
                "name": "Ritardo luci", "state_topic": self.topic_state("delay"),
                "command_topic": self.topic_cmd("delay"), "min": DELAY_MIN_MS, "max": DELAY_MAX_MS,
                "step": 10, "mode": "box", "unit_of_measurement": "ms", "retain": True,
                "icon": "mdi:timer-outline", "entity_category": "config"})),
            "status": ("sensor", self._entity("sensor", "status", {
                "name": "Stato", "state_topic": self.base + "/status",
                "icon": "mdi:information-outline"})),
            "level": ("sensor", self._entity("sensor", "level", {
                "name": "Livello", "state_topic": self.base + "/level",
                "unit_of_measurement": "%", "state_class": "measurement",
                "entity_category": "diagnostic", "icon": "mdi:volume-high"})),
        }
        for key, (component, payload) in entities.items():
            if only and key not in only:
                continue
            m.publish("%s/%s/lms-wled-bridge/%s/config" % (d, component, key), payload,
                      retain=True)

    # ---------------------------------------------------------------- players
    def set_players(self, players):
        """players: [(label, player_id)] dall'ultima lettura di Lyrion.

        Un player che sparisce resta nel menu per gone_seconds: i player di Lyrion si
        scollegano e ricollegano per pochi secondi e non va rifatto il menu ogni volta.
        Se torna indietro prima della scadenza non succede nulla.
        Il player scelto non viene mai tolto: oltre gone_seconds ci resta senza id (scollegato)
        finche' non torna - e si torna a seguirlo - o non se ne sceglie un altro."""
        now = time.monotonic()
        with self._lock:
            seen = [p[0] for p in players]
            for name in list(self._missing_since):
                if name in seen:
                    del self._missing_since[name]
            for p in self.players:
                if p[0] not in seen and p[0] not in self._missing_since:
                    self._missing_since[p[0]] = now
            sel = self.state["player"]
            keep, waiting = [], False
            for p in self.players:
                if p[0] in seen:
                    continue
                gone = now - self._missing_since[p[0]]
                if p[0] == sel and gone >= self.gone_seconds:
                    keep.append((p[0], None))       # scelto ma scollegato: lo si ricorda
                    waiting = True
                elif gone < self.gone_seconds:
                    keep.append(p)
            merged = sorted(list(players) + keep, key=lambda x: x[0].lower())
            sig = tuple(p[0] for p in merged)
            self.players = merged
            if sig != self._players_sig:
                self._players_sig = sig
                self.announce(only=("player",))
            if waiting and not self._waiting:
                log.info("player scelto '%s' non e' collegato a Lyrion: resto in attesa, "
                         "le luci riprendono quando torna", sel)
            self._waiting = waiting

    def player_id(self, label):
        with self._lock:
            for name, pid in self.players:
                if name == label:
                    return pid
        return None

    def snapshot(self):
        """Copia coerente di stati e player (letta dai thread del bridge)."""
        with self._lock:
            return dict(self.state), list(self.players)

    # ------------------------------------------------------------------ stato
    @staticmethod
    def _text(key, value):
        if key in ("music", "sync", "mirror"):
            return "ON" if value else "OFF"
        return str(value)

    @staticmethod
    def _parse(key, text):
        t = text.decode("utf-8", "replace").strip() if isinstance(text, bytes) else str(text).strip()
        if key in ("music", "sync", "mirror"):
            return t.upper() in ("ON", "TRUE", "1", "PAYLOAD_ON")
        if key == "delay":
            try:
                return max(DELAY_MIN_MS, min(DELAY_MAX_MS, int(round(float(t)))))
            except ValueError:
                return None                        # spazzatura: si ignora
        return t

    def set(self, key, value, publish=True):
        """Aggiorna uno stato e (di default) lo pubblica retained."""
        with self._lock:
            value = self._parse(key, value)
            if self.state.get(key) == value:
                return False
            self.state[key] = value
            if publish:
                self.mqtt.publish(self.topic_state(key), self._text(key, value), retain=True)
            return True

    def publish_states(self):
        with self._lock:
            for key in self.KEYS:
                self.mqtt.publish(self.topic_state(key), self._text(key, self.state[key]), retain=True)
        # dopo una (ri)connessione i sensori di stato vanno ripubblicati anche
        # se il testo non e' cambiato: il publish precedente poteva essere caduto
        self._status = None
        self._level = -1

    def _dispatch(self, key, value):
        if self.on_command:
            try:
                self.on_command(key, value)
            except Exception as e:
                log.exception("on_command(%s): %s", key, e)

    def on_message(self, topic, payload):
        parts = topic.split("/")
        if len(parts) != 3 or parts[0] != self.base or parts[1] not in self.KEYS:
            return
        key, kind = parts[1], parts[2]
        value = self._parse(key, payload)
        if value is None:
            log.warning("comando non valido su %s: %r", topic, payload)
            return
        if key == "effect" and value not in self.effect_names:
            log.warning("effetto sconosciuto '%s'", value)
            return
        if key == "player" and value != NO_PLAYER and not self.player_id(value):
            if kind == "state":
                # il nostro stato retained nomina un player fuori dall'elenco: bridge appena
                # avviato (elenco non ancora letto, player scollegato). E' il player scelto:
                # lo si ricorda, e quando si collega lo si segue di nuovo
                with self._lock:
                    if not any(p[0] == value for p in self.players):
                        self.players = sorted(self.players + [(value, None)],
                                              key=lambda x: x[0].lower())
                        self._players_sig = tuple(p[0] for p in self.players)
                        # il menu di Home Assistant si allarga subito; lo stato arriva dopo
                        # le opzioni nuove (un valore fuori dal menu non viene mostrato)
                        self.announce(only=("player",))
                        self.mqtt.publish(self.topic_state("player"), value, retain=True)
                        log.info("ricordo il player scelto '%s': non e' collegato a Lyrion", value)
            else:
                # capita dopo una riconnessione MQTT: arriva un comando retained che nomina un
                # player nel frattempo sparito. Si ignora: lo stato vero e' quello pubblicato.
                log.info("player '%s' non e' piu' nell'elenco: comando ignorato", value)
                return
        changed = self.set(key, value, publish=(kind == "set"))
        if kind == "set":
            self._dispatch(key, value)
        elif changed:
            self._dispatch(key, value)

    def status(self, text, level=None):
        """Aggiorna i sensori Stato e Livello; il valore viene ricordato solo
        quando il publish riesce (altrimenti verra' riprovato al prossimo giro)."""
        if text != self._status:
            if self.mqtt.publish(self.base + "/status", text, retain=True):
                self._status = text
        # senza livello (spento, in pausa, senza player) si pubblica 0: HA ignora i
        # payload vuoti (e un retained vuoto viene solo cancellato dal broker)
        lv = 0 if level is None else int(round(max(0.0, min(1.0, level)) * 100))
        if lv != self._level:
            if self.mqtt.publish(self.base + "/level", str(lv), retain=True):
                self._level = lv


class HeadHa:
    """Comandi e stati in Home Assistant per la testa mobile (dispositivo "Testa Luci"):
      switch  Accesa     on/off                      (switch.testa_luci_accesa)
      select  Effetto    uno dei profili in PROFILE_NAMES (wledbridge/head.py)
                                                          (select.testa_luci_effetto)
      number  Canale     1..22 e number Valore 0..255, per il profilo Manuale: con quello si
                          verificano i canali DMX sulla testa, uno alla volta
                                                          (number.testa_luci_canale, number.testa_luci_valore)
      number  Canale N   0..255, un cursore per ogni canale DMX tranne il 17 (dalla v0.3.2; 22 canali dalla v0.3.4): con
                          quelli si tengono accesi piu' canali insieme, nel profilo Manuale
                                                          (number.testa_luci_canale_1 ... number.testa_luci_canale_22)
      button  Reset      canale 17 a 255 per 5 secondi, con la testa accesa e qualunque
                          profilo                                (button.testa_luci_reset);
                          azzera anche i cursori, cosi' la testa riparte pulita
    """

    def __init__(self, mqtt, base="lms-wled-bridge", discovery_prefix="homeassistant", profiles=None,
                 on_command=None, version="", availability=None, max_channel=22, channels=22):
        self.mqtt = mqtt
        self.root = base.rstrip("/")
        self.base = self.root + "/head"
        self.prefix = discovery_prefix.rstrip("/")
        self.availability = availability or (self.root + "/availability")
        self.on_command = on_command
        self.profiles = list(profiles or [])
        self.max_channel = int(max_channel)
        self.channels = int(channels)        # canali DMX della testa
        self.sliders = [ch for ch in range(1, self.channels + 1) if ch != RESET_CHANNEL]
        self.state = {"on": False, "effect": self.profiles[0] if self.profiles else "Spenta",
                      "channel": 1, "value": 0}
        for ch in self.sliders:
            self.state["ch%d" % ch] = 0
        self.device = {
            "identifiers": ["lms-wled-bridge-head"],
            "name": "Testa Luci",
            "manufacturer": "Simone AI",
            "model": "lms-wled-bridge testa mobile (ESP32 -> DMX512)",
            "sw_version": version,
        }

    def topic_cmd(self, key):
        return "%s/%s/set" % (self.base, key)

    def topic_state(self, key):
        return "%s/%s/state" % (self.base, key)

    def attach(self):
        """Sottoscrive i comandi e gli stati (retained) per ripartire da dove si era."""
        for key in self.state:
            self.mqtt.subscribe(self.topic_cmd(key))
            self.mqtt.subscribe(self.topic_state(key))
        self.mqtt.subscribe(self.topic_cmd("reset"))     # il pulsante Reset non ha uno stato

    def announce(self):
        """Pubblica la discovery MQTT (gli stati li ripubblica il bridge subito dopo)."""
        onoff = {"payload_on": "ON", "payload_off": "OFF", "state_on": "ON", "state_off": "OFF",
                 "retain": True}

        def entity(component, key, cfg):
            cfg = dict(cfg)
            cfg["unique_id"] = "lms-wled-bridge-head-" + key
            cfg["availability_topic"] = self.availability
            cfg["device"] = self.device
            return json.dumps(cfg, ensure_ascii=False)

        def number(name, key, lo, hi, icon):
            return {
                "name": name, "state_topic": self.topic_state(key),
                "command_topic": self.topic_cmd(key),
                "min": lo, "max": hi, "step": 1, "mode": "box", "retain": True,
                "icon": icon, "entity_category": "config"}

        sliders = []
        for ch in self.sliders:
            key = "ch%d" % ch
            cfg = number("Canale %d" % ch, key, 0, 255, "mdi:tune-variant")
            cfg["mode"] = "slider"
            cfg.pop("entity_category", None)
            sliders.append(("number", key, entity("number", key, cfg)))
        reset = {"name": "Reset", "command_topic": self.topic_cmd("reset"),
                 "payload_press": "PRESS", "icon": "mdi:restart"}
        entities = [
            ("switch", "on", entity("switch", "on", dict(
                onoff, name="Accesa", state_topic=self.topic_state("on"),
                command_topic=self.topic_cmd("on"), icon="mdi:spotlight"))),
            ("select", "effect", entity("select", "effect", {
                "name": "Effetto", "state_topic": self.topic_state("effect"),
                "command_topic": self.topic_cmd("effect"), "options": self.profiles,
                "retain": True, "icon": "mdi:spotlight-beam"})),
            ("number", "channel", entity("number", "channel",
                                         number("Canale", "channel", 1, self.max_channel,
                                                "mdi:tune-variant"))),
            ("number", "value", entity("number", "value",
                                       number("Valore", "value", 0, 255, "mdi:knob"))),
            *sliders,
            ("button", "reset", entity("button", "reset", reset)),
        ]
        # in Home Assistant l'identificatore nasce dal nome del dispositivo e dal nome
        # dell'entita': switch.testa_luci_accesa, select.testa_luci_effetto,
        # number.testa_luci_canale e number.testa_luci_valore
        # ...number.testa_luci_canale_1 ... _16 (cursori) e button.testa_luci_reset
        names = {"on": "accesa", "effect": "effetto", "channel": "canale", "value": "valore",
                 "reset": "reset"}
        for ch in self.sliders:
            names["ch%d" % ch] = "canale-%d" % ch
        for component, key, payload in entities:
            self.mqtt.publish("%s/%s/testa-luci/%s/config"
                              % (self.prefix, component, names[key]), payload, retain=True)

    def clear_channels(self):
        """Azzera i cursori (e la vecchia coppia Valore): dopo il Reset la testa riparte pulita."""
        for ch in self.sliders:
            self.state["ch%d" % ch] = 0
        self.state["value"] = 0
        self.publish_states()

    def publish_states(self):
        for key in self.state:
            self.mqtt.publish(self.topic_state(key), self._text(key, self.state[key]), retain=True)

    @staticmethod
    def _text(key, value):
        if key == "on":
            return "ON" if value else "OFF"
        return str(value)

    def _parse(self, key, text):
        t = text.decode("utf-8", "replace").strip() if isinstance(text, bytes) else str(text).strip()
        if key == "on":
            return t.upper() in ("ON", "TRUE", "1", "PAYLOAD_ON")
        if key == "effect":
            return t
        try:
            v = int(round(float(t)))
        except ValueError:
            return None
        if key == "channel":
            return max(1, min(self.max_channel, v))
        return max(0, min(255, v))

    def on_message(self, topic, payload):
        parts = topic.split("/")
        if len(parts) == 4 and parts[:3] == [self.root, "head", "reset"] and parts[3] == "set":
            if self.on_command:
                try:
                    self.on_command("reset", 1)
                except Exception as e:
                    log.exception("on_command testa (reset): %s", e)
            return
        if len(parts) != 4 or parts[0] != self.root or parts[1] != "head" or parts[2] not in self.state:
            return
        key, kind = parts[2], parts[3]
        value = self._parse(key, payload)
        if value is None or (key == "effect" and value not in self.profiles):
            log.warning("comando della testa non valido su %s: %r", topic, payload)
            return
        changed = self.state[key] != value
        self.state[key] = value
        if kind == "set":
            self.mqtt.publish(self.topic_state(key), self._text(key, value), retain=True)
        if changed and self.on_command:
            try:
                self.on_command(key, value)
            except Exception as e:
                log.exception("on_command testa (%s): %s", key, e)
