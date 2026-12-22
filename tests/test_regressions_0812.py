"""Regressioni dell'08/12/2026 trovate nei log del bridge in esercizio."""
import logging
import os
import threading
import time
import unittest
from unittest import mock

from fake_broker import FakeBroker
from test_wled_lms_ha import FakeMqtt
from wledbridge import ha as ha_mod
from wledbridge.audio import AudioStream
from wledbridge.mqtt import MqttClient


class PlayerGraceTest(unittest.TestCase):
    """I player di Lyrion si scollegano e ricollegano per pochi secondi (MiniPannello)."""

    def setUp(self):
        self.m = FakeMqtt()
        self.cmds = []
        self.h = ha_mod.HaBridge(self.m, base="lms-wled-bridge", effect_names=["Fuoco", "Onda"],
                                 on_command=lambda k, v: self.cmds.append((k, v)), gone_seconds=30)

    def test_player_gone_grace(self):
        self.h.set_players([("Salotto", "aa"), ("Mini", "bb")])
        n = len(self.m.published)
        with mock.patch.object(ha_mod.time, "monotonic", return_value=100.0):
            self.h.set_players([("Salotto", "aa")])            # Mini manca da poco: resta
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.assertEqual(len(self.m.published), n)             # nessun nuovo announce
        with mock.patch.object(ha_mod.time, "monotonic", return_value=120.0):
            self.h.set_players([("Salotto", "aa"), ("Mini", "bb")])   # tornato: niente
            self.h.set_players([("Salotto", "aa")])            # e manca ancora: il timer riparte
        self.assertEqual([p[0] for p in self.h.players], ["Mini", "Salotto"])
        self.assertEqual(len(self.m.published), n)
        with mock.patch.object(ha_mod.time, "monotonic", return_value=151.0):
            self.h.set_players([("Salotto", "aa")])            # sparito da piu' di 30 s: via
        self.assertEqual([p[0] for p in self.h.players], ["Salotto"])
        self.assertGreater(len(self.m.published), n)

    def test_new_player_appears_at_once(self):
        self.h.set_players([("Salotto", "aa")])
        n = len(self.m.published)
        self.h.set_players([("Salotto", "aa"), ("OPPO", "cc")])
        self.assertEqual([p[0] for p in self.h.players], ["OPPO", "Salotto"])
        self.assertGreater(len(self.m.published), n)

    def test_selected_player_is_not_forgotten(self):
        """11/12/2026: oltre la grazia il player scelto resta (senza id) invece di perdersi."""
        self.h.set_players([("Salotto", "aa"), ("Mini", "bb")])
        self.h.set("player", "Mini")
        with mock.patch.object(ha_mod.time, "monotonic", return_value=100.0):
            self.h.set_players([("Salotto", "aa")])
        self.assertEqual(self.h.state["player"], "Mini")       # breve assenza: resta selezionato
        self.assertEqual(self.h.player_id("Mini"), "bb")
        self.cmds.clear()
        with mock.patch.object(ha_mod.time, "monotonic", return_value=140.0):
            self.h.set_players([("Salotto", "aa")])
        self.assertEqual(self.h.state["player"], "Mini")       # assenza lunga: lo si ricorda
        self.assertIsNone(self.h.player_id("Mini"))
        self.assertEqual(self.cmds, [])

    def test_stale_command_for_gone_player_is_quiet(self):
        """Dopo una riconnessione MQTT arriva un comando retained con un player sparito."""
        self.h.set_players([("Salotto", "aa")])
        with self.assertNoLogs("wled-bridge", level="WARNING"):
            self.h.on_message("lms-wled-bridge/player/set", "OPPO")      # comando: ignorato
        self.assertEqual(self.h.state["player"], ha_mod.NO_PLAYER)
        self.assertEqual([p[0] for p in self.h.players], ["Salotto"])
        # il nostro stato retained invece e' il player scelto: lo si ricorda
        self.h.on_message("lms-wled-bridge/player/state", "OPPO")
        self.assertEqual(self.h.state["player"], "OPPO")
        self.assertEqual([p[0] for p in self.h.players], ["OPPO", "Salotto"])


class SubscribeIdempotentTest(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker()
        self.connected = threading.Event()
        self.client = MqttClient(self.broker.host, self.broker.port, client_id="t",
                                 on_connect=lambda: self.connected.set())

    def tearDown(self):
        self.client.stop()
        self.broker.stop()

    def test_repeated_subscribe_sends_one_packet(self):
        """Un subscribe ripetuto non rimanda SUBSCRIBE (il broker ripeterebbe i retained)."""
        self.client.subscribe("cmd/#")
        self.client.start()
        self.assertTrue(self.connected.wait(5))
        deadline = time.time() + 5
        while self.broker.subscribes < 1 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.broker.subscribes, 1)
        self.client.subscribe("cmd/#")          # come fa attach() dopo ogni (ri)connessione
        self.client.subscribe("cmd/#", qos=1)
        time.sleep(0.2)
        self.assertEqual(self.broker.subscribes, 1)
        self.client.subscribe("altro/topic")    # un topic nuovo si sottoscrive
        deadline = time.time() + 5
        while self.broker.subscribes < 2 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.broker.subscribes, 2)


class AudioStopRaceTest(unittest.TestCase):
    """stop() mentre il thread lettore lavora: prima finiva 'NoneType has no attribute stdout'."""

    def _fake_proc(self, rfd):
        class FakeProc:
            def __init__(self):
                self.stdout = os.fdopen(rfd, "rb")
                self.stderr = open(os.devnull, "rb")

            def terminate(self):
                pass

            def wait(self, timeout=None):
                pass

            def kill(self):
                pass
        return FakeProc()

    def test_stop_while_reader_busy_is_quiet(self):
        st = AudioStream("http://127.0.0.1:9/x.mp3", target_s=0.02, max_s=0.1)
        r, w = os.pipe()
        st.proc = self._fake_proc(r)
        st.alive = True
        caught = []
        handler = logging.Handler()
        handler.emit = caught.append
        lg = logging.getLogger("wled-bridge.audio")
        lg.addHandler(handler)
        old_level = lg.level
        lg.setLevel(logging.DEBUG)
        try:
            t = threading.Thread(target=st._reader, args=(st.proc,), daemon=True)
            t.start()
            os.write(w, bytes(18000))             # riempie il buffer: il lettore va in backpressure
            time.sleep(0.3)
            st.stop()                             # azzera self.proc mentre il lettore gira
            t.join(5)
        finally:
            lg.removeHandler(handler)
            lg.setLevel(old_level)
            os.close(w)
        self.assertFalse(t.is_alive())
        self.assertFalse(st.alive)
        loud = [rec.getMessage() for rec in caught if rec.levelno >= logging.INFO]
        self.assertEqual(loud, [])


if __name__ == "__main__":
    unittest.main()
