"""Modalita' Segui: le luci seguono il player scelto leggendo da Lyrion il file dello stesso
brano. Nessun comando al player seguito, nessun gruppo."""
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import Bridge, DEADBAND_MS, FOLLOW_COOLDOWN_S, FOLLOW_LEAD_MS   # noqa: E402
from fake_lms import FakeLms, MAC, MASTER, wav_pcm                          # noqa: E402
from wledbridge.follow import FollowSource                                  # noqa: E402

HOP = 320


def pump(src, seconds, step=0.04):
    got, t0, next_t = 0, time.monotonic(), time.monotonic()
    while time.monotonic() - t0 < seconds:
        if src.read(HOP) is not None:
            got += 1
        next_t += step
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()
    return got


class FakeFollow:
    """Sorgente Segui finta: registra quello che il bridge le chiede di fare."""

    def __init__(self):
        self.track, self.playing, self.failed, self.pos, self.calls, self._pending = None, False, False, 0.0, [], None
        self.end, self.done = None, False     # fine vera dell'audio (audio_end_ms); Tutto gia' mostrato (finished)

    @property
    def engaged(self):
        return self.track is not None

    def play(self, track, at, start=True):
        self.calls.append(("play", track, at, start))
        self.track, self.pos, self.playing = track, float(at), start
        self._pending = None if start else (track, at)

    def pause(self):
        self.calls.append(("pause",))
        self.playing = False

    def resume(self):
        self.calls.append(("resume",))
        self.playing = True
        if self._pending:
            self.pos = float(self._pending[1])

    def hold(self, ms):
        self.calls.append(("hold", ms))

    def advance(self, ms):
        self.calls.append(("advance", ms))
        self.pos += ms

    def buffered_s(self):
        return 0.0

    def audio_end_ms(self):
        return self.end

    @property
    def finished(self):
        return self.done

    def skip_rest(self):
        self.calls.append(("skip_rest",))
        self.done, self.pos, self.playing = True, float(self.end), False

    def slew(self, ms):
        self.calls.append(("slew", ms))

    def seek_pending(self, at):
        self.calls.append(("seek_pending", at))
        if self._pending:                 # come la sorgente vera: la posizione mostrata e' quella in attesa
            self._pending = (self._pending[0], float(at))
            self.pos = float(at)

    def stop(self):
        self.calls.append(("stop",))
        self.track, self.playing, self.pos = None, False, 0.0

    def position_ms(self):
        return self.pos


class FakeLyrion:
    def __init__(self, master, me):
        self.master, self.me, self.calls, self.group = master, dict(me), [], []

    def sync_group(self, pid):
        self.calls.append(("rpc", [pid, ["sync", "?"]]))
        return list(self.group)

    def unsync(self, pid, timeout=None):
        self.calls.append(("rpc", [pid, ["sync", "-"]]))
        self.group = []

    def now_playing(self, pid):
        return dict(self.master if pid == MASTER else self.me)

    def rpc(self, params, timeout=None):
        self.calls.append(("rpc", params))
        return {}


class FakePlayer:
    def __init__(self):
        self.mac, self.connected, self.enabled, self.synced = MAC, True, True, False


class FakeHa:
    def __init__(self, sync):
        self.state = {"music": True, "sync": sync, "player": "Salotto"}

    def snapshot(self):
        return dict(self.state), [("Salotto", MASTER)]

    def player_id(self, label):
        return {"Salotto": MASTER}.get(label)


def master(mode="play", time=100.0, track="95633", duration=252.0, power=1):
    return {"mode": mode, "power": power, "time": time, "duration": duration,
            "track_id": track, "title": "Brano", "sync_master": None}


def idle():
    return master(mode="stop", time=0.0, track=None)


def make(m=None, me=None, sync=True, delay=0.0, group=()):
    b = Bridge.__new__(Bridge)                # senza __init__: niente MQTT, niente ffmpeg
    b.cfg = types.SimpleNamespace(sync_mode="follow", player_delay_ms=delay)
    b.lms = FakeLyrion(master() if m is None else m, idle() if me is None else me)
    b.lms.group = list(group)
    b.player = FakePlayer()
    b.ha = FakeHa(sync)
    b.follow = FakeFollow()
    b.force_player = None
    b._we_synced = False
    b._need_check = False
    b._next_sync_try = 0.0
    b._logged_sync = None
    b._follow = Bridge._new_follow(b)
    return b


def tick(b, now, music=True):
    me = dict(b.lms.me)
    b._sync_tick(now, music, me)
    return me["mode"]                     # cio' che Home Assistant mostrera'


def rpcs(b):
    return [c[1] for c in b.lms.calls if c[0] == "rpc" and c[1][1] != ["sync", "?"]]


class FollowDecisions(unittest.TestCase):
    def test_new_track_playing_starts_a_little_ahead(self):
        b = make()
        self.assertEqual(tick(b, 100.0), "play")
        self.assertEqual(b.follow.calls, [("play", "95633", int(100000 + FOLLOW_LEAD_MS), True)])

    def test_new_track_paused_loads_and_waits(self):
        b = make(m=master(mode="pause", time=42.3))
        self.assertEqual(tick(b, 100.0), "pause")
        self.assertEqual(b.follow.calls, [("play", "95633", 42300, False)])

    def test_near_the_end_it_waits_for_the_next_track(self):
        b = make(m=master(time=250.0))
        self.assertEqual(tick(b, 100.0), "stop")
        self.assertEqual(b.follow.calls, [])

    def test_master_stopped_or_off_stops_the_lights(self):
        for m in (idle(), master(power=0)):
            b = make(m=m)
            b.follow.track = "95633"
            b.follow.playing = True
            self.assertEqual(tick(b, 100.0), "stop")
            self.assertEqual(b.follow.calls, [("stop",)])

    def test_same_track_small_offset_is_left_alone(self):
        b = make()
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 100050
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])

    def test_lights_ahead_wait_lights_behind_skip(self):
        b = make()
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 100300
        b._follow["last_align"] = 90.0
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("slew", -300.0)])
        b.follow.calls, b.follow.pos, b._follow["last_align"] = [], 99700, 90.0
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("slew", 300.0)])

    def test_corrections_wait_their_turn(self):
        b = make()
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 103000
        b._follow["last_align"] = 99.0
        tick(b, 100.0)                                   # errore grande, ma la correzione precedente e' di un secondo fa
        self.assertEqual(b.follow.calls, [])
        tick(b, 100.0 + FOLLOW_COOLDOWN_S)
        self.assertEqual(b.follow.calls, [("play", "95633", int(100000 + FOLLOW_LEAD_MS), True)])

    def test_large_offset_reloads_the_track_at_the_right_position(self):
        b = make()
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 97000
        b._follow["last_align"] = 50.0
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("play", "95633", int(100000 + FOLLOW_LEAD_MS), True)])

    def test_pause_and_resume_are_copied(self):
        b = make(m=master(mode="pause"))
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 100000
        self.assertEqual(tick(b, 100.0), "pause")
        self.assertEqual(b.follow.calls, [("pause",)])
        b.follow.playing = False
        tick(b, 101.0)                                   # in pausa, stessa posizione: niente
        self.assertEqual(len(b.follow.calls), 1)
        b.lms.master, b._follow["last_align"] = master(mode="play", time=100.2), 90.0
        self.assertEqual(tick(b, 102.0), "play")
        self.assertEqual(b.follow.calls, [("pause",), ("resume",)])

    def test_resume_after_a_pause_jumps_if_the_position_moved(self):
        b = make(m=master(time=104.5))
        b.follow.track, b.follow.playing, b.follow.pos = "95633", False, 100000
        tick(b, 100.0)                                   # il player e' ripartito da un altro punto
        self.assertEqual(b.follow.calls, [("play", "95633", int(104500 + FOLLOW_LEAD_MS), True)])

    def test_position_moved_while_paused(self):
        b = make(m=master(mode="pause", time=130.0))
        b.follow.track, b.follow.playing, b.follow.pos = "95633", False, 100000
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("play", "95633", 130000, False)])

    def test_unreadable_track_is_retried_slowly_then_left_alone(self):
        # 13/12/2026: un brano appena partito era rimasto «senza audio» per un istante e il bridge
        # si era arreso al primo colpo: luci ferme finché il player non si è ricollegato.
        b = make()
        b.follow.track, b.follow.failed, b.follow.pos = "95633", True, 103000
        b._follow["last_align"] = 50.0
        self.assertEqual(tick(b, 100.0), "stop")       # lo vede e riprova subito
        self.assertEqual(b.follow.calls, [("play", "95633", int(100000 + FOLLOW_LEAD_MS), True)])
        b.follow.calls, b.follow.failed = [], True      # cade di nuovo
        tick(b, 101.0)
        self.assertEqual(b.follow.calls, [])            # troppo presto: vuole tre secondi
        tick(b, 103.5)
        self.assertEqual(len(b.follow.calls), 1)        # secondo tentativo
        for at in (112.0, 133.0, 180.0):                # poi ogni 8, 20 e 45 secondi
            b.follow.calls, b.follow.failed = [], True
            tick(b, at)
            self.assertEqual(len(b.follow.calls), 1, at)
        b.follow.calls, b.follow.failed = [], True
        tick(b, 190.0)
        self.assertEqual(b.follow.calls, [])            # esauriti i cinque tentativi: si ferma

    def test_sync_off_or_no_selection_stops_following(self):
        b = make()
        b.follow.track, b.follow.playing = "95633", True
        tick(b, 100.0, music=False)
        self.assertEqual(b.follow.calls, [("stop",)])
        tick(b, 101.0, music=False)
        self.assertEqual(len(b.follow.calls), 1)
        b = make()
        b.ha.state["player"] = "Nessuno"
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])
        b = make(sync=False)
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])

    def test_never_touches_the_master_and_keeps_the_virtual_player_idle(self):
        b = make(me=master(mode="play", time=3.0, track="52684"))
        tick(b, 100.0)
        self.assertEqual(rpcs(b), [[MAC, ["stop"]]])      # fermo il player virtuale, nient'altro
        tick(b, 101.0)                                   # Lyrion non ha ancora aggiornato lo stato: non si ripete
        tick(b, 103.0)
        self.assertEqual(len(rpcs(b)), 1)

    def test_player_delay_shifts_the_target(self):
        # fino alla v0.5.2 nel Segui un PLAYER_DELAY_MS positivo anticipava le luci (segno sbagliato)
        b = make(delay=300)
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, 99650
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])              # 350 ms dietro il player: 50 ms oltre il ritardo voluto
        b.follow.pos = 100000
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("slew", -300.0)])  # allineato al player: con 300 ms di ritardo e' in anticipo

    def test_leaves_a_group_left_over(self):
        b = make(group=[MASTER])
        b._need_check = True
        tick(b, 100.0)
        self.assertEqual([c[1] for c in b.lms.calls if c[0] == "rpc" and c[1][1] != ["sync", "?"]],
                         [[MAC, ["sync", "-"]]])
        self.assertFalse(b._need_check)

    def test_lyrion_mode_still_uses_the_group(self):
        b = make()
        b.cfg.sync_mode = "lyrion"
        b.lms.sync = lambda master_id, pid, timeout=None: b.lms.calls.append(("rpc", [master_id, ["sync", pid]]))
        tick(b, 100.0)
        self.assertEqual(rpcs(b), [[MASTER, ["sync", MAC]]])
        self.assertEqual(b.follow.calls, [])


CAST = "cc:cc:26:e4:68:fe"          # i CastBridge (SOUNDBAR, Salotto, TV Zona Giorno, Camera) hanno questo prefisso


def make_cast(m=None, delay=0.0):
    b = make(m=m, delay=delay)
    b.cfg.cast_prefixes = ("cc:cc:",)
    b.ha.player_id = lambda label: CAST
    b.lms.now_playing = lambda pid: dict(b.lms.master)
    return b


class CastFollowDecisions(unittest.TestCase):
    """Player CastBridge (Chromecast). Misura del 19/12/2026 su SOUNDBAR: la posizione che Lyrion
    riporta salta indietro di 0,45-0,75 s e torna avanti a gradini di +0,12...+0,40 s ogni ~8 s;
    all'avvio del brano resta ferma per qualche secondo; a fine brano torna vicino a zero e il modo
    resta "play". Il bridge segue il proprio orologio, quella posizione e' solo un indizio."""

    def playing(self, b, pos=100000.0, at=100.0, duration=252.0):
        b.follow.track, b.follow.playing, b.follow.pos = "95633", True, pos
        b.lms.master = master(time=at, duration=duration)
        b._follow["last_align"] = 90.0

    def test_waits_for_the_reported_position_to_move(self):
        b = make_cast(m=master(time=0.3))
        self.assertEqual(tick(b, 100.0), "play")
        self.assertEqual(b.follow.calls, [("play", "95633", int(300 + FOLLOW_LEAD_MS), False)])   # caricato, non parte
        b.lms.master = master(time=0.5)
        tick(b, 101.0)
        self.assertEqual(b.follow.calls[-1], ("seek_pending", int(500 + FOLLOW_LEAD_MS)))   # il punto segue il riportato
        self.assertFalse(b.follow.playing)
        b.lms.master = master(time=1.0)                                   # si e' mossa di 0,7 s
        tick(b, 102.0)
        self.assertEqual(b.follow.calls[-1], ("resume",))                 # parte dal punto riportato adesso
        self.assertTrue(b.follow.playing)
        self.assertIsNone(b._follow["arm"])

    def test_sawtooth_is_ignored_and_the_lights_catch_up_smoothly(self):
        b = make_cast()
        self.playing(b, pos=100850.0)          # luci 0,85 s oltre il riportato: il dente di sega all'indietro
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])
        self.playing(b, pos=100000.0, at=100.37)   # gradino in avanti: il riportato e' 0,37 s piu' avanti
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [("slew", 370.0)])               # si recupera in corsa, senza salti
        b.follow.calls, b.lms.master = [], master(time=100.05)            # dentro la deadband
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])

    def test_real_seek_back_needs_two_agreeing_polls(self):
        b = make_cast()
        self.playing(b, pos=200000.0, at=100.0)
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])           # un giro solo: potrebbe essere un valore che saltella
        tick(b, 101.0)
        self.assertEqual(b.follow.calls, [("play", "95633", int(100000 + FOLLOW_LEAD_MS), True)])

    def test_a_position_that_jumps_around_does_not_move_the_lights(self):
        b = make_cast()
        self.playing(b, pos=100000.0, at=8.0)          # prima molto indietro...
        tick(b, 100.0)
        b.lms.master = master(time=211.0)              # ...poi molto avanti
        tick(b, 101.0)
        b.lms.master = master(time=100.0)
        tick(b, 102.0)
        self.assertEqual(b.follow.calls, [])

    def test_forward_seek(self):
        b = make_cast()
        self.playing(b, pos=100000.0, at=150.0)
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])
        tick(b, 101.0)
        self.assertEqual(b.follow.calls, [("play", "95633", int(150000 + FOLLOW_LEAD_MS), True)])

    def test_end_of_track_stops_the_lights_instead_of_restarting(self):
        # 19/12/2026: finito il brano, SOUNDBAR e' rimasta in "play" con posizione vicina a zero per tre minuti
        b = make_cast()
        self.playing(b, pos=231000.0, at=0.2, duration=232.124)
        tick(b, 100.0)
        self.assertEqual(b.follow.calls, [])
        tick(b, 101.0)
        self.assertEqual(b.follow.calls, [("stop",)])
        self.assertEqual(b._follow["ended"], "95633")
        for at in (0.3, 0.9, 2.0):                     # ferma vicino a zero: non ricomincia da capo
            b.follow.calls = []
            b.lms.master = master(time=at, duration=232.124)
            tick(b, 102.0 + at)
            self.assertEqual(b.follow.calls, [], at)
        b.lms.master = master(time=3.5, duration=232.124)     # il brano rifatto e' partito davvero
        tick(b, 110.0)
        self.assertEqual(b.follow.calls, [("play", "95633", int(3500 + FOLLOW_LEAD_MS), False)])

    def test_seek_back_from_near_the_end_is_still_a_seek(self):
        b = make_cast()
        self.playing(b, pos=231000.0, at=10.0, duration=232.124)   # riportato a 10 s, non vicino a zero
        tick(b, 100.0)
        tick(b, 101.0)
        self.assertEqual(b.follow.calls, [("play", "95633", int(10000 + FOLLOW_LEAD_MS), True)])
        self.assertIsNone(b._follow["ended"])

    def test_stopped_player_forgets_the_ended_track(self):
        b = make_cast()
        b._follow["ended"] = "95633"
        b.lms.master = idle()
        self.assertEqual(tick(b, 100.0), "stop")
        self.assertIsNone(b._follow["ended"])

    def test_delay_never_looks_like_a_jump_back(self):
        b = make_cast(delay=2000)                      # il ritardo tarato non conta nel riconoscere i salti
        self.playing(b, pos=100000.0)
        for now in (100.0, 101.0, 102.0):
            tick(b, now)
        self.assertEqual(b.follow.calls, [])

    def test_resume_from_pause_waits_for_movement(self):
        b = make_cast(m=master(mode="pause", time=100.0))
        b.follow.track, b.follow.playing, b.follow.pos = "95633", False, 100000
        tick(b, 100.0)
        b.lms.master = master(mode="play", time=100.2)
        tick(b, 101.0)
        self.assertFalse(b.follow.playing)             # riportato ancora quasi fermo
        b.lms.master = master(mode="play", time=100.9)
        tick(b, 102.0)
        # la sorgente in pausa e' rimasta a 100,0 s e il riportato e' andato avanti: si ricarica li'
        self.assertEqual(b.follow.calls[-1], ("play", "95633", int(100900 + FOLLOW_LEAD_MS), True))
        self.assertTrue(b.follow.playing)


class FollowSourceTest(unittest.TestCase):
    """La sorgente vera, contro il server HTTP del Lyrion finto (file con Range)."""

    def make(self, **kw):
        self.lms = FakeLms(wav_pcm(20.0), **kw)
        self.src = FollowSource("http://127.0.0.1:%d" % self.lms.http_port)
        self.addCleanup(self.lms.close)
        self.addCleanup(self.src.stop)

    def armed(self, timeout=5.0):
        """Aspetta che arrivino almeno 300 ms di audio."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.src.buffered_s() >= 0.3:
                return True
            time.sleep(0.02)
        return False

    def test_plays_from_the_start(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        self.assertGreaterEqual(pump(self.src, 1.0), 20)
        self.assertTrue(800 <= self.src.position_ms() <= 2000, self.src.position_ms())
        self.assertEqual(set(d[0] for d in self.lms.downloads), {"/music/7/download"})

    def test_plays_from_a_position(self):
        self.make()
        self.src.play("7", 5000)
        self.assertTrue(self.armed())
        self.assertFalse(self.src.failed)
        self.assertGreaterEqual(pump(self.src, 1.0), 20)
        self.assertTrue(6000 <= self.src.position_ms() <= 7200, self.src.position_ms())

    def test_pause_and_resume(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        pump(self.src, 0.5)
        self.src.pause()
        p = self.src.position_ms()
        self.assertIsNone(self.src.read(HOP))
        self.assertLess(abs(self.src.position_ms() - p), 2)
        self.src.resume()
        self.assertGreaterEqual(pump(self.src, 0.5), 10)
        self.assertGreater(self.src.position_ms(), p + 400)

    def test_hold_delays_the_lights_without_losing_audio(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        pump(self.src, 0.5)
        p = self.src.position_ms()
        self.src.hold(1000)
        self.assertLess(pump(self.src, 0.7), 4)
        self.assertGreaterEqual(pump(self.src, 1.5), 30)
        self.assertTrue(p - 1000 + 1800 <= self.src.position_ms() <= p - 1000 + 2500,
                        self.src.position_ms())

    def test_advance_skips_ahead(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        pump(self.src, 0.5)
        p = self.src.position_ms()
        self.src.advance(500)
        self.assertTrue(p + 500 <= self.src.position_ms() <= p + 600, self.src.position_ms())
        self.assertGreaterEqual(pump(self.src, 0.5), 10)

    def test_lazy_start_on_resume(self):
        self.make()
        self.src.play("7", 3000, start=False)
        self.assertTrue(self.src.engaged)
        self.assertFalse(self.src.playing)
        self.assertIsNone(self.src.read(HOP))
        self.assertEqual(self.src.position_ms(), 3000)
        self.src.resume()
        self.assertTrue(self.armed())
        self.assertGreaterEqual(pump(self.src, 0.5), 8)
        self.assertTrue(3000 <= self.src.position_ms() <= 4200, self.src.position_ms())

    def test_slew_gains_time_without_a_jump(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        pump(self.src, 0.5)
        p = self.src.position_ms()
        self.src.slew(500)
        self.assertLess(abs(self.src.position_ms() - p), 60)           # nessun salto
        t0 = time.monotonic()
        got = pump(self.src, 5.0)                                      # mezzo secondo in cinque, al 10%
        took = time.monotonic() - t0
        self.assertGreaterEqual(got, 110, got)                         # le luci non si fermano
        final = self.src.position_ms()
        self.assertTrue(p + took * 1000 + 380 <= final <= p + took * 1000 + 620,
                        "partita %.0f ms, durata %.3f s, finale %.0f ms: guadagnati %.0f ms"
                        % (p, took, final, final - p - took * 1000))

    def test_a_negative_slew_loses_time_without_a_jump(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        pump(self.src, 0.5)
        p = self.src.position_ms()
        self.src.slew(-500)
        self.assertLess(abs(self.src.position_ms() - p), 60)           # nessun salto
        t0 = time.monotonic()
        got = pump(self.src, 6.0)                                      # mezzo secondo in cinque e mezzo
        took = time.monotonic() - t0
        self.assertGreaterEqual(got, 100, got)                         # le luci non si fermano (meno fotogrammi: l'orologio e' piu' lento)
        final = self.src.position_ms()
        self.assertTrue(p + took * 1000 - 620 <= final <= p + took * 1000 - 380,
                        "partita %.0f ms, durata %.3f s, finale %.0f ms: persi %.0f ms"
                        % (p, took, final, p + took * 1000 - final))

    def test_near_the_end_the_position_keeps_running_after_ffmpeg_exits(self):
        # difetto trovato il 20/12/2026: caricando a meno di 12 s dalla fine ffmpeg consegna
        # tutto ed esce; la posizione si congelava sul punto di caricamento (212,69 per «Ritmo»)
        self.make()
        self.src.play("7", 17000)
        self.assertTrue(self.armed())
        t0 = time.monotonic()
        seen = []
        while time.monotonic() - t0 < 2.5:
            self.src.read(HOP)
            seen.append(self.src.position_ms())
            time.sleep(0.04)
        self.assertIsNone(self.src._proc)                      # ffmpeg e' uscito: consegnato tutto
        self.assertGreater(seen[-1], seen[0] + 2000, (seen[0], seen[-1]))
        self.assertTrue(17000 <= seen[0] <= 18000, seen[0])
        self.assertTrue(19200 <= seen[-1] <= 20100, seen[-1])  # e la posizione arriva in fondo al file

    def test_pause_and_resume_inside_what_ffmpeg_already_delivered(self):
        self.make()
        self.src.play("7", 17000)
        self.assertTrue(self.armed())
        pump(self.src, 0.3)
        self.assertIsNone(self.src._proc)
        p = self.src.position_ms()
        self.src.pause()
        self.assertIsNone(self.src.read(HOP))
        self.assertLess(abs(self.src.position_ms() - p), 2)
        self.src.resume()
        self.assertGreaterEqual(pump(self.src, 0.5), 10)        # il resto del buffer suona comunque
        self.assertGreater(self.src.position_ms(), p + 400)

    def test_seek_pending_moves_the_waiting_start(self):
        self.make()
        self.src.play("7", 3000, start=False)
        self.src.seek_pending(4500)
        self.assertEqual(self.src.position_ms(), 4500)
        self.assertFalse(self.src.playing)
        self.src.resume()
        self.assertTrue(self.armed())
        self.assertGreaterEqual(pump(self.src, 0.5), 8)
        self.assertTrue(4500 <= self.src.position_ms() <= 5700, self.src.position_ms())

    def test_unreadable_track(self):
        self.make(mode="none")
        self.src.play("7", 0)
        end = time.monotonic() + 5
        while time.monotonic() < end and not self.src.failed:
            time.sleep(0.05)
        self.assertTrue(self.src.failed)
        self.assertTrue(self.src.engaged)                 # resta caricato: il bridge non ci riprova
        self.assertIsNone(self.src.read(HOP))

    def test_stop_ends_ffmpeg(self):
        self.make()
        self.src.play("7", 0)
        self.assertTrue(self.armed())
        proc = self.src._proc
        self.src.stop()
        self.assertFalse(self.src.engaged)
        end = time.monotonic() + 3
        while proc.poll() is None and time.monotonic() < end:   # kill e' asincrono
            time.sleep(0.02)
        self.assertIsNotNone(proc.poll())
        self.assertIsNone(self.src.read(HOP))



class DelayCommandTest(unittest.TestCase):
    """«Ritardo luci» da Home Assistant (13/12/2026): cambia il ritardo subito, nei due modi."""

    def make(self):
        b = make()                                        # il bridge con l'impostazione di fabbrica
        b.cfg.player_delay_ms = 0.0
        b.player.delay_ms = 0.0
        b._follow["last_align"] = 50.0
        return b

    def test_the_delay_applies_at_once_and_the_lights_realign(self):
        b = self.make()
        b._on_command("delay", 250)
        self.assertEqual((b.cfg.player_delay_ms, b.player.delay_ms), (250.0, 250.0))
        self.assertEqual(b._follow["last_align"], 0.0)
        b._on_command("delay", -150)                      # anticipo: vale nel Segui, non nel player virtuale
        self.assertEqual((b.cfg.player_delay_ms, b.player.delay_ms), (-150.0, 0.0))


if __name__ == "__main__":
    unittest.main()
