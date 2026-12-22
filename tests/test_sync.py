"""Gestione della sync nel bridge: quali comandi manda a Lyrion e quando."""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import Bridge                                    # noqa: E402
from wledbridge.ha import NO_PLAYER                          # noqa: E402

MAC = "02:00:00:0d:04:04"


class FakeLyrion:
    def __init__(self, members=()):
        self.members = list(members)
        self.calls = []

    def sync_group(self, pid):
        self.calls.append(("group", pid))
        return list(self.members)

    def sync(self, master, pid, timeout=None):
        self.calls.append(("sync", master, pid))

    def unsync(self, pid, timeout=None):
        self.calls.append(("unsync", pid))
        self.members = []


class FakePlayer:
    def __init__(self):
        self.mac, self.connected, self.enabled, self.synced = MAC, True, True, False


class FakeHa:
    def __init__(self, sync, player):
        self.state = {"music": True, "sync": sync, "player": player}

    def snapshot(self):
        return dict(self.state), [("Salotto", "aa"), ("Camera", "bb")]

    def player_id(self, label):
        return {"Salotto": "aa", "Camera": "bb"}.get(label)


def make(members=(), sync=True, player="Salotto"):
    b = Bridge.__new__(Bridge)                # senza __init__: niente MQTT, niente ffmpeg
    b.cfg = types.SimpleNamespace(sync_mode="lyrion")
    b.lms = FakeLyrion(members)
    b.player = FakePlayer()
    b.ha = FakeHa(sync, player)
    b.force_player = None
    b._we_synced = False
    b._need_check = False
    b._next_sync_try = 0.0
    b._logged_sync = None
    b.follow = None                      # non usato in modalita' lyrion
    return b


def commands(b):
    return [c for c in b.lms.calls if c[0] != "group"]


class SyncOnTest(unittest.TestCase):
    def test_joins_the_group_of_the_chosen_player(self):
        b = make()
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [("sync", "aa", MAC)])   # "aa sync LED": aa resta il master
        self.assertTrue(b._we_synced)
        self.assertEqual(b.lms.calls[0], ("group", MAC))       # prima si legge il gruppo
        b._sync_tick(101.0, True)
        b._sync_tick(104.9, True)
        self.assertEqual(len(commands(b)), 1)                  # non si ripete subito
        b._sync_tick(105.1, True)
        self.assertEqual(len(commands(b)), 2)                  # Lyrion non l'ha fatto: si ripete

    def test_stays_quiet_when_already_in_the_group(self):
        b = make(members=["aa"])
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [])
        self.assertTrue(b._we_synced)

    def test_follows_a_new_choice(self):
        b = make(members=["bb"])                               # era con Camera, ora e' scelto Salotto
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [("sync", "aa", MAC)])

    def test_no_selection_leaves_the_group(self):
        b = make(members=["aa"], player=NO_PLAYER)
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [("unsync", MAC)])
        self.assertFalse(b._we_synced)

    def test_rejoins_after_a_lyrion_restart(self):
        b = make(members=["aa"])
        b._sync_tick(100.0, True)
        b.lms.members = []                                     # Lyrion riavviato: gruppo perso
        b._sync_tick(110.0, True)
        self.assertEqual(commands(b), [("sync", "aa", MAC)])


class SyncOffTest(unittest.TestCase):
    def test_leaves_the_group_it_made(self):
        b = make(members=["aa"], sync=False)
        b._we_synced = True
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [("unsync", MAC)])
        self.assertFalse(b._we_synced)
        n = len(b.lms.calls)
        b._sync_tick(101.0, True)
        self.assertEqual(len(b.lms.calls), n)                # autonomo: non interroga piu' Lyrion

    def test_never_touches_a_sync_made_by_hand(self):
        b = make(members=["aa"], sync=False)
        b._sync_tick(100.0, True)
        self.assertEqual(b.lms.calls, [])

    def test_group_restored_at_reconnect_is_removed(self):
        """Dopo un riavvio Lyrion ripristina il gruppo salvato: con Sync spento lo si scioglie."""
        b = make(members=["aa"], sync=False)
        b._need_check = True
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [("unsync", MAC)])

    def test_leave_group_only_if_the_bridge_made_it(self):
        b = make()
        b._leave_group()
        self.assertEqual(commands(b), [])
        b._we_synced = True
        b._leave_group()
        self.assertEqual(commands(b), [("unsync", MAC)])
        self.assertFalse(b._we_synced)


class GuardTest(unittest.TestCase):
    def test_music_off_or_player_offline_does_nothing(self):
        b = make(members=["aa"])
        b._sync_tick(100.0, False)
        self.assertEqual(b.lms.calls, [])
        b.player.connected = False
        b._sync_tick(101.0, True)
        self.assertEqual(b.lms.calls, [])
        self.assertFalse(b._we_synced)

    def test_player_virtual_never_syncs_to_itself(self):
        b = make(player=MAC)
        b._sync_tick(100.0, True)
        self.assertEqual(commands(b), [])

    def test_commands_mark_the_group_to_be_checked(self):
        b = make(sync=False)
        b._on_command("sync", False)
        self.assertTrue(b._need_check)
        b._need_check = False
        b._on_command("music", False)
        b._on_command("player", "Salotto")
        self.assertTrue(b._need_check)
        b._need_check = False
        b._on_command("effect", "Onda")
        self.assertFalse(b._need_check)
        b._on_player_event("connected")
        self.assertTrue(b._need_check)


if __name__ == "__main__":
    unittest.main()
