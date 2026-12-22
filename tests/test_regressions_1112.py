"""Regressioni dell'11/12/2026, trovate nei log e nello storico di HA del bridge in esercizio:
- Stato e Livello che ballavano tra "Riproduce" e "Collegamento" circa 6 volte al secondo;
- in modalità Segui un fotogramma su quattro saltava (in HA circa 100 cambi di stato in 8,6 s);
- il player scelto che si scollegava da Lyrion veniva dimenticato (tornava "Nessuno")."""
import json
import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import Bridge, STATUS_GRACE_S                      # noqa: E402
from fake_lms import FakeLms, MASTER, wav_pcm                  # noqa: E402
from test_wled_lms_ha import FakeMqtt                          # noqa: E402
from wledbridge import ha as ha_mod                            # noqa: E402
from wledbridge.config import Config                           # noqa: E402
from wledbridge.follow import FollowSource                     # noqa: E402

HOP = 320          # 40 ms a 8 kHz: il fotogramma a 25 fps


class StatusTest(unittest.TestCase):
    """Lo Stato non dipende dal singolo fotogramma."""

    def make(self, mode="play", player="Salotto"):
        b = Bridge.__new__(Bridge)                 # senza __init__: niente MQTT, niente ffmpeg
        b.force_player = None
        b.ha = types.SimpleNamespace(
            snapshot=lambda: ({"music": True, "sync": True, "player": player}, []),
            player_id=lambda label: {"Salotto": "aa"}.get(label))
        b.player = types.SimpleNamespace(connected=True)
        b.mode, b.power = mode, 1
        b._last_frame, b._last_level = None, None
        return b

    def test_a_missing_frame_keeps_riproduce(self):
        b = self.make()
        b._last_frame = time.monotonic() - 0.3
        self.assertEqual(b._status_text(False), "Riproduce")
        self.assertEqual(b._status_text(True), "Riproduce")

    def test_without_frames_for_a_second_it_is_connecting(self):
        b = self.make()
        self.assertEqual(b._status_text(False), "Collegamento")        # mai partito
        b._last_frame = time.monotonic() - STATUS_GRACE_S - 0.2
        self.assertEqual(b._status_text(False), "Collegamento")        # fermo da troppo

    def test_pause_and_stop_are_shown_at_once(self):
        b = self.make(mode="pause")
        b._last_frame = time.monotonic()
        self.assertEqual(b._status_text(False), "In pausa")
        b.mode = "stop"
        self.assertEqual(b._status_text(False), "Fermo")

    def test_a_selected_player_that_is_away_is_waited_for(self):
        b = self.make(player="WorkStation")
        b._last_frame = time.monotonic()
        self.assertEqual(b._status_text(False), "In attesa del player")
        b.ha.player_id = lambda label: {"WorkStation": "cc"}.get(label)
        self.assertEqual(b._status_text(False), "Riproduce")


class EarlyFrameTest(unittest.TestCase):
    """Un fotogramma arrivato qualche millisecondo in anticipo non si perde."""

    def armed(self):
        src = FollowSource("http://127.0.0.1:1")
        src._buf = bytearray(HOP * 2 * 4)          # 160 ms di silenzio
        src._buf_ms = src._start_ms = 0.0
        src._t0 = time.monotonic()
        src._running = True
        return src

    def test_a_little_early_is_shown_at_once(self):
        src = self.armed()
        self.assertIsNotNone(src.read(HOP))        # fotogramma puntuale
        src._start_ms = 35.0                       # il successivo arriva 5 ms in anticipo
        self.assertIsNotNone(src.read(HOP))
        self.assertAlmostEqual(src._buf_ms, 80.0)  # nessun hop saltato

    def test_too_early_waits(self):
        src = self.armed()
        self.assertIsNotNone(src.read(HOP))
        src._start_ms = 20.0                       # 20 ms in anticipo: si aspetta l'orologio
        self.assertIsNone(src.read(HOP))
        self.assertAlmostEqual(src._buf_ms, 40.0)


class StatusWhilePlaying(unittest.TestCase):
    """Ciclo di rendering vero sulla sorgente Segui vera (brano servito da un Lyrion finto)."""

    def test_status_stays_still_and_no_hop_is_lost(self):
        lms = FakeLms(wav_pcm(20.0))
        self.addCleanup(lms.close)
        cfg = Config({"LMS_URL": "http://127.0.0.1:%d" % lms.http_port,
                      "MQTT_HOST": "", "WLED_HOST": ""})
        b = Bridge(cfg)
        self.addCleanup(b.shutdown)
        b.force_player = "Salotto"                 # come --probe: Musica e Sync accesi
        b.players_cache = [("Salotto", MASTER)]
        b.player.connected = True
        b.follow.play("7", 0)
        end = time.monotonic() + 5.0
        while time.monotonic() < end and b.follow.buffered_s() < 0.5:
            time.sleep(0.02)
        rows, first = [], {}
        b._publish = lambda text, level: rows.append((text, level))
        real_send = b._send

        def send(frame):
            first.setdefault("at", b.follow._buf_ms)
            real_send(frame)

        b._send = send
        b.running = True
        rt = threading.Thread(target=b._render_loop, daemon=True)
        rt.start()
        time.sleep(3.0)
        b.running = False
        rt.join(timeout=3)
        texts = [t for t, _ in rows]
        i = texts.index("Riproduce")
        # per tutta la riproduzione lo Stato e' sempre "Riproduce" e il Livello non torna a 0
        self.assertEqual(set(texts[i:]), {"Riproduce"}, texts)
        self.assertTrue(all(lv is not None for lv in [lv for t, lv in rows[i:]]), rows[i:])
        # l'audio mostrato avanza di un hop per fotogramma: nessun fotogramma saltato
        # (con la v0.2.1 se ne saltava circa uno su quattro)
        self.assertGreater(b.frames, 60, b.frames)
        skipped_ms = b.follow._buf_ms - first["at"] - (b.frames - 1) * 40.0
        self.assertLess(skipped_ms, 120.0, (b.frames, skipped_ms))


class RememberedPlayerTest(unittest.TestCase):
    """Il player scelto si ricorda anche quando si scollega da Lyrion."""

    def setUp(self):
        self.m = FakeMqtt()
        self.cmds = []
        self.h = ha_mod.HaBridge(self.m, base="lms-wled-bridge", effect_names=["Fuoco", "Onda"],
                                 on_command=lambda k, v: self.cmds.append((k, v)), gone_seconds=30)

    def options(self):
        cfg = [json.loads(p) for t, p, r in self.m.published if t.endswith("/player/config")]
        return cfg[-1]["options"]

    def test_the_selected_player_stays_until_another_choice(self):
        self.h.set_players([("Salotto", "aa"), ("Mini", "bb")])
        self.h.on_message("lms-wled-bridge/player/set", "Mini")
        self.assertEqual(self.cmds, [("player", "Mini")])
        with mock.patch.object(ha_mod.time, "monotonic", return_value=100.0):
            self.h.set_players([("Salotto", "aa")])            # scollegato da poco
        self.assertEqual(self.h.player_id("Mini"), "bb")        # come prima: resta selezionato
        with mock.patch.object(ha_mod.time, "monotonic", return_value=140.0):
            self.h.set_players([("Salotto", "aa")])            # assente da oltre 30 s
        self.assertEqual(self.h.state["player"], "Mini")       # non si torna a "Nessuno"
        self.assertIsNone(self.h.player_id("Mini"))             # ma si sa che non c'e'
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.assertEqual(self.options(), ["Nessuno", "Mini", "Salotto"])
        self.assertEqual(self.cmds, [("player", "Mini")])
        with mock.patch.object(ha_mod.time, "monotonic", return_value=200.0):
            self.h.set_players([("Salotto", "aa"), ("Mini", "bb")])   # tornato
        self.assertEqual(self.h.player_id("Mini"), "bb")       # si segue di nuovo, senza comandi
        self.assertEqual(self.h.state["player"], "Mini")
        self.assertEqual(self.cmds, [("player", "Mini")])
        self.h.on_message("lms-wled-bridge/player/set", "Salotto")    # basta scegliere altro
        with mock.patch.object(ha_mod.time, "monotonic", return_value=400.0):
            self.h.set_players([("Salotto", "aa")])            # Mini manca: vale la grazia
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        with mock.patch.object(ha_mod.time, "monotonic", return_value=440.0):
            self.h.set_players([("Salotto", "aa")])
        self.assertEqual([p[0] for p in self.h.players], ["Salotto"])
        self.assertEqual(self.options(), ["Nessuno", "Salotto"])

    def test_the_choice_survives_a_restart_while_the_player_is_away(self):
        # bridge appena avviato: dal broker arriva lo stato retained con il player scelto,
        # che in questo momento non e' collegato a Lyrion
        self.h.on_message("lms-wled-bridge/player/state", "Mini")
        self.assertEqual(self.h.state["player"], "Mini")
        self.assertIsNone(self.h.player_id("Mini"))
        self.h.set_players([("Salotto", "aa")])
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.assertEqual(self.options(), ["Nessuno", "Mini", "Salotto"])
        self.h.on_message("lms-wled-bridge/player/state", "Mini")     # la sua eco: niente doppioni
        self.h.set_players([("Salotto", "aa")])
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.h.set_players([("Salotto", "aa"), ("Mini", "bb")])      # tornato
        self.assertEqual(self.h.player_id("Mini"), "bb")
        self.assertEqual(self.h.state["player"], "Mini")

    def test_a_choice_arriving_while_running_updates_the_menu_at_once(self):
        """Stato retained per un player fuori dal menu mentre il bridge gira (menu non vuoto)."""
        self.h.set_players([("Salotto", "aa")])
        self.h.on_message("lms-wled-bridge/player/state", "Mini")
        self.assertEqual(self.h.state["player"], "Mini")
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.assertEqual(self.options(), ["Nessuno", "Mini", "Salotto"])
        self.assertIn(("lms-wled-bridge/player/state", "Mini", True), self.m.published)
        self.h.set_players([("Salotto", "aa")])
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.assertEqual(self.options(), ["Nessuno", "Mini", "Salotto"])


if __name__ == "__main__":
    unittest.main()
