"""Test end-to-end offline: bridge completo (polling, sync, player virtuale, renderer)
contro un Lyrion finto che si comporta come quello vero nella sync e nel farsi seguire."""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fake_lms import FakeLms, MAC, MASTER, wav_pcm              # noqa: E402
from bridge import Bridge                                      # noqa: E402
from wledbridge.config import Config                           # noqa: E402


def commands(lms):
    """Comandi (non interrogazioni) ricevuti dal Lyrion finto."""
    return [r[1] for r in lms.rpcs if r[1] and r[1][0] not in ("players", "status")
            and r[1][:2] != ["sync", "?"]]


class BridgeEndToEnd(unittest.TestCase):
    def make(self, wav=None):
        lms = FakeLms(wav_pcm(20.0) if wav is None else wav)
        cfg = Config({"LMS_URL": "http://127.0.0.1:%d" % lms.http_port, "MQTT_HOST": "",
                      "WLED_HOST": "", "PLAYER_NAME": "LED Fuoco"})
        cfg.lms_slimproto_port = lms.port
        self.addCleanup(lms.close)
        return lms, Bridge(cfg)

    def test_lyrion_sync_group_from_music_on_to_music_off(self):
        lms, b = self.make()
        cfg_mode = b.cfg
        cfg_mode.sync_mode = "lyrion"
        lms.target_playing = True              # Salotto sta suonando quando il bridge si collega
        b.force_player = "Salotto"
        with self.assertNoLogs("wled-bridge", level="ERROR"):
            b.run(seconds=6.0)
        self.assertEqual(len(lms.helos), 1)
        ev = lms.events()
        for code in ("STMc", "STMl", "STMr", "STMs", "STMt"):
            self.assertIn(code, ev, ev)
        syncs = [r for r in lms.rpcs if r[1] and r[1][0] == "sync" and r[1][1] != "?"]
        self.assertEqual(syncs, [[MASTER, ["sync", MAC]], [MAC, ["sync", "-"]]])
        self.assertEqual(lms.members, [])
        self.assertEqual(b.mode, "play")
        self.assertGreater(b.frames, 90)
        self.assertFalse(b.player.connected)
        self.assertFalse(b.player.enabled)

    def test_follow_mode_mirrors_the_master_without_touching_lyrion(self):
        lms, b = self.make()
        self.assertEqual(b.cfg.sync_mode, "follow")             # e' la modalita' di default
        b.force_player = "Salotto"
        seen = []

        def driver():
            time.sleep(1.5)
            lms.master_load("95633")
            time.sleep(3.5)
            lms.master_mode("pause")
            time.sleep(2.0)
            lms.master_mode("play")
            time.sleep(2.0)
            lms.master_seek(100)                                 # l'utente sposta la posizione
            time.sleep(3.0)
            lms.master_load("52684")                             # brano dopo
            time.sleep(3.0)
            lms.master_stop()
            time.sleep(2.5)
            b.running = False

        b.running = True
        threading.Thread(target=b._poll_loop, daemon=True).start()
        rt = threading.Thread(target=b._render_loop, daemon=True)
        rt.start()
        threading.Thread(target=driver, daemon=True).start()
        t0 = time.monotonic()
        with self.assertNoLogs("wled-bridge", level="ERROR"):
            while b.running:
                f = b.follow
                seen.append((round(time.monotonic() - t0, 1), lms.master["mode"],
                             round(lms._time(lms.master) * 1000), f.track, f.playing,
                             round(f.position_ms()), b.frames))
                time.sleep(0.25)
        b.shutdown()
        rt.join(3)
        # a Lyrion non arriva nessun comando: nemmeno al player virtuale
        self.assertEqual(commands(lms), [])
        self.assertEqual(lms.helos, [lms.helos[0]])                 # il player virtuale resta collegato e fermo
        # stessi brani, nello stesso ordine
        tracks = []
        for s in seen:                                             # (t, master, ms, brano, suona, posizione, f)
            if s[3] and (not tracks or tracks[-1] != s[3]):
                tracks.append(s[3])
        self.assertEqual(tracks, ["95633", "52684"])
        # pausa e ripresa copiate
        paused = [s for s in seen if 5.6 <= s[0] <= 6.8]
        self.assertTrue(paused and all(s[4] is False for s in paused), paused)
        # dopo il seek e il cambio brano le luci sono sulla posizione del master
        after = [s for s in seen if 13.8 <= s[0] <= 14.8]
        self.assertTrue(after and all(s[4] for s in after), after)
        self.assertLess(max(abs(s[5] - s[2]) for s in after), 600, after)
        # il master si e' fermato: le luci pure
        self.assertIsNone(seen[-1][3])
        self.assertEqual(b.mode, "stop")
        self.assertGreater(b.frames, 150)

    def test_autonomous_mode_never_touches_groups(self):
        lms, b = self.make()
        b.force_player = ""                     # Sync spento: player virtuale da solo
        b.running = True
        threading.Thread(target=b._poll_loop, daemon=True).start()
        time.sleep(2.2)
        self.assertEqual(b._status_text(False), "Fermo")
        self.assertEqual(b.mode, "stop")
        b.shutdown()
        self.assertEqual(commands(lms), [])
        self.assertEqual(len(lms.helos), 1)

    def test_music_off_keeps_the_player_out_of_lyrion(self):
        lms, b = self.make()
        b.run(seconds=1.5)                      # senza MQTT e senza probe Musica risulta spento
        self.assertEqual(lms.helos, [])
        self.assertFalse(b.player.enabled)
        self.assertEqual(b._status_text(False), "Spento")


if __name__ == "__main__":
    unittest.main()
