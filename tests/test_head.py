"""Uscita per la testa mobile: canali DMX, pacchetto UDP, comandi in Home Assistant."""
import json
import socket
import time
import types
import unittest

from wledbridge import dsp, head                       # noqa: E402
from bridge import Bridge                             # noqa: E402
from fake_broker import FakeBroker                    # noqa: E402
from fake_lms import FakeLms, wav_pcm                 # noqa: E402
from wledbridge.config import Config                  # noqa: E402
from wledbridge.ha import HeadHa                       # noqa: E402
from signals import drum_loop                          # noqa: E402
from test_wled_lms_ha import FakeMqtt                  # noqa: E402

NEVER = (4, head.RESET, 20, 21, 22)      # sempre a zero nei profili: niente, programmi preimpostati, da capire, reset
SLIDERS = [ch for ch in range(1, 23) if ch != 17]             # i cursori in HA


def track(bpm=120, seconds=7.0):
    """Fotogrammi di Features (copie: l'analizzatore riusa lo stesso oggetto)."""
    an = dsp.Analyzer()
    out = []
    for f in drum_loop(bpm, seconds):
        fx = an.process(f)
        out.append(types.SimpleNamespace(**{k: getattr(fx, k) for k in fx.__slots__}))
    return out


class HeadTest(unittest.TestCase):
    def render(self, profile, frames=None):
        h = head.Head()
        h.profile = profile
        return [h.render(fx, 0.04) for fx in (frames or track())]

    def test_every_profile_is_22_safe_channels(self):
        for profile in head.PROFILE_NAMES:
            for c in self.render(profile):
                self.assertEqual(len(c), 22, profile)
                for ch in NEVER:
                    self.assertEqual(c[ch - 1], 0, "%s accende il canale %d" % (profile, ch))
                self.assertTrue(all(0 <= v <= 255 for v in c))
                if profile not in ("Spenta", "Manuale"):
                    self.assertTrue(51 <= c[head.PAN - 1] <= 204, (profile, c[head.PAN - 1]))
                    self.assertEqual(c[head.LIGHTS_ON - 1], 255, profile)         # le luci: accese
                    for spin in (head.SAT1_SPIN, head.SAT2_SPIN):                 # rotazione in un senso
                        self.assertTrue(128 <= c[spin - 1] <= 255, (profile, c[spin - 1]))

    def test_spenta_is_black_and_manuale_sets_one_channel(self):
        self.assertEqual(set(self.render("Spenta")[0]), {0})
        h = head.Head()
        h.profile, h.manual = "Manuale", (6, 200)
        c = h.render(track()[100], 0.04)
        self.assertEqual(c[5], 200)
        self.assertEqual(sum(c), 200)
        h.manual = (17, 255)                 # il reset non si comanda da qui
        self.assertEqual(set(h.render(track()[100], 0.04)), {0})
        h.manual = (0, 255)                  # fuori dai canali: niente
        self.assertEqual(set(h.render(track()[100], 0.04)), {0})

    def test_manuale_sliders_add_up_and_never_touch_reset(self):
        h = head.Head()
        h.profile = "Manuale"
        h.set_manual([255, 0, 128, 0, 0, 255, 0, 0, 0, 0, 255, 300, -5, 0, 0, 0, 255])
        c = h.render(track()[0], 0.04)
        self.assertEqual([i + 1 for i, v in enumerate(c) if v], [1, 3, 6, 11, 12])
        self.assertEqual((c[2], c[11], c[12]), (128, 255, 0))      # 300 satura, -5 va a zero
        self.assertEqual(c[16], 0)                                 # il 17 non arriva mai dai cursori
        h.manual = (3, 7)                                          # la coppia Canale/Valore sta sopra
        self.assertEqual(h.render(track()[1], 0.04)[2], 7)
        h.set_manual([0] * 21 + [255])                      # il canale 22 esiste
        c = h.render(track()[2], 0.04)
        self.assertEqual((len(c), c[21], c[16]), (22, 255, 0))

    def test_reset_is_five_seconds_of_channel_17_with_any_profile(self):
        frames = track()
        self.assertGreaterEqual(len(frames), 126)
        for profile in ("Manuale", "Party", "Spenta"):
            h = head.Head()
            h.profile = profile
            h.start_reset(5.0)
            out = [h.render(fx, 0.04) for fx in frames]
            self.assertEqual(out[0], bytes(16) + bytes([255]) + bytes(5))
            self.assertTrue(all(f == out[0] for f in out[:125]), profile)   # 125 fotogrammi = 5 s
            self.assertEqual(out[125][16], 0, profile)                     # poi il 17 torna a zero
            self.assertLessEqual(h.reset_left, 1e-6)

    def beats(self, profile, n=80, period=0.4, strength=0.9, kick=0.9, snare=0.0, energy=0.7, **more):
        """Rende n fotogrammi con un battito ogni "period" secondi (battuta da quattro): ogni
        battito porta un colpo di cassa (e di rullante se snare > 0)."""
        h = head.Head()
        h.profile = profile
        step = int(round(period * 25))
        base = vars(track()[0])
        out = []
        for i in range(n):
            beat = i % step == 0
            fx = types.SimpleNamespace(**{**base, "t": i * 0.04, "beat": beat, "beat_strength": strength if beat else 0.0,
                                          "beat_pos": (i // step) % 4, "period": period, "kick": kick if beat else 0.0,
                                          "snare": snare if beat else 0.0, "energy": energy, "rhythm": 0.9, "level": 0.6,
                                          "onset": 0.9 if beat else 0.0, **more})
            out.append(h.render(fx, 0.04))
        return h, out, step

    def test_party_puts_an_accent_on_every_beat(self):
        h, out, step = self.beats("Party")                      # 8 battiti: all'inizio si fidano dei colpi
        on_beat = out[::step]
        white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
        self.assertTrue(all(max(c[6:9]) >= 200 for c in on_beat))              # lampo forte sul battito
        self.assertGreaterEqual(len({tuple(c[6:9]) for c in on_beat}), 6)      # colore nuovo a ogni battito
        self.assertEqual(h.hue_i, 8 % len(head._PALETTE))
        self.assertEqual([c[white] for c in on_beat], [255] * 8)               # strobo bianco pieno su ogni battito
        self.assertEqual([c[gold] for c in on_beat], [255, 0, 0, 0, 255, 0, 0, 0])   # dorato solo a inizio battuta
        self.assertEqual([c[head.SAT2_STROBE - 1] for c in on_beat], [255] * 8)
        self.assertEqual([c[head.SAT2_GOLD - 1] for c in on_beat], [255, 0, 0, 0, 255, 0, 0, 0])
        self.assertTrue(all(c[head.SAT1_LASER - 1] == 255 and c[head.SAT2_LASER - 1] == 255 for c in on_beat))
        self.assertEqual({c[white] for c in out[5::step]}, {0})                # ...ma e' un lampo breve
        self.assertTrue(all((c[1] >= 192) != (c[2] >= 192) for c in out))      # i satelliti girano in versi opposti
        self.assertNotEqual(on_beat[0][1] >= 192, on_beat[4][1] >= 192)        # ...e invertono ogni quattro battiti
        self.assertEqual([c[0] for c in on_beat], [157, 157, 97, 97] * 2)      # il corpo cambia lato ogni due battiti

    def test_party_follows_the_grid_once_the_hits_are_proven_on_it(self):
        for kwargs in ({}, {"kick": 0.0}, {"snare": 0.9}):      # cassa, colpo generico o rullante: non cambia
            _, out, step = self.beats("Party", n=800, **kwargs)   # 80 battiti: dopo 12 colpi la griglia e' fidata
            on_beat = out[::step]
            white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
            self.assertEqual([c[white] for c in on_beat[12:]], [255] * 68)      # strobo pieno su ogni battito con colpo
            self.assertEqual([c[gold] for c in on_beat[12:]], [255, 0, 0, 0] * 17)   # dorato all'inizio di ogni battuta
            self.assertTrue(all(c[head.SAT2_GOLD - 1] == c[gold] and c[head.SAT2_STROBE - 1] == 255
                                for c in on_beat[12:]))
            self.assertTrue(all(c[head.SAT1_LASER - 1] == 255 for c in on_beat))

    def frames_of(self, profile, beats, period=0.4, **beat_extra):
        """Fotogrammi di una fila di battiti: ogni battito porta cassa e colpo, salvo ciò che si
        cambia con beat_extra (una funzione di (battito, fotogramma, passo) oppure un valore)."""
        h = head.Head()
        h.profile = profile
        base = vars(track()[0])
        step = int(round(period * 25))
        out = []
        for i in range(beats * step):
            beat = i % step == 0
            fx = types.SimpleNamespace(**{**base, "t": i * 0.04, "beat": beat, "beat_strength": 0.9 if beat else 0.0,
                                          "beat_pos": (i // step) % 4, "period": period, "energy": 0.7, "rhythm": 0.9,
                                          "level": 0.6, "kick": (0.9 if beat else 0.0), "snare": 0.0,
                                          "onset": (0.9 if beat else 0.0)})
            for key, value in beat_extra.items():
                setattr(fx, key, value(beat, i, step) if callable(value) else value)
            out.append(h.render(fx, 0.04))
        return h, out, step

    def test_a_predicted_beat_without_a_hit_gets_no_strobe(self):
        def colpo(beat, i, step):                         # i primi 16 battiti col colpo, poi solo battiti previsti
            return (0.9 if beat else 0.0) if i < 16 * step else 0.0
        h, out, step = self.frames_of("Party", 24, onset=colpo, kick=colpo)
        white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
        self.assertEqual({c[white] for c in out[::step][:16]}, {255})        # con il colpo: strobo
        for i in range(16 * step, len(out)):                                 # senza colpo: niente strobo
            self.assertEqual((out[i][white], out[i][gold], out[i][head.SAT2_STROBE - 1]), (0, 0, 0), i)
        self.assertEqual(h.accents, 24)                                      # ma su ogni battito c'e' l'accento
        self.assertEqual({c[head.SAT1_LASER - 1] for c in out[::step]}, {255})

    def test_a_strong_hit_between_beats_gets_the_strobe_when_there_is_room(self):
        def rullante(beat, i, step):                       # a meta' fra due battiti (battuti ogni 0,8 s)
            return 0.9 if i % step == step // 2 else 0.0
        _, out, step = self.frames_of("Party", 20, period=0.8, snare=rullante)
        white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
        for k in range(1, 20):
            self.assertEqual(out[k * step][white], 255, k)                                   # battito: strobo pieno
            self.assertEqual((out[k * step + step // 2][white], out[k * step + step // 2][gold]), (255, 0), k)   # in mezzo: pieno anche lui
        self.assertTrue(all(c[0] in (97, 157) for c in out))

    def test_strobe_never_exceeds_three_flashes_a_second(self):
        white = head.SAT1_STROBE - 1

        def lampi(frames):
            return (1 if frames[0][white] else 0) + sum(1 for a, b in zip(frames, frames[1:]) if a[white] == 0 and b[white])

        _, out, step = self.beats("Party", n=225, period=0.36)  # battiti ogni 0.36 s per 9 s: uno per battito
        self.assertEqual(lampi(out), 25)
        _, out, step = self.beats("Party", n=200, period=0.3)   # tre colpi ravvicinati passano, il quarto no
        self.assertEqual(lampi(out), 19)
        gold = head.GOLD - 1

        def massimo_in_un_secondo(frames):                    # strobi bianchi o dorati
            on = lambda c: bool(c[white] or c[gold])           # noqa: E731
            return max(sum(1 for i, c in enumerate(frames) if s <= i < s + 25 and on(c) and (i == 0 or not on(frames[i - 1])))
                       for s in range(len(frames)))

        self.assertLessEqual(massimo_in_un_secondo(out), 3)

    def test_a_bar_start_does_not_sneak_a_fourth_strobe_past_the_limit(self):
        h = head.Head()
        h.profile = "Party"
        base = vars(track()[0])
        white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
        out = []
        for i in range(40):                                    # colpi ai fotogrammi 0, 8 e 15: tre lampi in un secondo
            colpo = i in (0, 8, 15, 22)                        # il quarto (22) apre una battuta
            fx = types.SimpleNamespace(**{**base, "t": i * 0.04, "beat": False, "period": 0.5, "kick": 0.0, "snare": 0.0,
                                          "energy": 0.7, "rhythm": 0.9, "level": 0.6, "onset": 0.9 if colpo else 0.0})
            out.append(h.render(fx, 0.04))
        self.assertEqual(h.accents, 4)                         # l'accento c'e'...
        self.assertEqual(h.accents % 4, 0)                     # ...ed e' l'inizio di una battuta
        self.assertEqual((out[22][white], out[22][gold]), (0, 0))   # ma il limite ha bloccato il lampo: niente dorato di nascosto

    def test_ritmo_is_sober(self):
        white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
        h, out, step = self.beats("Ritmo", strength=0.6, kick=0.5)            # colpi deboli: non bastano
        self.assertEqual(h.accents, 0)
        self.assertEqual({c[white] for c in out}, {0})
        self.assertEqual({c[gold] for c in out}, {0})
        self.assertEqual({c[head.SAT1_LASER - 1] for c in out}, {0})
        self.assertEqual(h.hue_i, 0)                                        # e il colore non cambia
        _, out, step = self.beats("Ritmo")                                    # colpi forti
        on_beat = out[::step]
        self.assertEqual([c[white] for c in on_beat], [255] * 8)                    # bianco su ogni battito
        self.assertEqual([c[gold] for c in on_beat], [255, 0, 0, 0, 255, 0, 0, 0])   # dorato a inizio battuta
        self.assertTrue(all(c[head.SAT1_LASER - 1] == 255 for c in on_beat))     # laser su ogni battito
        self.assertEqual(len({tuple(x // 8 for x in c[6:9]) for c in out[step - 1::step]}), 2)   # un colore per battuta

    def test_mood_has_no_strobe_and_no_laser_and_follows_the_timbre(self):
        _, out, _ = self.beats("Mood", n=250, centroid=0.5)
        for c in out:
            self.assertEqual([c[ch - 1] for ch in (head.SAT1_STROBE, head.SAT2_STROBE, head.GOLD, head.SAT2_GOLD,
                                                   head.SAT1_LASER, head.SAT2_LASER)], [0] * 6)
            self.assertTrue(128 <= c[1] <= 140 or 192 <= c[1] <= 200)        # satelliti lenti
        last = out[-1]
        self.assertGreater(last[head.SAT1_G - 1], 0.6 * last[head.SAT1_R - 1])  # timbro medio: cammina verso il verde
        self.assertTrue(all(max(c[6:9]) > 0 for c in out))                      # ma accesi

    def test_laser_profile_blinks_alternate_beats_and_keeps_the_lights_low(self):
        h, out, step = self.beats("Laser", energy=0.5)
        self.assertEqual([c[head.SAT1_LASER - 1] for c in out[::step]][::2], [255] * 4)
        self.assertEqual([c[head.SAT2_LASER - 1] for c in out], [c[head.SAT1_LASER - 1] for c in out])   # verde uguale al rosso
        self.assertTrue(all(c[head.SAT1_LASER - 1] < 40 for c in out[step::2 * step]))   # poi svanisce
        self.assertEqual({c[head.SAT1_STROBE - 1] for c in out}, {0})
        self.assertLess(max(max(c[6:10]) for c in out), 180)
        _, loud, _ = self.beats("Laser", energy=0.9)                            # frase forte: resta acceso
        self.assertEqual({c[head.SAT1_LASER - 1] for c in loud[step:4 * step]}, {255})

    def test_a_drum_hit_between_two_beats_gets_its_strobe_and_the_beat_keeps_its_own(self):
        h = head.Head()
        h.profile = "Party"
        base = vars(track()[0])
        step = 15                                              # battiti ogni 0,6 s
        out = []
        for i in range(45):
            beat = i % step == 0
            fx = types.SimpleNamespace(**{**base, "t": i * 0.04, "beat": beat, "beat_strength": 0.9 if beat else 0.0,
                                          "beat_pos": (i // step) % 4, "period": 0.6, "kick": 0.9 if beat else 0.0,
                                          "snare": 0.9 if i == 22 else 0.0, "energy": 0.7, "rhythm": 0.9, "level": 0.6,
                                          "onset": 0.9 if beat else 0.0})
            out.append(h.render(fx, 0.04))
        white = head.SAT1_STROBE - 1
        self.assertEqual([c[white] for c in out[15:21]], [255] * 5 + [0])     # il battito ha il suo strobo (0,2 s)
        self.assertEqual([c[white] for c in out[22:28]], [255] * 5 + [0])     # il colpo in mezzo, a 0,28 s, anche lui
        self.assertEqual(out[30][white], 255)                                 # e non ruba quello del battito dopo

    def test_the_light_flash_too_never_exceeds_three_a_second(self):
        _, out, step = self.beats("Party", n=200, period=0.3)   # 200 battiti al minuto: tre lampi e uno senza
        lampi = [i for i, c in enumerate(out) if max(c[6:9]) >= 250 and (i == 0 or max(out[i - 1][6:9]) < 250)]
        self.assertLessEqual(max(sum(1 for i in lampi if s <= i < s + 25) for s in range(len(out))), 3)
        self.assertGreaterEqual(len(lampi), 6)

    def test_auto_chooses_party_or_mood_with_hysteresis(self):
        h = head.Head()
        base = vars(track()[0])
        seen = []
        for rhythm in (0.8, 0.5, 0.2, 0.5, 0.8):
            h.render(types.SimpleNamespace(**{**base, "rhythm": rhythm}), 0.04)
            seen.append(h.last)
        self.assertEqual(seen, ["Party", "Party", "Mood", "Mood", "Party"])

    def test_without_beats_the_color_follows_the_timbre_and_the_hits(self):
        h = head.Head()
        h.profile = "Party"
        base = vars(track()[0])
        frames = []
        for i in range(120):                                   # quasi 5 s senza battiti
            frames.append(h.render(types.SimpleNamespace(**{**base, "t": 10.0 + i * 0.04, "beat": False, "period": 0.5,
                                                            "onset": 1.0 if i == 100 else 0.0, "centroid": 0.35,
                                                            "kick": 0.0, "snare": 0.0}), 0.04))
        self.assertGreater(frames[95][head.SAT1_G - 1], 0.6 * frames[95][head.SAT1_R - 1])   # timbro medio: verso il giallo
        self.assertGreater(max(frames[100][6:9]), max(frames[95][6:9]) + 100)    # un colpo: la luce salta
        self.assertEqual((frames[100][head.SAT1_STROBE - 1], frames[105][head.SAT1_STROBE - 1], frames[100][head.SAT1_LASER - 1]), (255, 0, 255))   # il colpo fa partire strobo (0,2 s) e laser

    def test_silence_keeps_the_head_still_and_dark(self):
        h = head.Head()
        h.profile = "Party"
        base = vars(track()[0])
        still = [h.render(types.SimpleNamespace(**{**base, "t": i * 0.04, "beat": False, "level": 0.0, "onset": 0.0,
                                                    "kick": 0.0, "snare": 0.0}), 0.04)
                 for i in range(100)]                       # 4 s di silenzio
        self.assertTrue(h.quiet)
        for c in still:
            self.assertEqual(set(c[5:]), {0})               # tutto spento
            self.assertEqual((c[1], c[2]), (128, 128))      # satelliti alla rotazione piu' lenta
        self.assertEqual(len({c[0] for c in still}), 1)     # il corpo non si muove
        h2, out, step = self.beats("Party", n=40)           # poi parte la musica: gli accenti tornano
        self.assertFalse(h2.quiet)
        self.assertEqual({c[head.SAT1_STROBE - 1] for c in out[::step]}, {255})

    def test_auto_follows_the_rhythm(self):
        h = head.Head()
        self.assertEqual(h.profile, "Auto")
        for fx in track():
            h.render(fx, 0.04)
        self.assertEqual(h.last, "Party")
        h.render(types.SimpleNamespace(**{**vars(track()[0]), "rhythm": 0.5}), 0.04)
        self.assertEqual(h.last, "Party")                      # isteresi: nella zona dubbia resta dov'e'

    def test_blackout_keeps_the_head_where_it_is(self):
        h = head.Head()
        h.profile = "Party"
        for fx in track():
            c = h.render(fx, 0.04)
        self.assertTrue(any(c[:5]))                 # la testa si e' mossa
        dark = h.blackout()
        self.assertEqual(dark[:5], c[:5])           # pan, rotazioni e accensione restano
        self.assertEqual(set(dark[5:]), {0})
        h.profile = "Spenta"                        # anche il profilo Spenta non la riporta a casa
        self.assertEqual(h.render(track()[100], 0.04), dark)

    def test_unknown_profile_is_off(self):
        h = head.Head()
        h.profile = "Boh"
        self.assertEqual(set(h.render(track()[100], 0.04)), {0})


class HeadUdpTest(unittest.TestCase):
    def test_packet_and_delivery(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(2.0)
        self.addCleanup(rx.close)
        tx = head.HeadUdp("127.0.0.1", rx.getsockname()[1])
        self.addCleanup(tx.close)
        chans = bytes(range(22))
        p = tx.packet(chans)
        self.assertEqual(len(p), 28)                    # 6 byte di intestazione + 22 canali
        self.assertEqual((p[:4], p[4], p[5]), (b"HDM1", 1, 22))
        self.assertEqual(p[6:], chans)
        tx.send(chans)
        tx.send(chans)
        got = [rx.recv(64) for _ in range(2)]
        self.assertEqual([g[4] for g in got], [2, 3])
        self.assertEqual(tx.sent, 2)


class HeadHaTest(unittest.TestCase):
    def setUp(self):
        self.m = FakeMqtt()
        self.cmds = []
        self.h = HeadHa(self.m, base="lms-wled-bridge", profiles=head.PROFILE_NAMES,
                        on_command=lambda k, v: self.cmds.append((k, v)), version="0.3.0")

    def test_discovery(self):
        self.h.attach()
        self.h.announce()
        configs = [json.loads(p) for t, p, r in self.m.published if t.endswith("/config")]
        self.assertEqual(len(configs), 26)     # i 4 comandi di prima, 21 cursori (manca il 17), Reset
        self.assertEqual([c["unique_id"] for c in configs],
                         ["lms-wled-bridge-head-on", "lms-wled-bridge-head-effect",
                          "lms-wled-bridge-head-channel", "lms-wled-bridge-head-value"]
                         + ["lms-wled-bridge-head-ch%d" % i for i in SLIDERS]
                         + ["lms-wled-bridge-head-reset"])
        sliders = configs[4:25]
        self.assertEqual({c["mode"] for c in sliders}, {"slider"})
        self.assertTrue(all(c["min"] == 0 and c["max"] == 255 for c in sliders))
        self.assertTrue(all("entity_category" not in c for c in sliders))
        self.assertEqual(configs[25]["command_topic"], "lms-wled-bridge/head/reset/set")
        self.assertEqual(configs[24]["name"], "Canale 22")
        self.assertNotIn("lms-wled-bridge-head-ch17", [c["unique_id"] for c in configs])
        self.assertEqual(configs[1]["options"], head.PROFILE_NAMES)
        self.assertEqual([c["name"] for c in configs],
                         ["Accesa", "Effetto", "Canale", "Valore"]
                         + ["Canale %d" % i for i in SLIDERS] + ["Reset"])
        self.assertEqual(configs[0]["availability_topic"], "lms-wled-bridge/availability")
        # i nomi in Home Assistant: switch.testa_luci_accesa, select.testa_luci_effetto, ...
        topics = [t.rsplit("/", 3) for t, p, r in self.m.published if t.endswith("/config")]
        self.assertEqual([parts[1] for parts in topics], ["testa-luci"] * 26)
        self.assertEqual([parts[2] for parts in topics],
                         ["accesa", "effetto", "canale", "valore"]
                         + ["canale-%d" % i for i in SLIDERS] + ["reset"])
        self.assertEqual({t for t in self.m.subscribed},
                         {"lms-wled-bridge/head/%s/%s" % (k, kind)
                          for k in ("on", "effect", "channel", "value") + tuple("ch%d" % i for i in SLIDERS)
                          for kind in ("set", "state")} | {"lms-wled-bridge/head/reset/set"})

    def test_commands(self):
        self.h.on_message("lms-wled-bridge/head/on/set", "ON")
        self.h.on_message("lms-wled-bridge/head/effect/set", b"Ritmo")
        self.h.on_message("lms-wled-bridge/head/channel/set", "7.0")
        self.h.on_message("lms-wled-bridge/head/value/set", "300")      # saturato
        expected = {"on": True, "effect": "Ritmo", "channel": 7, "value": 255}
        expected.update({"ch%d" % i: 0 for i in SLIDERS})
        self.assertEqual(self.h.state, expected)
        self.assertEqual(self.cmds, [("on", True), ("effect", "Ritmo"), ("channel", 7), ("value", 255)])
        self.assertIn(("lms-wled-bridge/head/effect/state", "Ritmo", True), self.m.published)
        # profilo non valido e messaggi di altri dispositivi: ignorati
        self.h.on_message("lms-wled-bridge/head/effect/set", "Fuocherello")
        self.h.on_message("lms-wled-bridge/effect/set", "Onda")
        self.assertEqual(self.h.state["effect"], "Ritmo")
        # uno stato retained (al riavvio) aggiorna senza rifire il comando set
        self.h.on_message("lms-wled-bridge/head/on/state", "OFF")
        self.assertEqual(self.h.state["on"], False)
        self.assertEqual(self.cmds[-1], ("on", False))


    def test_clear_channels_zeroes_the_sliders_and_publishes_them(self):
        self.h.on_message("lms-wled-bridge/head/ch3/set", "255")
        self.h.on_message("lms-wled-bridge/head/value/set", "80")
        self.m.published.clear()
        self.h.clear_channels()
        self.assertEqual(set(self.h.state["ch%d" % i] for i in SLIDERS), {0})
        self.assertEqual(self.h.state["value"], 0)
        self.assertIn(("lms-wled-bridge/head/ch3/state", "0", True), self.m.published)
        self.assertIn(("lms-wled-bridge/head/ch16/state", "0", True), self.m.published)
        self.assertIn(("lms-wled-bridge/head/value/state", "0", True), self.m.published)

    def test_sliders_and_reset_button(self):
        self.h.attach()
        self.h.on_message("lms-wled-bridge/head/ch3/set", "255")
        self.h.on_message("lms-wled-bridge/head/ch16/set", "300")      # saturato
        self.h.on_message("lms-wled-bridge/head/ch17/set", "255")      # il 17 non ha un cursore
        self.h.on_message("lms-wled-bridge/head/reset/set", "PRESS")
        self.h.on_message("lms-wled-bridge/head/reset/set", "PRESS")
        self.assertEqual(self.cmds, [("ch3", 255), ("ch16", 255), ("reset", 1), ("reset", 1)])
        self.assertEqual((self.h.state["ch3"], self.h.state["ch16"]), (255, 255))
        self.assertNotIn("ch17", self.h.state)
        self.assertIn(("lms-wled-bridge/head/ch3/state", "255", True), self.m.published)
        self.h.publish_states()
        self.assertIn(("lms-wled-bridge/head/ch16/state", "255", True), self.m.published)


class BridgeWithHeadTest(unittest.TestCase):
    """Il bridge completo con MQTT e testa attivata (HEAD_HOST): qui la prima v0.3.1 si
    fermava all'avvio, perche' nessun test la costruiva con la testa accesa."""

    def test_bridge_with_head_announces_and_takes_commands(self):
        lms = FakeLms(wav_pcm(20.0))
        broker = FakeBroker()
        cfg = Config({"LMS_URL": "http://127.0.0.1:%d" % lms.http_port,
                      "MQTT_HOST": broker.host, "MQTT_PORT": str(broker.port),
                      "WLED_HOST": "", "PLAYER_NAME": "LED Fuoco",
                      "HEAD_HOST": "192.168.0.145"})
        cfg.lms_slimproto_port = lms.port
        self.addCleanup(lms.close)
        self.addCleanup(broker.stop)
        b = Bridge(cfg)
        self.assertIsNotNone(b.head_ha)
        self.assertEqual(b.head_udp.addr, ("192.168.0.145", 21326))
        with self.assertNoLogs("wled-bridge", level="ERROR"):
            b.run(seconds=3.0)
        topics = [t for t, p, r in broker.received]
        for topic in ("homeassistant/switch/testa-luci/accesa/config",
                      "homeassistant/select/testa-luci/effetto/config",
                      "homeassistant/number/testa-luci/canale/config",
                      "homeassistant/number/testa-luci/valore/config",
                      "homeassistant/number/testa-luci/canale-1/config",
                      "homeassistant/number/testa-luci/canale-16/config",
                      "homeassistant/number/testa-luci/canale-22/config",
                      "homeassistant/button/testa-luci/reset/config",
                      "lms-wled-bridge/head/on/state", "lms-wled-bridge/head/effect/state",
                      "lms-wled-bridge/head/ch22/state"):
            self.assertIn(topic, topics)
        self.assertNotIn("homeassistant/number/testa-luci/canale-17/config", topics)   # il 17 non ha un cursore
        broker.publish("lms-wled-bridge/head/on/set", "ON")        # da Home Assistant
        time.sleep(0.3)
        self.assertTrue(b.head_ha.state["on"])
        self.assertIn(("lms-wled-bridge/head/on/state", b"ON", True), broker.received)

    def test_without_head_host_nothing_of_the_head_exists(self):
        cfg = Config({"MQTT_HOST": "", "WLED_HOST": "", "HEAD_HOST": ""})
        self.assertFalse(cfg.head_enabled)
        b = Bridge(cfg)
        self.assertIsNone(b.head)
        self.assertIsNone(b.head_udp)
        self.assertIsNone(b.head_ha)


class BridgeHeadTest(unittest.TestCase):
    """Il bridge senza musica: che cosa riceve la testa."""

    class FakeUdp:
        def __init__(self):
            self.sent = []

        def send(self, channels):
            self.sent.append(bytes(channels))

    def make(self, on=True, effect="Manuale"):
        b = Bridge.__new__(Bridge)                 # senza __init__: niente MQTT, niente ffmpeg
        b.cfg = types.SimpleNamespace(fps=25.0)
        b.head = head.Head()
        b.head_udp = self.FakeUdp()
        b.head_ha = types.SimpleNamespace(state={"on": on, "effect": effect, "channel": 6, "value": 200})
        b.renderer = types.SimpleNamespace(analyzer=types.SimpleNamespace(fx=dsp.Features()))
        b._head_last = 0.0
        b._head_manual = 0.0
        return b

    def test_manuale_is_sent_even_without_music(self):
        b = self.make()
        b._head_blackout()
        self.assertEqual(len(b.head_udp.sent), 1)
        self.assertEqual(b.head_udp.sent[0][5], 200)       # canale 6 al valore scelto
        b._head_blackout()
        self.assertEqual(len(b.head_udp.sent), 1)          # non prima di un fotogramma
        time.sleep(0.05)
        b._head_blackout()
        self.assertEqual(len(b.head_udp.sent), 2)

    def test_other_profiles_stay_quiet_without_music(self):
        b = self.make(effect="Party")
        b._head_blackout()
        self.assertEqual(b.head_udp.sent, [])

    def test_after_the_music_the_head_goes_dark_but_stays_where_it_is(self):
        b = self.make(effect="Party")
        frames = track()
        b._head_frame(frames[100])
        self.assertEqual(len(b.head_udp.sent), 1)
        b._head_frame(frames[101])
        b._head_blackout()
        dark = b.head_udp.sent[-1]
        self.assertEqual(dark[:5], b.head_udp.sent[-2][:5])     # la testa resta dov'era
        self.assertEqual(set(dark[5:]), {0})

    def test_switched_off_sends_nothing_without_music(self):
        b = self.make(on=False)
        b._head_blackout()
        self.assertEqual(b.head_udp.sent, [])

    def test_sliders_reach_the_head_and_reset_is_channel_17(self):
        b = self.make()
        b.head_ha.state["ch6"] = 255
        b.head_ha.state["ch11"] = 255
        b.head_ha.state["channel"], b.head_ha.state["value"] = 1, 0
        b._head_blackout()
        f = b.head_udp.sent[-1]
        self.assertEqual([i + 1 for i, v in enumerate(f) if v], [6, 11])
        self.assertEqual(f[16], 0)
        b._head_manual = 0.0
        b.head_ha.state["effect"] = "Party"          # senza musica Battito non manda niente...
        b._head_blackout()
        self.assertEqual(len(b.head_udp.sent), 1)
        b.head_ha.state["ch9"] = 200
        b.cleared = []
        b.head_ha.clear_channels = lambda: b.cleared.append(1)
        Bridge._on_head_command(b, "reset", 1)          # ...ma il Reset vale con ogni profilo
        self.assertEqual(b.cleared, [1])                # qui e' un finto: l'azzera reale e' in HeadHaTest
        b._head_blackout()
        self.assertEqual(b.head_udp.sent[-1], bytes(16) + bytes([255]) + bytes(5))
        self.assertAlmostEqual(b.head.reset_left, 5.0 - 1.0 / 25.0)     # un fotogramma gia' mandato
        b._head_blackout()                              # e non prima di un fotogramma
        self.assertEqual(len(b.head_udp.sent), 2)


    def test_reset_with_the_head_off_does_not_arm_a_reset(self):
        b = self.make(on=False)
        b.cleared = []
        b.head_ha.clear_channels = lambda: b.cleared.append(1)
        Bridge._on_head_command(b, "reset", 1)
        self.assertEqual(b.cleared, [1])                # i cursori si azzerano lo stesso
        self.assertEqual(b.head.reset_left, 0.0)        # ma il reset non resta in canna
        b.head_ha.state["on"] = True                    # accendere dopo non deve farlo scattare
        b.head_ha.state["channel"], b.head_ha.state["value"] = 1, 0
        b._head_blackout()
        self.assertEqual(b.head_udp.sent[-1], bytes(22))

    def test_pause_or_stop_resets_the_head_only_if_the_music_stays_away(self):
        b = self.make(effect="Party")
        Bridge._head_music_gone(b, "play", "pause")             # pausa: il reset non parte subito
        Bridge._head_park_check(b, "pause")
        self.assertEqual(b.head.reset_left, 0.0)
        Bridge._head_music_gone(b, "pause", "play")             # riprende subito: la testa e' gia' dov'era
        b._head_park_at = time.monotonic() - 1.0                # e un reset fissato in canna si annulla
        Bridge._head_park_check(b, "play")
        self.assertEqual(b.head.reset_left, 0.0)
        b = self.make(effect="Party")
        Bridge._head_music_gone(b, "play", "pause")
        Bridge._head_park_check(b, "pause")                     # ferma da poco: niente
        self.assertEqual(b.head.reset_left, 0.0)
        b._head_park_at = time.monotonic() - 1.0                # ferma abbastanza: il reset parte
        Bridge._head_park_check(b, "pause")
        self.assertEqual(b.head.reset_left, 5.0)
        self.assertEqual(b._head_park_at, 0.0)                  # una volta sola
        b._head_blackout()                                     # il reset esce anche a musica ferma
        self.assertEqual(b.head_udp.sent[-1], bytes(16) + bytes([255]) + bytes(5))
        b = self.make(effect="Party")
        Bridge._head_music_gone(b, "stop", "stop")              # non stava suonando: niente
        self.assertEqual(getattr(b, "_head_park_at", 0.0), 0.0)
        b = self.make(effect="Manuale")
        Bridge._head_music_gone(b, "play", "stop")
        b._head_park_at = time.monotonic() - 1.0
        Bridge._head_park_check(b, "stop")                      # nel Manuale comanda Simone
        self.assertEqual(b.head.reset_left, 0.0)
        b = self.make(on=False, effect="Party")
        Bridge._head_music_gone(b, "play", "pause")
        b._head_park_at = time.monotonic() - 1.0
        Bridge._head_park_check(b, "pause")                     # testa spenta: niente
        self.assertEqual(b.head.reset_left, 0.0)

    def test_a_moved_slider_wins_over_the_old_channel_value_pair(self):
        b = self.make()                                  # coppia Canale/Valore = (6, 200)
        b.head_ha.mqtt = FakeMqtt()
        b.head_ha.topic_state = lambda key: "lms-wled-bridge/head/%s/state" % key
        Bridge._on_head_command(b, "ch9", 255)
        self.assertEqual((b.head_ha.state["channel"], b.head_ha.state["value"]), (6, 0))
        self.assertIn(("lms-wled-bridge/head/value/state", "0", True), b.head_ha.mqtt.published)
        Bridge._on_head_command(b, "on", True)           # gli altri comandi non la toccano
        self.assertEqual(len(b.head_ha.mqtt.published), 1)


if __name__ == "__main__":
    unittest.main()


def fx_at(t, **kw):
    """Un fotogramma costruito a mano (Strong va provato colpo per colpo)."""
    d = dict(t=t, beat=False, beat_strength=0.0, beat_pos=0, period=0.5, bpm=120.0, rhythm=0.9,
             onset=0.0, kick=0.0, snare=0.0, level=0.6, energy=0.7,
             bass=0.5, mid=0.5, treble=0.5, centroid=0.5)
    d.update(kw)
    return types.SimpleNamespace(**d)


class StrongTest(unittest.TestCase):
    """Strong (Simone, 20/12/2026): l'unico profilo senza il limite dei tre lampi al secondo."""

    def run_strong(self, frames):
        h = head.Head()
        h.profile = "Strong"
        return h, [h.render(fx, 0.04) for fx in frames]

    def test_gold_on_every_hit_with_no_rate_limit(self):
        frames = [fx_at(0.04 * i, onset=0.9, snare=0.8) if i % 6 == 0 else fx_at(0.04 * i)
                  for i in range(76)]                      # un colpo ogni 240 ms: oltre i tre al secondo
        h, out = self.run_strong(frames)
        gold_frames = [i for i, c in enumerate(out) if c[head.GOLD - 1] == 255]
        self.assertGreaterEqual(len(gold_frames), 20, gold_frames)        # ogni colpo ha la sua raffica
        self.assertEqual([c[head.SAT2_GOLD - 1] for c in out], [c[head.GOLD - 1] for c in out])   # tutti e due i satelliti
        self.assertGreaterEqual(h.accents, 10)
        party = head.Head()
        party.profile = "Party"
        party_gold = sum(1 for fx in frames if party.render(fx, 0.04)[head.SAT1_STROBE - 1] == 255)
        self.assertLess(party_gold, len(gold_frames))      # Party e' fermato dal limite, Strong no

    def test_kick_gets_the_white_strobe_too(self):
        frames = [fx_at(0.0, onset=1.0, kick=1.0)]
        h, out = self.run_strong(frames)
        c = out[0]
        self.assertEqual([c[head.SAT1_STROBE - 1], c[head.SAT2_STROBE - 1]], [255, 255])
        self.assertEqual([c[head.GOLD - 1], c[head.SAT2_GOLD - 1]], [255, 255])
        self.assertEqual(c[head.LIGHTS_ON - 1], 255)
        self.assertGreater(c[head.SAT1_R - 1] + c[head.SAT1_G - 1] + c[head.SAT1_B - 1], 200)   # luci accese

    def test_lasers_alternate_red_and_green(self):
        frames = []
        for k in range(4):
            t = 0.24 * k + 0.24
            frames += [fx_at(t, onset=1.0)] + [fx_at(t + 0.04 * j) for j in range(1, 6)]
        h, out = self.run_strong(frames)
        beams = [(c[head.SAT1_LASER - 1], c[head.SAT2_LASER - 1]) for c in out]
        self.assertEqual(beams[0], (0, 255))        # primo accento: verde
        self.assertEqual(beams[6], (255, 0))        # secondo: rosso
        self.assertEqual(beams[12], (0, 255))
        self.assertEqual(beams[18], (255, 0))

    def test_both_lasers_in_a_strong_phrase(self):
        frames = []
        for k in range(4):
            t = 0.5 * k + 0.5
            frames += [fx_at(t, onset=1.0, energy=0.95, beat=True, beat_pos=(k * 2) % 4)] + \
                      [fx_at(t + 0.04 * j, energy=0.95) for j in range(1, 12)]
        h, out = self.run_strong(frames)
        both = [i for i, c in enumerate(out) if c[head.SAT1_LASER - 1] == 255 and c[head.SAT2_LASER - 1] == 255]
        self.assertGreaterEqual(len(both), 10, both)        # frase forte: laser accesi insieme per la battuta

    def test_a_drum_roll_holds_the_gold_strobe(self):
        frames = [fx_at(0.04 * i, snare=0.9) for i in range(10)] + [fx_at(0.04 * i) for i in range(10, 20)]
        h, out = self.run_strong(frames)
        gold = [c[head.GOLD - 1] for c in out]
        self.assertEqual(set(gold[:10]), {255})             # tutta la rullata (0,4 s): oltre i 0,18 s di un colpo solo
        hit = head.Head()
        hit.profile = "Strong"
        one = [hit.render(fx, 0.04)[head.GOLD - 1] for fx in ([fx_at(0.0, snare=0.9)] + [fx_at(0.04 * i) for i in range(1, 10)])]
        self.assertEqual(sum(1 for v in one if v == 255), 5, one)    # un colpo solo: la raffica dura 0,18 s
        self.assertEqual(gold[-1], 0)                       # finita la rullata si spegne

    def test_auto_never_picks_strong(self):
        h = head.Head()
        h.profile = "Auto"
        for fx in track():
            h.render(fx, 0.04)
            self.assertIn(h.last, ("Party", "Mood"))

    def test_strong_rests_in_silence_and_keeps_the_never_channels_at_zero(self):
        frames = [fx_at(0.04 * i, level=0.0, onset=1.0) for i in range(40)]
        h, out = self.run_strong(frames)
        for c in out[20:]:
            self.assertEqual(c[head.GOLD - 1], 0)
            self.assertEqual(c[head.SAT1_LASER - 1], 0)
            for ch in NEVER:
                self.assertEqual(c[ch - 1], 0)
