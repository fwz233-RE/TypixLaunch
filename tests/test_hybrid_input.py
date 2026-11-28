"""Graphical key bridge tests use no device nodes or input injection."""
import errno
import struct
import sys
import types
import unittest
from unittest.mock import Mock, patch

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
import hybrid_input as bridge


class GraphicalKeyTests(unittest.TestCase):
    def test_ascii_and_modifiers(self):
        for byte in range(128):
            if byte == 8:  # Ctrl+H, unlike the dedicated DEL backspace encoding.
                self.assertEqual(bridge.decode_key(bytes([byte])), (35, 4))
            key, mods = bridge.decode_key(bytes([byte]))
            self.assertIn(key, bridge.KEYS)
            self.assertIn(mods, range(8))
        self.assertEqual(bridge.decode_key(b'A'), (30, 1))
        self.assertEqual(bridge.decode_key(b'\x1ba'), (30, 2))
        self.assertEqual(bridge.decode_key(b'\x1b\x01'), (30, 6))
        self.assertEqual(bridge.decode_key(b'\x1e'), (7, 5))
        self.assertEqual(bridge.decode_key(b'\x1f'), (12, 5))
        self.assertEqual(bridge.decode_key(b'\x1b[32;2u'), (57, 1))

    def test_navigation_and_function_keys_all_modifiers(self):
        for letter, code in bridge.SPECIAL.items():
            self.assertEqual(bridge.decode_key(('\x1b[' + letter).encode()), (code, 0))
            for mod in range(1, 9):
                self.assertEqual(bridge.decode_key(f'\x1b[1;{mod}{letter}'.encode()), (code, mod - 1))
        for number, code in bridge.TILDE.items():
            self.assertEqual(bridge.decode_key(f'\x1b[{number}~'.encode()), (code, 0))
            for mod in range(1, 9):
                data = f'\x1b[{number};{mod}~'.encode()
                if mod >= 7 and code not in (104, 109):
                    with self.assertRaisesRegex(ValueError, 'reserved'):
                        bridge.decode_key(data)
                else:
                    self.assertEqual(bridge.decode_key(data), (code, mod - 1))
        for offset, letter in enumerate('PQRS'):
            self.assertEqual(bridge.decode_key(('\x1bO' + letter).encode()), (59 + offset, 0))
            for mod in range(2, 9):
                data = f'\x1b[1;{mod}{letter}'.encode()
                if mod >= 7:
                    with self.assertRaisesRegex(ValueError, 'reserved'):
                        bridge.decode_key(data)
                else:
                    self.assertEqual(bridge.decode_key(data), (59 + offset, mod - 1))

    def test_rejects_strings_paste_unknown_csi_and_nonascii(self):
        for value in (b'', 'a', None, b'ab', b'\xff', '笔记'.encode(), b'x' * 25,
                      b'\x1b[999~', b'\x1b[1;9A', b'\x1b[2J', b'\x1b[200~', b'\x1b]52;evil'):
            with self.subTest(value=value), self.assertRaises((ValueError, UnicodeError)):
                bridge.decode_key(value)

    def test_uinput_creation_and_bounded_press_release(self):
        fake = types.SimpleNamespace(ioctl=Mock())
        # O_NOFOLLOW is not exported on Windows, but the implementation is Linux-only.
        with patch.dict(sys.modules, {'fcntl': fake}), patch.object(bridge.sys, 'platform', 'linux'), \
             patch.object(bridge.os, 'O_NOFOLLOW', 0x20000, create=True), \
             patch.object(bridge.os, 'O_CLOEXEC', 0x80000, create=True), \
             patch.object(bridge.os, 'O_NONBLOCK', 0x800, create=True), \
             patch.object(bridge.os, 'open', return_value=19) as opened, \
             patch.object(bridge.os, 'close') as closed, \
             patch.object(bridge.os, 'write', side_effect=lambda _fd, data: len(data)) as write:
            keyboard = bridge.UInputKeyboard()
            keyboard.open()
            self.assertEqual(opened.call_args.args[0], '/dev/uinput')
            self.assertTrue(opened.call_args.args[1] & 0x800)
            setup = next(c.args[2] for c in fake.ioctl.call_args_list if c.args[1] == bridge.UI_DEV_SETUP)
            self.assertEqual(len(setup), 92)
            self.assertEqual(struct.unpack('=HHHH80sI', setup)[4].rstrip(b'\0'), b'MixOS graphical keyboard')
            keyboard.send(b'\x1b[1;8A')
            packet = write.call_args.args[1]
            events = [bridge.EVENT.unpack_from(packet, at)[2:] for at in range(0, len(packet), bridge.EVENT.size)]
            self.assertEqual(events, [(1, 42, 1), (1, 56, 1), (1, 29, 1), (1, 103, 1), (0, 0, 0),
                                      (1, 103, 0), (1, 29, 0), (1, 56, 0), (1, 42, 0), (0, 0, 0)])
            write.side_effect = BlockingIOError(errno.EAGAIN, 'backpressure')
            with self.assertRaises(OSError):
                keyboard.send(b'a')
            self.assertIsNone(keyboard.fd)
            keyboard.close()
            closed.assert_called_once_with(19)
            fake.ioctl.assert_any_call(19, bridge.UI_DEV_DESTROY)

    def test_uinput_registers_pointer_capabilities_and_bounded_mouse_events(self):
        fake = types.SimpleNamespace(ioctl=Mock())
        with patch.dict(sys.modules, {'fcntl': fake}), patch.object(bridge.sys, 'platform', 'linux'), \
             patch.object(bridge.os, 'O_NOFOLLOW', 0x20000, create=True), \
             patch.object(bridge.os, 'O_CLOEXEC', 0x80000, create=True), \
             patch.object(bridge.os, 'O_NONBLOCK', 0x800, create=True), \
             patch.object(bridge.os, 'open', return_value=21), \
             patch.object(bridge.os, 'close'), \
             patch.object(bridge.os, 'write', side_effect=lambda _fd, data: len(data)) as write:
            mouse = bridge.UInputKeyboard()
            mouse.open()
            fake.ioctl.assert_any_call(21, bridge.UI_SET_EVBIT, bridge.EV_REL)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_RELBIT, bridge.REL_X)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_RELBIT, bridge.REL_Y)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_RELBIT, bridge.REL_WHEEL)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_RELBIT, bridge.REL_HWHEEL)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_RELBIT, bridge.REL_WHEEL_HI_RES)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_RELBIT, bridge.REL_HWHEEL_HI_RES)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_KEYBIT, bridge.BTN_LEFT)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_KEYBIT, bridge.BTN_RIGHT)
            fake.ioctl.assert_any_call(21, bridge.UI_SET_KEYBIT, bridge.BTN_MIDDLE)

            mouse.move(0, -32)
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(2, 0, 0), (2, 1, -32), (0, 0, 0)])
            mouse.click()
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(1, bridge.BTN_LEFT, 1), (0, 0, 0),
                                      (1, bridge.BTN_LEFT, 0), (0, 0, 0)])
            mouse.click(middle=True)
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(1, bridge.BTN_MIDDLE, 1), (0, 0, 0),
                                      (1, bridge.BTN_MIDDLE, 0), (0, 0, 0)])
            mouse.set_button(bridge.BTN_LEFT, True)
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(1, bridge.BTN_LEFT, 1), (0, 0, 0)])
            mouse.release_buttons()
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(1, bridge.BTN_LEFT, 0), (0, 0, 0)])
            mouse.scroll(v120=60)
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(2, bridge.REL_WHEEL_HI_RES, 60), (0, 0, 0)])
            mouse.scroll(v120=80)
            events = [bridge.EVENT.unpack_from(write.call_args.args[1], at)[2:]
                      for at in range(0, len(write.call_args.args[1]), bridge.EVENT.size)]
            self.assertEqual(events, [(2, bridge.REL_WHEEL_HI_RES, 80),
                                      (2, bridge.REL_WHEEL, 1), (0, 0, 0)])

    def test_pointer_capability_failure_closes_unpublished_device(self):
        def ioctl(_fd, request, *_args):
            if request == bridge.UI_SET_RELBIT:
                raise OSError('relative input unavailable')

        fake = types.SimpleNamespace(ioctl=Mock(side_effect=ioctl))
        with patch.dict(sys.modules, {'fcntl': fake}), patch.object(bridge.sys, 'platform', 'linux'), \
             patch.object(bridge.os, 'O_NOFOLLOW', 0x20000, create=True), \
             patch.object(bridge.os, 'O_CLOEXEC', 0x80000, create=True), \
             patch.object(bridge.os, 'O_NONBLOCK', 0x800, create=True), \
             patch.object(bridge.os, 'open', return_value=22), patch.object(bridge.os, 'close') as closed:
            mouse = bridge.UInputKeyboard()
            with self.assertRaisesRegex(OSError, 'relative'):
                mouse.open()
            self.assertIsNone(mouse.fd)
            closed.assert_called_once_with(22)
            self.assertFalse(any(call.args[1] == bridge.UI_DEV_CREATE
                                 for call in fake.ioctl.call_args_list))

    def test_setup_failure_closes_device_without_publishing_it(self):
        fake = types.SimpleNamespace(ioctl=Mock(side_effect=OSError('permission')))
        with patch.dict(sys.modules, {'fcntl': fake}), patch.object(bridge.sys, 'platform', 'linux'), \
             patch.object(bridge.os, 'O_NOFOLLOW', 0x20000, create=True), \
             patch.object(bridge.os, 'O_CLOEXEC', 0x80000, create=True), \
             patch.object(bridge.os, 'O_NONBLOCK', 0x800, create=True), \
             patch.object(bridge.os, 'open', return_value=20), patch.object(bridge.os, 'close') as closed:
            keyboard = bridge.UInputKeyboard()
            with self.assertRaises(OSError):
                keyboard.open()
            self.assertIsNone(keyboard.fd)
            closed.assert_called_once_with(20)


if __name__ == '__main__':
    unittest.main()
