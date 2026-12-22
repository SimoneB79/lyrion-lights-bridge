"""Configurazione da variabili d'ambiente."""
import os
import re
from urllib.parse import urlparse


class Config:
    def __init__(self, env=None):
        env = env if env is not None else os.environ

        def get(key, default=""):
            v = env.get(key)
            return default if v is None else v

        self.lms_url = get("LMS_URL", "http://192.168.0.10:9000").rstrip("/")
        self.lms_host = get("LMS_HOST") or urlparse(self.lms_url).hostname or "192.168.0.10"
        self.lms_slimproto_port = int(get("LMS_SLIMPROTO_PORT", "3483"))
        self.mqtt_host = get("MQTT_HOST", "192.168.0.10")
        self.mqtt_port = int(get("MQTT_PORT", "1883"))
        self.mqtt_user = get("MQTT_USER", "")
        self.mqtt_pass = get("MQTT_PASS", "")
        self.mqtt_base = get("MQTT_BASE", "lms-wled-bridge")
        self.discovery_prefix = get("DISCOVERY_PREFIX", "homeassistant")
        self.wled_host = get("WLED_HOST", "192.168.0.142")
        self.wled_port = int(get("WLED_UDP_PORT", "21324"))
        self.led_count = int(get("LED_COUNT", "31"))
        self.fps = int(get("FPS", "25"))
        self.poll_players = float(get("POLL_PLAYERS_SECONDS", "3"))
        self.poll_status = float(get("POLL_STATUS_SECONDS", "1"))
        # un player che sparisce da Lyrion resta nel menu per tanti secondi (i player si
        # scollegano e ricollegano per pochi secondi: non si rifà il menu a ogni colpo)
        self.player_gone_seconds = float(get("PLAYER_GONE_SECONDS", "30"))
        # player da non mostrare nel menu (le telecamere del bridge non sono sorgenti audio)
        self.exclude_players = re.compile(get("EXCLUDE_PLAYERS", r"^(CAM\d+)$"))
        self.exclude_models = [m for m in get("EXCLUDE_MODELS", "reolink-bridge").split(",") if m]
        # player CastBridge (Chromecast): la posizione che Lyrion riporta per loro non e' un
        # orologio (misura del 19/12/2026: salta indietro di ~0,7 s e torna avanti a gradini), quindi
        # nel Segui il bridge segue il proprio orologio. Si riconoscono dal prefisso dell'indirizzo
        self.cast_prefixes = tuple(p.strip().lower() for p in
                                   get("CAST_PLAYER_PREFIXES", "cc:cc:").split(",") if p.strip())
        self.default_effect = get("DEFAULT_EFFECT", "Auto")
        self.log_level = get("LOG_LEVEL", "INFO").upper()
        # effetto e specchio quando non c'e' Home Assistant (modalita' --probe, --no-mqtt)
        self.probe_effect = self.default_effect
        self.probe_mirror = False
        # player virtuale: come il bridge si presenta a Lyrion (MAC 02:... = assegnato
        # localmente; 01..03 sono le telecamere di lms-cam-bridge)
        self.player_name = get("PLAYER_NAME", "LED Fuoco")
        self.player_mac = get("PLAYER_MAC", "02:00:00:0d:04:04").lower()
        self.player_buffer_s = float(get("PLAYER_BUFFER_SECONDS", "20"))
        # ritardo fisso delle luci rispetto allo stream, per tararle sull'audio del master
        self.player_delay_ms = float(get("PLAYER_DELAY_MS", "0"))
        # al primo avvio Sync e' spento: il bridge non tocca i gruppi di Lyrion finche'
        # non lo si accende (poi lo stato resta in Home Assistant)
        self.sync_default = get("SYNC_DEFAULT", "0").strip().lower() not in ("0", "off", "no", "false")
        # come Sync segue il player scelto: "follow" = il player virtuale suona da solo lo stesso
        # brano alla stessa posizione (per i player Chromecast/CastBridge, che in un gruppo di
        # Lyrion si fermano); "lyrion" = vero gruppo di sync di Lyrion (va bene per squeezelite)
        self.sync_mode = (get("SYNC_MODE", "follow").strip().lower() or "follow")
        # testa mobile (ESP32 -> DMX512): spenta finche' non si mette qui il suo indirizzo
        self.head_host = get("HEAD_HOST", "")
        self.head_port = int(get("HEAD_UDP_PORT", "21326"))
        self.head_channels = int(get("HEAD_CHANNELS", "22"))

    @property
    def mqtt_enabled(self):
        return bool(self.mqtt_host)

    @property
    def wled_enabled(self):
        return bool(self.wled_host)

    @property
    def head_enabled(self):
        return bool(self.head_host)
