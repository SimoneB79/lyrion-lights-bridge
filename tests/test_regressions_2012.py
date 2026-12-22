"""Regressioni del 20/12/2026 (v0.8.6): audio del brano finito prima di quanto Lyrion dichiara.

«Summer Is Crazy»: il file finisce a 262 s, Lyrion ne dichiarava 332 e il player ha continuato a
contare fino a 286 s. Le luci, ferme in fondo all'audio, sembravano in ritardo: il bridge ha
riletto il file da oltre la fine, non ha trovato audio e ha rinunciato «finche' il brano
cambia». Lo stesso brano e' stato riavviato e le luci sono rimaste spente finche' il bridge non
e' stato riavviato a mano.
"""
import time
import unittest

from bridge import FOLLOW_GIVEUP_RETRY_S, FOLLOW_LEAD_MS, FOLLOW_RETRIES   # noqa: E402
from fake_lms import FakeLms, wav_pcm                                      # noqa: E402
from test_follow import HOP, make, pump, tick, master                     # noqa: E402
from wledbridge.follow import FollowSource                                 # noqa: E402

END = 262140.0          # dove finisce l'audio del file (luci fermate a 262,14 s nel registro)
TRACK = "9049"


class AudioEndedBeforeThePlayer(unittest.TestCase):
    """Decisioni del bridge quando la sorgente sa dove finisce l'audio."""

    def ready(self, seconds, pos=END, done=False):
        b = make(m=master(time=seconds, track=TRACK, duration=332.0))
        f = b.follow
        f.track, f.playing, f.pos, f.end, f.done = TRACK, True, pos, END, done
        b._follow["last_align"], b._follow["ms"] = 0.0, seconds * 1000.0
        return b

    def test_lights_waiting_at_the_end_are_not_late(self):
        # l'incidente: luci a 262,14 s, player a 264,54 s -> «riallineato (-2,4 s)» -> rilettura oltre la fine
        b = self.ready(264.54, done=True)
        self.assertEqual(tick(b, 100.0), "play")
        self.assertEqual(b.follow.calls, [])
        tick(b, 110.0)
        self.assertEqual(b.follow.calls, [])

    def test_the_tail_is_dropped_once_when_the_player_is_past_the_end(self):
        b = self.ready(262.3)
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("skip_rest",)])
        self.assertEqual((b.follow.pos, b.follow.done), (END, True))
        tick(b, 101.0)                                   # poi non si ripete
        self.assertEqual(b.follow.calls, [("skip_rest",)])

    def test_within_a_frame_of_the_end_counts_as_past_it(self):
        b = self.ready(262.1)                            # a ogni avvio si parte 250 ms avanti
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("skip_rest",)])

    def test_inside_the_audio_nothing_changes(self):
        b = self.ready(258.0, pos=258000.0)
        self.assertEqual(tick(b, 100.0), "play")
        self.assertEqual(b.follow.calls, [])

    def test_paused_past_the_end_waits_quietly(self):
        b = self.ready(264.0)
        b.lms.master["mode"] = "pause"
        self.assertEqual(tick(b, 100.0), "pause")
        self.assertEqual(b.follow.calls, [("skip_rest",)])

    def test_unknown_end_keeps_the_old_behaviour(self):
        # lettura ancora in corso (o interrotta da un errore): la fine non si sa, si corregge come prima
        b = self.ready(99.0, pos=97000.0)
        b.follow.end = None
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("play", TRACK, int(99000 + FOLLOW_LEAD_MS), True)])


class UnreadableTrackStartsOver(unittest.TestCase):
    """Dopo la rinuncia le luci non restano spente per sempre."""

    def stuck(self, seconds, tries=FOLLOW_RETRIES, last_try=90.0, was=None):
        """Brano rinunciato: ultima posizione vista del player `was§ (default: quella di adesso)."""
        b = make(m=master(time=seconds))
        b.follow.track, b.follow.failed, b.follow.pos = "95633", True, 286760.0
        b._follow["fail_n"], b._follow["fail_at"], b._follow["last_try"] = tries, 0.0, last_try
        b._follow["ms"] = seconds * 1000.0 if was is None else was
        b._follow["logged"] = "non riesco a leggere il brano che suona Salotto: rinuncio finche' non cambia"
        return b

    def test_the_same_track_restarted_is_read_again(self):
        # l'incidente: «rinuncio finche' non cambia» e poi lo stesso brano ripartito da capo
        b = self.stuck(0.5, was=286760.0)
        self.assertEqual(tick(b, 100.0), "stop")
        self.assertEqual(b.follow.calls, [("play", "95633", int(500 + FOLLOW_LEAD_MS), True)])
        self.assertEqual(b._follow["fail_n"], 1)
        b.follow.calls, b.follow.failed = [], False
        self.assertEqual(tick(b, 101.0), "play")         # e da li' in avanti segue

    def test_it_starts_over_also_during_the_attempts(self):
        b = self.stuck(1.0, tries=2, was=286760.0)
        tick(b, 100.0)
        self.assertEqual(len(b.follow.calls), 1)
        self.assertEqual(b._follow["fail_n"], 1)

    def test_a_small_backward_step_is_not_a_restart(self):
        b = self.stuck(286.0)                            # meno di due secondi indietro: un errore di riporto
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])

    def test_the_minute_is_counted_from_the_last_attempt_not_the_first(self):
        # 20/12/2026: contato dal primo tentativo (come la scala) ripartiva dopo soli 15 secondi dall'ultimo
        b = self.stuck(100.0, last_try=180.0)
        b._follow["fail_at"] = 100.0
        tick(b, 190.0)
        self.assertEqual(b.follow.calls, [])

    def test_after_giving_up_it_tries_again_after_a_minute(self):
        b = self.stuck(100.0, last_try=40.0)
        tick(b, 99.9)                                    # l'ultimo tentativo era alle 40,0
        self.assertEqual(b.follow.calls, [])
        tick(b, 100.1)
        self.assertEqual(b.follow.calls, [("play", "95633", int(100000 + FOLLOW_LEAD_MS), True)])
        b.follow.calls, b.follow.failed = [], True       # cade di nuovo: la scala riparte, poi altri sessanta secondi
        tick(b, 101.0)
        self.assertEqual(b.follow.calls, [])
        self.assertEqual(b._follow["fail_n"], 1)
        self.assertGreater(FOLLOW_GIVEUP_RETRY_S, FOLLOW_RETRIES)

    def test_a_paused_player_waits_for_the_restart(self):
        b = self.stuck(100.0)
        b.lms.master["mode"] = "pause"
        tick(b, 100.1)
        self.assertEqual(b.follow.calls, [])

    def test_the_position_seen_is_kept_up_to_date_while_following(self):
        b = make()
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 100050
        tick(b, 100.0)
        self.assertEqual(b._follow["ms"], 100000.0)
        b.lms.master = master(time=103.0)
        tick(b, 101.0)
        self.assertEqual(b._follow["ms"], 103000.0)


class SourceKnowsWhereTheAudioEnds(unittest.TestCase):
    """La sorgente vera, contro il Lyrion finto: file da 2,0 s."""

    def make(self):
        self.lms = FakeLms(wav_pcm(2.0))
        self.src = FollowSource("http://127.0.0.1:%d" % self.lms.http_port)
        self.addCleanup(self.lms.close)
        self.addCleanup(self.src.stop)

    def wait_complete(self, timeout=6.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.src.audio_end_ms() is not None:
                return True
            time.sleep(0.02)
        return False

    def test_the_end_is_known_only_once_ffmpeg_has_finished_cleanly(self):
        self.make()
        self.assertIsNone(self.src.audio_end_ms())
        self.src.play("7", 0)
        self.assertTrue(self.wait_complete())
        end = self.src.audio_end_ms()
        self.assertTrue(1990 <= end <= 2010, end)
        self.assertFalse(self.src.finished)              # in buffer c'e' ancora tutto l'audio
        pump(self.src, 2.6)
        self.assertTrue(self.src.finished)              # resta al piu' un fondo di meno di un fotogramma
        self.assertLessEqual(self.src.buffered_s(), 0.05)
        self.assertLess(abs(self.src.position_ms() - end), 2)
        self.assertIsNone(self.src.read(HOP))

    def test_the_end_is_counted_from_the_start_of_the_file(self):
        self.make()
        self.src.play("7", 1000)
        self.assertTrue(self.wait_complete())
        self.assertTrue(1990 <= self.src.audio_end_ms() <= 2010, self.src.audio_end_ms())

    def test_skip_rest_leaves_the_lights_at_the_end(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.wait_complete())
        end = self.src.audio_end_ms()
        self.src.skip_rest()
        self.assertTrue(self.src.finished)
        self.assertFalse(self.src.playing)
        self.assertEqual(self.src.buffered_s(), 0.0)
        self.assertLess(abs(self.src.position_ms() - end), 2)
        self.assertIsNone(self.src.read(HOP))

    def test_skipping_before_the_end_is_known_does_nothing(self):
        self.make()
        self.src.skip_rest()
        self.assertFalse(self.src.finished)

    def test_reading_past_the_end_gives_no_audio(self):
        # il tentativo del 20/12: rileggere da 2,5 s un file da 2,0 s
        self.make()
        self.src.play("7", 2500)
        end = time.monotonic() + 6.0
        while time.monotonic() < end and not self.src.failed:
            time.sleep(0.02)
        self.assertTrue(self.src.failed)
        self.assertIsNone(self.src.audio_end_ms())


if __name__ == "__main__":
    unittest.main()

