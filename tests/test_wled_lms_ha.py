import json
import unittest
from unittest import mock

from wledbridge import ha as ha_mod
from wledbridge import lms as lms_mod
from wledbridge import wled as wled_mod


class WledTest(unittest.TestCase):
    def test_drgb_packet(self):
        w = wled_mod.WledRealtime("127.0.0.1")
        data = w.build([(1, 2, 3), (300, -5, 255.7)])
        self.assertEqual(data[:3], bytes([2, 10, 1]))
        self.assertEqual(len(data), 3 + 6)
        self.assertEqual(list(data[3:]), [1, 2, 3, 255, 0, 255])

    def test_max_leds(self):
        w = wled_mod.WledRealtime("127.0.0.1")
        self.assertEqual(len(w.build([(0, 0, 0)] * 600)), 3 + 490 * 3)


class LmsParseTest(unittest.TestCase):
    def rpc(self, params):
        return self.result

    def test_players(self):
        l = lms_mod.Lyrion("http://x:9000")
        l.rpc = self.rpc
        self.result = {"players_loop": [
            {"playerid": "aa", "name": "Salotto", "model": "squeezelite", "connected": 1,
             "isplayer": 1, "isplaying": 0},
            {"playerid": "bb", "name": "Offline", "model": "squeezelite", "connected": 0,
             "isplayer": 1},
            {"playerid": "cc", "name": "Pannello", "model": "squeezelite", "connected": True,
             "isplayer": "1"},
        ]}
        pl = l.players()
        self.assertEqual([p["name"] for p in pl], ["Salotto", "Offline", "Pannello"])
        self.assertEqual(pl[2]["connected"], 1)
        self.assertEqual(pl[2]["isplayer"], 1)
        self.assertEqual(pl[1]["connected"], 0)

    def test_status_and_sync_commands(self):
        l = lms_mod.Lyrion("http://x:9000/")
        l.rpc = self.rpc
        self.result = {"power": "1", "mode": "PLAY", "time": 12}
        st = l.status("aa")
        self.assertEqual((st["power"], st["mode"]), (1, "play"))
        self.assertFalse(hasattr(l, "stream_url"))            # il tap dello stream non esiste piu'
        self.result = {"_sync": "-"}                          # sync ? : nessun gruppo
        self.assertEqual(l.sync_group("aa"), [])
        self.result = {"_sync": "bb,cc"}
        self.assertEqual(l.sync_group("aa"), ["bb", "cc"])
        seen = []
        l.rpc = lambda params, timeout=None: seen.append((params, timeout))
        l.sync("bb", "aa")                                    # aa entra nel gruppo di bb
        l.unsync("aa", timeout=2.0)
        self.assertEqual(seen, [(["bb", ["sync", "aa"]], None), (["aa", ["sync", "-"]], 2.0)])

    def test_rpc_asks_for_uncompressed_json(self):
        seen = {}

        class Resp:
            def read(self):
                return b'{"id":1,"result":{"ok":1}}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(req, timeout=None):
            seen["enc"], seen["timeout"] = req.get_header("Accept-encoding"), timeout
            return Resp()

        l = lms_mod.Lyrion("http://x:9000")
        with mock.patch.object(lms_mod.urllib.request, "urlopen", fake):
            self.assertEqual(l.rpc(["a", ["b"]], timeout=3), {"ok": 1})
        self.assertEqual(seen, {"enc": "identity", "timeout": 3})


class FakeMqtt:
    def __init__(self):
        self.published = []
        self.subscribed = []

    def publish(self, topic, payload, retain=False, qos=0):
        self.published.append((topic, payload, retain))
        return True

    def subscribe(self, topic, qos=1):
        self.subscribed.append(topic)


class HaBridgeTest(unittest.TestCase):
    def setUp(self):
        self.m = FakeMqtt()
        self.cmds = []
        self.h = ha_mod.HaBridge(self.m, base="lms-wled-bridge", discovery_prefix="homeassistant",
                                 effect_names=["Fuoco", "Onda"],
                                 on_command=lambda k, v: self.cmds.append((k, v)))

    def test_announce(self):
        self.h.set_players([("Salotto", "aa")])
        self.h.announce()
        cfgs = {t.split("/")[-2]: json.loads(p) for t, p, r in self.m.published
                if t.endswith("/config")}
        self.assertEqual(set(cfgs), {"music", "sync", "effect", "player", "mirror", "delay", "status", "level"})
        self.assertEqual((cfgs["delay"]["min"], cfgs["delay"]["max"], cfgs["delay"]["unit_of_measurement"]),
                         (-1000, 2000, "ms"))
        self.assertEqual(cfgs["delay"]["command_topic"], "lms-wled-bridge/delay/set")
        self.assertEqual(cfgs["sync"]["command_topic"], "lms-wled-bridge/sync/set")
        self.assertEqual(cfgs["effect"]["options"], ["Fuoco", "Onda"])
        self.assertEqual(cfgs["player"]["options"], ["Nessuno", "Salotto"])
        self.assertEqual(cfgs["music"]["command_topic"], "lms-wled-bridge/music/set")
        self.assertEqual(cfgs["status"]["device"]["name"], "LED Fuoco")
        for t, p, r in self.m.published:
            self.assertTrue(r, t)

    def test_commands_and_state_echo(self):
        self.h.set_players([("Salotto", "aa"), ("Camera", "bb")])
        self.h.on_message("lms-wled-bridge/music/set", b"ON")
        self.h.on_message("lms-wled-bridge/player/set", "Salotto")
        self.h.on_message("lms-wled-bridge/effect/set", "Onda")
        self.h.on_message("lms-wled-bridge/mirror/set", "ON")
        self.assertEqual(self.cmds, [("music", True), ("player", "Salotto"),
                                     ("effect", "Onda"), ("mirror", True)])
        self.assertEqual(self.h.state["player"], "Salotto")
        # l'eco del nostro stato retained non genera comandi
        n = len(self.cmds)
        self.h.on_message("lms-wled-bridge/music/state", "ON")
        self.assertEqual(len(self.cmds), n)
        # stato retained di un avvio precedente ripristina il valore
        self.h.on_message("lms-wled-bridge/effect/state", "Fuoco")
        self.assertEqual(self.h.state["effect"], "Fuoco")
        self.assertEqual(self.cmds[-1], ("effect", "Fuoco"))

    def test_delay_knob(self):
        self.assertEqual(self.h.state["delay"], 0)
        self.h.on_message("lms-wled-bridge/delay/set", "250")
        self.assertEqual(self.cmds[-1], ("delay", 250))
        self.assertEqual(self.h.state["delay"], 250)
        self.assertIn(("lms-wled-bridge/delay/state", "250", True), self.m.published)
        self.h.on_message("lms-wled-bridge/delay/set", "-400")
        self.assertEqual(self.h.state["delay"], -400)                  # negativo = anticipo
        self.h.on_message("lms-wled-bridge/delay/set", "99999")
        self.assertEqual(self.h.state["delay"], 2000)                   # limitato al massimo
        n = len(self.cmds)
        self.h.on_message("lms-wled-bridge/delay/set", "abc")
        self.assertEqual((self.h.state["delay"], len(self.cmds)), (2000, n))   # spazzatura: ignorata
        self.h.on_message("lms-wled-bridge/delay/state", "80")           # il valore ricordato si ripristina
        self.assertEqual(self.cmds[-1], ("delay", 80))
        h2 = ha_mod.HaBridge(self.m, effect_names=["Fuoco"], delay_ms=120)
        self.assertEqual(h2.state["delay"], 120)

    def test_sync_switch(self):
        self.assertFalse(self.h.state["sync"])             # default: spento, niente sync finche' non lo si accende
        self.h.on_message("lms-wled-bridge/sync/set", "ON")
        self.assertTrue(self.h.state["sync"])
        self.assertEqual(self.cmds, [("sync", True)])
        self.h.on_message("lms-wled-bridge/sync/set", "OFF")
        self.assertFalse(self.h.state["sync"])
        self.assertEqual(self.cmds, [("sync", True), ("sync", False)])
        self.h.on_message("lms-wled-bridge/sync/state", "OFF")    # il nostro eco retained
        self.assertEqual(len(self.cmds), 2)
        self.h.publish_states()
        self.assertIn(("lms-wled-bridge/sync/state", "OFF", True), self.m.published)

    def test_unknown_values_rejected(self):
        self.h.set_players([("Salotto", "aa")])
        self.h.on_message("lms-wled-bridge/effect/set", "Disco")
        self.h.on_message("lms-wled-bridge/player/set", "Via")
        self.assertEqual(self.h.state["player"], "Nessuno")
        self.assertEqual(self.h.state["effect"], "Fuoco")

    def test_player_list_updates_and_keeps_the_choice(self):
        self.h.set_players([("Salotto", "aa")])
        self.h.on_message("lms-wled-bridge/player/set", "Salotto")
        self.assertEqual(self.h.player_id("Salotto"), "aa")
        before = len([t for t, p, r in self.m.published if "/select/" in t])
        self.h.set_players([("Salotto", "aa"), ("Camera", "bb")])
        after = [t for t, p, r in self.m.published if "/select/" in t]
        self.assertEqual(len(after), before + 1)
        self.assertEqual(json.loads([p for t, p, r in self.m.published
                                     if t.endswith("/player/config")][-1])["options"],
                         ["Nessuno", "Camera", "Salotto"])      # il menu e' sempre in ordine alfabetico
        self.assertEqual(self.cmds, [("player", "Salotto")])
        with mock.patch.object(ha_mod.time, "monotonic", return_value=1000.0):
            self.h.set_players([("Camera", "bb")])     # Salotto sparisce: per ora resta (grazia)
        self.assertEqual(self.h.state["player"], "Salotto")
        with mock.patch.object(ha_mod.time, "monotonic", return_value=1060.0):
            self.h.set_players([("Camera", "bb")])     # sparito da oltre il tempo di grazia
        self.assertEqual(self.h.state["player"], "Salotto")     # scelto: resta ricordato
        self.assertIsNone(self.h.player_id("Salotto"))
        self.assertEqual(self.cmds, [("player", "Salotto")])
        self.h.on_message("lms-wled-bridge/player/set", "Nessuno")      # basta scegliere altro
        with mock.patch.object(ha_mod.time, "monotonic", return_value=1100.0):
            self.h.set_players([("Camera", "bb")])
        self.assertEqual([p[0] for p in self.h.players], ["Camera"])
        self.assertEqual(self.h.state["player"], "Nessuno")

    def test_status_retried_when_publish_fails(self):
        m = self.m
        self.h.status("Spento")
        self.assertEqual([t for t, p, r in m.published], ["lms-wled-bridge/status",
                                                           "lms-wled-bridge/level"])

        class Down(FakeMqtt):
            def publish(self, *a, **k):
                return False

        self.h.mqtt = Down()
        self.h.status("Riproduce", 0.5)
        self.assertEqual(self.h._status, "Spento")     # resta l'ultimo pubblicato
        self.h.mqtt = m
        self.h.status("Riproduce", 0.5)
        self.assertEqual([t for t, p, r in m.published][2:], ["lms-wled-bridge/status",
                                                             "lms-wled-bridge/level"])
        self.h.publish_states()                         # (ri)connessione: si ripubblica
        self.h.status("Riproduce", 0.5)
        self.assertEqual([t for t, p, r in m.published][-2:], ["lms-wled-bridge/status",
                                                               "lms-wled-bridge/level"])


    def test_status(self):
        self.h.status("Spento")
        self.h.status("Spento")
        self.h.status("Riproduce", 0.47)
        self.h.status("Riproduce", 0.48)
        self.h.status("In pausa")
        # senza livello si pubblica 0 (mai un payload vuoto: HA lo ignorerebbe)
        self.assertEqual([(t, p) for t, p, r in self.m.published],
                         [("lms-wled-bridge/status", "Spento"), ("lms-wled-bridge/level", "0"),
                          ("lms-wled-bridge/status", "Riproduce"),
                          ("lms-wled-bridge/level", "47"), ("lms-wled-bridge/level", "48"),
                          ("lms-wled-bridge/status", "In pausa"), ("lms-wled-bridge/level", "0")])


if __name__ == "__main__":
    unittest.main()
