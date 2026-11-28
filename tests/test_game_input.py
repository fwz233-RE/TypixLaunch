"""Managed game physical edges: no device nodes, desktop, or input injection."""
import itertools
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
import hybrid_input as bridge
import hybrid_display as display
from desktop_catalog import CatalogEntry

ARM = b'\xf2\xff\x00\x01'
CLEAR = b'\xf2\xff\x00\x00'


def edge(row, col, pressed=True):
    return bytes((0xf2, row, col, int(pressed)))


class GameKeyboardTests(unittest.TestCase):
    def setUp(self):
        self.k = bridge.UInputKeyboard()
        self.k.fd = 19
        self.events = []
        self.k._write_events = Mock(side_effect=lambda events: self.events.extend(events))
        self.k.send_game(ARM)

    def send(self, row, col, pressed=True):
        self.k.send_game(edge(row, col, pressed))

    def test_simultaneous_holds_release_only_matching_key_no_pulse_or_repeat(self):
        for contact in ((2, 2), (4, 9), (5, 1), (5, 3)):
            self.send(*contact)
        self.assertEqual(self.k._game_keys, {17, 103, 29, 57})
        self.assertFalse(any(t == 1 and value != 1 for t, _code, value in self.events))
        before = list(self.events)
        self.send(2, 2)
        self.assertEqual(self.events, before)
        self.send(2, 2, False)
        self.assertEqual(self.k._game_keys, {103, 29, 57})
        self.assertEqual(self.events[-2:], [(1, 17, 0), (0, 0, 0)])
        self.send(4, 9, False); self.send(5, 1, False); self.send(5, 3, False)
        self.assertEqual(self.k._game_keys, set())

    def test_space_contacts_both_shifts_and_ctrl_are_reference_counted(self):
        self.send(4, 0); self.send(4, 10); self.send(5, 1)
        for col in range(3, 8):
            self.send(5, col)
        self.assertEqual(self.k._game_keys, {42, 29, 57})
        self.assertEqual(self.events.count((1, 57, 1)), 1)
        self.assertEqual(self.events.count((1, 42, 1)), 1)
        self.send(4, 0, False)
        for col in range(3, 7):
            self.send(5, col, False)
        self.assertEqual(self.k._game_keys, {42, 29, 57})
        self.send(5, 7, False); self.send(4, 10, False); self.send(5, 1, False)
        self.assertEqual(self.k._game_keys, set())

    def test_fn_mapping_latched_until_key_release(self):
        expected = [((1, col), 59 + col) for col in range(10)]
        expected += [((2, 9), 87), ((2, 10), 88), ((2, 0), 1), ((1, 10), 111),
                     ((4, 9), 104), ((5, 8), 102), ((5, 9), 109), ((5, 10), 107)]
        for contact, code in expected:
            with self.subTest(contact=contact):
                self.k.send_game(ARM)
                self.send(3, 0); self.send(*contact); self.send(3, 0, False)
                self.assertEqual(self.k._game_keys, {code})
                self.send(*contact, False)
                self.assertEqual(self.k._game_keys, set())

    def test_sym_mapping_shared_shift_and_latched_release(self):
        expected = [(2, c, s) for c, s in enumerate('/?`~-_=+', 1)]
        expected += [(3, c, s) for c, s in enumerate(',.\\|[]{}', 2)]
        expected += [(4, c, s) for c, s in enumerate('<>\'":', 4)]
        for row, col, char in expected:
            with self.subTest(char=char):
                self.k.send_game(ARM)
                self.send(5, 0); self.send(row, col); self.send(5, 0, False)
                key, mods = bridge.decode_key(char.encode())
                self.assertEqual(self.k._game_keys, {key} | ({42} if mods & 1 else set()))
                self.send(row, col, False)
                self.assertFalse(self.k._game_keys)
        self.send(4, 0); self.send(5, 0); self.send(2, 2)  # Shift + Sym+W = '?'
        self.send(4, 0, False)
        self.assertEqual(self.k._game_keys, {42, 53})
        self.send(2, 2, False)
        self.assertFalse(self.k._game_keys)

    def test_fn_space_stays_local_across_fn_release_and_extra_contacts(self):
        self.send(3, 0); self.send(5, 3); self.send(3, 0, False); self.send(5, 4)
        self.send(5, 3, False)
        self.assertEqual(self.events, [])
        self.send(5, 4, False); self.send(5, 7)
        self.assertEqual(self.k._game_keys, {57})
        self.send(3, 0); self.send(5, 5); self.send(5, 7, False)
        self.assertEqual(self.k._game_keys, {57})  # Held plain Space keeps its meaning.

    def test_reserved_chords_blocked_in_every_press_order(self):
        for target in ((1, 10), *((1, c) for c in range(10)), (2, 9), (2, 10)):
            for order in itertools.permutations(((5, 1), (5, 2), target)):
                with self.subTest(target=target, order=order):
                    self.k.send_game(ARM); self.events.clear(); self.send(3, 0)
                    held = set()
                    for contact in order:
                        self.send(*contact)
                    for kind, key, value in self.events:
                        if kind == bridge.EV_KEY:
                            held.add(key) if value else held.discard(key)
                        self.assertFalse({29, 56} <= held and bridge.HOST_CONTROL_KEYS & held)
                    for contact in reversed(order):
                        self.send(*contact, False)
                    self.assertFalse(self.k._game_keys)
        self.assertNotIn(99, bridge.KEYS)  # SysRq is never registered or addressable.

    def test_reset_disarms_and_reconnect_never_inherits_keys(self):
        self.send(2, 2); self.send(5, 1)
        self.k.send_game(CLEAR)
        self.assertFalse(self.k._game_keys)
        self.assertFalse(self.k._game_contacts)
        self.assertFalse(self.k._game_armed)
        with self.assertRaises(ValueError):
            self.send(2, 2)
        self.k.send_game(ARM)
        self.send(2, 2, False)  # A stale release cannot press anything.
        self.assertFalse(self.k._game_keys)
        self.send(2, 2)
        self.assertEqual(self.k._game_keys, {17})

    def test_malformed_packets_clear_and_disarm_no_arbitrary_evdev(self):
        for data in (b'', b'\xf2', b'\xf2\x01\x01\x02', edge(0, 1), edge(6, 0),
                     edge(5, 11), edge(255, 1), edge(99, 0), ARM + b'x', 'a', None):
            with self.subTest(data=data):
                self.k.send_game(ARM); self.send(2, 2)
                with self.assertRaises(ValueError):
                    self.k.send_game(data)
                self.assertFalse(self.k._game_keys)
                self.assertFalse(self.k._game_armed)

    def test_old_firmware_logical_send_and_mixed_mode_reset(self):
        self.k.release_game(); self.k.send(b'a')
        self.assertIn((1, 30, 1), self.events)
        self.assertIn((1, 30, 0), self.events)
        self.k.send_game(ARM); self.send(5, 1)
        with self.assertRaises(ValueError):
            self.k.send(b'a')
        self.assertFalse(self.k._game_armed)
        self.assertFalse(self.k._game_keys)

    def test_nonblocking_write_failure_destroys_device_and_clears_state(self):
        for result in (0, BlockingIOError('full')):
            keyboard = bridge.UInputKeyboard()
            keyboard.fd, keyboard._created = 19, True
            fake = types.SimpleNamespace(ioctl=Mock())
            with patch.dict(sys.modules, {'fcntl': fake}), patch.object(bridge.os, 'close') as close, \
                    patch.object(bridge.os, 'write', side_effect=result if isinstance(result, Exception) else None,
                                 return_value=result if isinstance(result, int) else None):
                keyboard.send_game(ARM)
                with self.assertRaises(OSError):
                    keyboard.send_game(edge(2, 2))
                self.assertIsNone(keyboard.fd)
                self.assertFalse(keyboard._game_keys)
                self.assertFalse(keyboard._game_armed)
                fake.ioctl.assert_called_once_with(19, bridge.UI_DEV_DESTROY)
                close.assert_called_once_with(19)

    def test_real_uinput_packets_keep_down_and_up_in_separate_writes(self):
        keyboard = bridge.UInputKeyboard()
        keyboard.fd, keyboard._created = 19, True
        fake = types.SimpleNamespace(ioctl=Mock())
        with patch.dict(sys.modules, {'fcntl': fake}), patch.object(bridge.os, 'close'), \
                patch.object(bridge.os, 'write', side_effect=lambda _fd, data: len(data)) as write:
            keyboard.send_game(ARM)
            write.assert_not_called()
            keyboard.send_game(edge(2, 2))
            keyboard.send_game(edge(5, 1))
            keyboard.send_game(edge(2, 2, False))
            packets = [[bridge.EVENT.unpack_from(call.args[1], offset)[2:]
                        for offset in range(0, len(call.args[1]), bridge.EVENT.size)]
                       for call in write.call_args_list]
            self.assertEqual(packets, [[(1, 17, 1), (0, 0, 0)],
                                       [(1, 29, 1), (0, 0, 0)],
                                       [(1, 17, 0), (0, 0, 0)]])
            keyboard.close()
            last = write.call_args.args[1]
            self.assertEqual(bridge.EVENT.unpack_from(last)[2:], (1, 29, 0))
            self.assertFalse(keyboard._game_keys)
            fake.ioctl.assert_called_once_with(19, bridge.UI_DEV_DESTROY)

    def test_every_matrix_combination_stays_in_fixed_key_allowlist(self):
        for fn, sym in itertools.product((False, True), repeat=2):
            for row in range(1, 6):
                for col in range(11):
                    self.k.send_game(ARM)
                    if fn: self.send(3, 0)
                    if sym: self.send(5, 0)
                    self.send(row, col)
                    self.assertTrue(self.k._game_keys <= bridge.KEYS)


class GameDisplayTests(unittest.TestCase):
    def setUp(self):
        self.validator = Mock(return_value=True)
        self.d = display.DisplaySupervisor(entry_validator=self.validator)
        self.d.phase = 'claimed'
        self.d.keyboard = Mock()
        self.d.entry = CatalogEntry('mixos-doom', 'Doom', 0, display.MANAGED_GAME_ARGV['mixos-doom'])

    def test_only_exact_trusted_game_argv_accepts_edges(self):
        for identifier, argv in display.MANAGED_GAME_ARGV.items():
            self.d.entry = CatalogEntry(identifier, identifier, 0, argv)
            self.d.input(ARM); self.d.input(edge(2, 2))
            self.d.keyboard.send_game.assert_called_with(edge(2, 2))
        for entry in (CatalogEntry('mixos-doom', 'Doom', 0, ('/usr/games/chocolate-doom',)),
                      CatalogEntry('retroarch', 'RetroArch', 0, ('/usr/bin/retroarch',)),
                      CatalogEntry('fake', 'Doom', 0, display.MANAGED_GAME_ARGV['mixos-doom']),
                      CatalogEntry('mixos-desktop', 'Desktop', 0, ('/usr/bin/labwc-pi',))):
            self.d.entry = entry
            self.d.keyboard.reset_mock()
            with self.assertRaises(ValueError):
                self.d.input(ARM)
            self.d.keyboard.send_game.assert_not_called()
        self.d.entry = CatalogEntry('retroarch', 'RetroArch', 0, display.MANAGED_GAME_ARGV['retroarch'])
        self.validator.return_value = False
        with self.assertRaises(ValueError):
            self.d.input(ARM)
        self.d.keyboard.release_game.assert_called()

    def test_claim_mode_and_stop_boundaries(self):
        for phase in ('idle', 'starting', 'mapping', 'ready', 'claiming', 'stopping'):
            self.d.phase = phase
            with self.assertRaises(ValueError):
                self.d.input(edge(2, 2))
        self.d.phase = 'claimed'
        self.d.input(ARM)
        self.d.keyboard.send_game.assert_called_once_with(ARM)
        keyboard = self.d.keyboard
        self.d.touch_uncertain = True
        with self.assertRaises(RuntimeError):
            self.d.stop()
        keyboard.close.assert_called_once_with()
        self.assertIsNone(self.d.keyboard)

    def test_other_apps_keep_existing_keyboard_cleanup_order(self):
        self.d.entry = CatalogEntry('foot', 'Terminal', 0, ('/usr/bin/foot',))
        self.d.touch_uncertain = True
        keyboard = self.d.keyboard
        with self.assertRaises(RuntimeError):
            self.d.stop()
        keyboard.close.assert_not_called()
        self.assertIs(self.d.keyboard, keyboard)

    def test_legacy_game_packets_remain_logical_and_arm_validation_not_per_edge(self):
        self.d.input(b'a'); self.d.keyboard.send.assert_called_once_with(b'a')
        self.d.input(ARM); self.d.input(edge(2, 2)); self.d.input(edge(2, 2, False))
        self.validator.assert_called_once_with(self.d.entry)
        self.d.input(CLEAR)
        self.validator.assert_called_once_with(self.d.entry)


if __name__ == '__main__':
    unittest.main()
