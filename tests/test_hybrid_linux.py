"""Hybrid Linux contract/security tests; no serial, SSH, DRM or systemd operations."""
import os
from pathlib import Path
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from _support import ROOT
import mixosd as host
import hybrid_probe
from protocol import (Frame, Decoder, Channel as C, Type as T, app_identity, app_open,
                      app_list, unpack_app_identity, unpack_app_open, unpack_app_list)


class Shell:
    def __init__(self, cols, rows, app):
        self.dimensions, self.app, self.closed = (cols, rows), app, False
    def close(self):
        self.closed = True
    def resize(self, cols, rows):
        self.dimensions = cols, rows


class Net:
    def __init__(self):
        self.kind, self.session, self.calls = None, 0, []
    def busy(self):
        return self.kind is not None
    def start(self, kind, session, request, timeout):
        self.kind, self.session = kind, session
        self.calls.append((kind, session))
        return True
    def close(self):
        self.kind, self.session = None, 0
    def poll(self):
        return None


class Registry:
    def __init__(self):
        self.generation = 7
        self.entries = (host.AppEntry('notes', '笔记', argv=('/fixed/notes',)),
                        host.AppEntry('weston-flower', '花朵', mode=1, argv=('/usr/bin/weston-flower',)))
    def refresh(self):
        return self.entries
    def entry(self, identifier, generation):
        return next((e for e in self.entries if e.id == identifier and generation == self.generation), None)


class Display:
    def __init__(self):
        self.events, self.started, self.stops, self.claims = [], [], 0, 0
        self.fail_stop = False
        self.inputs = []
    def input(self, data):
        self.inputs.append(data)
    def start(self, entry, cols, rows):
        self.started.append((entry, cols, rows))
    def poll(self):
        value = self.events.pop(0) if self.events else None
        if isinstance(value, Exception):
            raise value
        return value
    def claim(self):
        self.claims += 1
        return False
    def stop(self):
        if self.fail_stop:
            raise OSError('still owns DRM')
        self.stops += 1


class WireTests(unittest.TestCase):
    def test_exact_contract_numbers(self):
        self.assertEqual((C.APP, T.CLOSED), (7, 23))
        self.assertEqual([int(getattr(T, name)) for name in (
            'APP_LIST_REQUEST', 'APP_LIST', 'APP_OPEN', 'APP_OPENED', 'APP_STOP', 'APP_STOPPED',
            'DISPLAY_CLAIM', 'DISPLAY_CLAIMED', 'DISPLAY_RELEASE', 'DISPLAY_RELEASED')],
            list(range(112, 122)))

    def test_exact_open_and_identity_not_interchangeable(self):
        payload = struct.pack('<IHHB', 0x12345678, 80, 28, 5) + b'notes'
        self.assertEqual(app_open(0x12345678, 80, 28, 'notes'), payload)
        self.assertEqual(unpack_app_open(payload), (0x12345678, 80, 28, 'notes'))
        identity = struct.pack('<IB', 0x12345678, 5) + b'notes'
        self.assertEqual(app_identity(0x12345678, 'notes'), identity)
        self.assertEqual(unpack_app_identity(identity), (0x12345678, 'notes'))
        with self.assertRaises(ValueError):
            unpack_app_open(identity)

    def test_empty_utf8_list_and_max_entries(self):
        self.assertEqual(app_list(9, ()), (b'\x01\x09\0\0\0\0\0',))
        entry = host.AppEntry('notes', '笔记', icon=4)
        packed = app_list(9, [entry])[0]
        self.assertEqual(packed[:15], struct.pack('<BIBBBBHHBB', 1, 9, 1, 0, 0, 4, 80, 28, 5, 6))
        self.assertEqual(unpack_app_list(packed)[3].title, '笔记')
        with self.assertRaises(ValueError):
            app_list(1, [host.AppEntry('n%d' % n, 'x') for n in range(129)])

    def test_malformed_payloads_and_frame_roundtrip(self):
        for value in ('../sh', 'Notes', 'name with spaces', 'x' * 33, '', '笔记'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app_identity(1, value)
        for payload in (b'', b'\0' * 8, app_open(1, 80, 28, 'notes') + b'x',
                        struct.pack('<IHHB', 1, 0, 28, 5) + b'notes'):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                unpack_app_open(payload)
        frame = Frame(C.APP, T.APP_OPEN, 20, 9, 2, app_open(9, 80, 28, 'notes'))
        self.assertEqual(list(Decoder().feed(frame.encode())), [frame])


class RegistryTests(unittest.TestCase):
    """Real catalog + wire registry, with only executable locations simulated."""
    def setUp(self):
        import desktop_catalog
        from test_desktop_catalog import CHROMIUM, MOUSEPAD
        samples = {
            'chromium': CHROMIUM,
            'org.xfce.mousepad': MOUSEPAD,
            'foot': '[Desktop Entry]\nType=Application\nName=Foot\nExec=foot\nIcon=utilities-terminal\nTerminal=false\n',
            'lxterminal': '[Desktop Entry]\nType=Application\nName=LXTerminal\nExec=/usr/bin/lxterminal\nIcon=utilities-terminal\nTerminal=false\n',
            'pcmanfm': '[Desktop Entry]\nType=Application\nName=文件管理器\nExec=/usr/bin/pcmanfm %F\nIcon=system-file-manager\nTerminal=false\n',
        }
        self.catalog_module, self.samples = desktop_catalog, samples
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.apps = self.root / 'applications'
        self.apps.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.executables = {}
        for argv in desktop_catalog.APPROVED_GRAPHICAL.values():
            binary = self.bin / argv[0].rsplit('/', 1)[1]
            binary.write_bytes(b'fixture only, never executed')
            binary.chmod(0o755)
            self.executables[argv[0]] = binary
        self.catalog = desktop_catalog.DesktopCatalog(
            (self.apps,), executable_check=self.check_executable,
            trust_check=self.trust, locale='zh_CN.UTF-8')
        self.denied = set()
        self.checked = []
        self.registry = host.DesktopRegistry(catalog=self.catalog)

    def check_executable(self, path):
        self.checked.append(path)
        binary = self.executables.get(path)
        return binary is not None and self.catalog_module.is_safe_executable(
            binary, trust_check=self.trust, roots=(self.bin,))

    def trust(self, path, info):
        # Only these temporary fixtures bypass production root ownership checks.
        return path not in self.denied

    def desktop(self, identifier='foot', **fields):
        values = {'Type': 'Application', 'Name': '终端',
                  'Exec': '/usr/bin/foot', 'Icon': 'foot',
                  'Terminal': 'false', 'X-MixOS-Mode': 'linux_display'}
        values.update(fields)
        text = '[Desktop Entry]\n' + ''.join(k + '=' + v + '\n' for k, v in values.items())
        path = self.apps / (identifier + '.desktop')
        path.write_text(text, encoding='utf-8')
        return path

    def test_profile_without_drm_does_not_publish_unlaunchable_gui_entries(self):
        self.desktop()
        disabled = host.DesktopRegistry(catalog=self.catalog, graphical_enabled=False)
        self.assertEqual(disabled.refresh(), ())

    def test_utf8_and_content_generation_retained(self):
        import hashlib
        self.desktop()
        entry = self.registry.refresh()[0]
        generation = self.registry.generation
        self.assertEqual((entry.title, entry.mode, entry.icon), ('终端', 1, 1))
        signature = (b''.join(app_list(1, self.registry.entries)) +
                     repr(tuple(self.registry.entries)).encode('utf-8'))
        self.assertEqual(generation, int.from_bytes(hashlib.sha256(signature).digest()[:4], 'little') or 1)
        self.assertEqual(unpack_app_list(app_list(generation, [entry])[0])[3].title, '终端')
        self.checked.clear()
        self.assertIs(self.registry.entry('foot', generation), entry)
        self.assertIn('/usr/bin/foot', self.checked)
        self.registry.refresh()
        self.assertEqual(self.registry.generation, generation)
        self.desktop(Name='Changed')
        self.registry.refresh()
        self.assertNotEqual(self.registry.generation, generation)
        self.assertIsNone(self.registry.entry('foot', generation))
        self.assertIsNone(self.registry.entry('unknown', self.registry.generation))

    def test_real_five_gui_records_use_fixed_vectors_and_wire_mode(self):
        for identifier, text in self.samples.items():
            (self.apps / (identifier + '.desktop')).write_text(text, encoding='utf-8')
        entries = self.registry.refresh()
        self.assertEqual([e.id for e in entries], sorted(self.samples))
        self.assertEqual(len(entries), 5)
        for index, payload in enumerate(app_list(self.registry.generation, entries)):
            generation, total, position, decoded = unpack_app_list(payload)
            entry = entries[index]
            self.assertEqual((generation, total, position), (self.registry.generation, 5, index))
            self.assertEqual((decoded.id, decoded.mode, decoded.cols, decoded.rows),
                             (entry.id, 1, 80, 28))
            self.assertEqual(entry.argv, self.catalog_module.APPROVED_GRAPHICAL[entry.id])
            self.assertTrue(all('%' not in arg for arg in entry.argv))
            self.assertIs(self.registry.entry(entry.id, generation), entry)
        self.assertEqual(next(e for e in entries if e.id == 'org.xfce.mousepad').argv,
                         ('/usr/bin/mousepad', '--disable-server'))

    def test_unknown_safe_icon_name_uses_generic(self):
        self.desktop(Icon='vendor-unfamiliar-icon')
        self.assertEqual(self.registry.refresh()[0].icon, 0)

    def test_malicious_exec_fields_are_rejected_not_ignored(self):
        for command in ('/usr/bin/foot;rm -rf /', '/usr/bin/foot %U',
                        '/bin/sh -c evil', 'env A=B foot', 'foot --help',
                        'foot -e /bin/sh', 'foot $(id)'):
            with self.subTest(command=command):
                self.desktop(Exec=command)
                self.assertEqual(self.registry.refresh(), ())

    def test_hidden_oversized_bad_mode_icons_names(self):
        for fields in ({'Hidden': 'true'}, {'NoDisplay': 'true'}, {'DBusActivatable': 'invalid'},
                       {'Terminal': 'true'}, {'X-MixOS-Mode': 'terminal'},
                       {'Icon': 'bad\x1bicon'}, {'Name': '中' * 22}, {'Name': 'bad\x1bname'},
                       {'Name': 'bad\u202ename'}, {'X-MixOS-Cols': '0'}, {'TryExec': '/bin/sh'},
                       {'Path': '/tmp'}, {'Type': 'Link'}):
            with self.subTest(fields=fields):
                self.desktop(**fields)
                self.assertEqual(self.registry.refresh(), ())
        path = self.desktop()
        for data in (b'x' * (self.catalog.MAX_FILE + 1), b'\xff\xfeinvalid',
                     path.read_bytes() + b'\0'):
            path.write_bytes(data)
            self.assertEqual(self.registry.refresh(), ())
        self.desktop().rename(self.apps / '.foot.desktop')
        self.assertEqual(self.registry.refresh(), ())

    def test_duplicate_keys_sections_and_cross_roots(self):
        path = self.desktop()
        base = path.read_text(encoding='utf-8')
        for suffix in ('Name=duplicate\n', '[Desktop Action Evil]\nExec=evil\n', '[DEFAULT]\nExec=evil\n'):
            path.write_text(base + suffix, encoding='utf-8')
            self.assertEqual(self.registry.refresh(), ())
        path.write_text(base, encoding='utf-8')
        other = self.root / 'other'
        other.mkdir()
        self.catalog.roots = (self.apps, other)
        for text in (base, '[broken', base + 'Hidden=true\n'):
            (other / path.name).write_text(text, encoding='utf-8')
            self.assertEqual(self.registry.refresh(), ())
        (other / path.name).unlink()
        self.assertEqual([e.id for e in self.registry.refresh()], ['foot'])

    def test_symlink_metadata_roots_and_untrusted_executables_rejected(self):
        path = self.desktop()
        binary = self.executables['/usr/bin/foot']
        original_lstat = Path.lstat
        for target in (path, self.apps, binary, self.bin):
            with self.subTest(target=target):
                if os.name == 'nt':
                    # Windows uses the path-based reader; simulate lstat to
                    # avoid requiring privileges to create Windows symlinks.
                    def link_info(p, *args, **kwargs):
                        if p == target:
                            return os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9)
                        return original_lstat(p, *args, **kwargs)
                    with patch.object(Path, 'lstat', link_info):
                        self.assertEqual(self.registry.refresh(), ())
                else:
                    # Exercise actual links; executable links are allowed only
                    # when all traversed paths retain their trusted ownership.
                    saved = target.with_name(target.name + '.real')
                    self.denied.add(saved)
                    is_directory = target.is_dir()
                    target.rename(saved)
                    try:
                        target.symlink_to(saved, target_is_directory=is_directory)
                        self.assertEqual(self.registry.refresh(), ())
                    finally:
                        if target.is_symlink():
                            target.unlink()
                        saved.rename(target)
                self.assertEqual([e.id for e in self.registry.refresh()], ['foot'])

    def test_missing_or_nonexecutable_binary_rechecked_before_open(self):
        self.desktop()
        entry = self.registry.refresh()[0]
        generation = self.registry.generation
        self.assertIs(self.registry.entry('foot', generation), entry)
        with patch.object(self.catalog_module.os, 'access', return_value=False):
            self.assertIsNone(self.registry.entry('foot', generation))
            self.assertEqual(self.registry.refresh(), ())
        self.registry.refresh()
        generation = self.registry.generation
        self.executables['/usr/bin/foot'].unlink()
        self.assertIsNone(self.registry.entry('foot', generation))
        self.assertEqual(self.registry.refresh(), ())
        self.assertNotEqual(self.registry.generation, generation)

    def test_directory_budget_fails_closed(self):
        self.desktop()
        (self.apps / 'unrelated').touch()
        self.catalog.MAX_SCANNED = 1
        self.assertEqual(self.registry.refresh(), ())
        self.catalog.MAX_SCANNED = 2
        self.assertEqual([e.id for e in self.registry.refresh()], ['foot'])

    def test_homepage_metadata_cannot_reintroduce_notes_or_translate(self):
        self.assertEqual(self.registry.refresh(), ())  # Executables alone add nothing.
        for identifier in ('notes', 'translate', 'shell', 'agent', 'evil'):
            self.desktop(identifier, Exec='/usr/local/lib/mixos/apps/' + identifier)
        self.assertEqual(self.registry.refresh(), ())
        # Even copying a fully reviewed GUI command into their records cannot
        # make home-screen IDs appear in the production GUI catalog.
        for identifier in ('notes', 'translate'):
            self.desktop(identifier)
        self.desktop('weston-flower', Exec='/usr/bin/weston-flower')
        self.assertEqual(self.registry.refresh(), ())
        self.desktop()
        self.assertEqual([e.id for e in self.registry.refresh()], ['foot'])
        for identifier in ('notes', 'translate', 'weston-flower'):
            self.assertIsNone(self.registry.entry(identifier, self.registry.generation))

    def test_wrapper_rejects_unreviewed_catalog_entries_and_rechecks_vectors(self):
        invalid = (host.AppEntry('notes', 'Notes', argv=('/usr/local/lib/mixos/apps/notes',)),
                   host.AppEntry('foot', 'Foot', mode=0, argv=('/usr/bin/foot',)),
                   host.AppEntry('unknown', 'Unknown', mode=1, argv=('/usr/bin/foot',)),
                   host.AppEntry('foot', 'Foot', mode=1, argv=('/bin/sh',)))
        for entry in invalid:
            with self.subTest(entry=entry):
                with patch.object(self.catalog, 'refresh', return_value=(entry,)):
                    with self.assertRaises(ValueError):
                        self.registry.refresh()
                self.registry.entries = (entry,)
                self.assertIsNone(self.registry.entry(entry.id, self.registry.generation))


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.registry, self.display, self.net = Registry(), Display(), Net()
        self.link = host.Link(Shell, clock=lambda: self.now, net=self.net, registry=self.registry,
                              display=self.display)
        self.sequence, self.epoch = 1, 44
        self.send(C.CONTROL, T.HELLO, payload=struct.pack('<HH', 512, 4096))
        self.drain()

    def send(self, channel, kind, session=0, payload=b''):
        frame = Frame(channel, kind, self.epoch, session, self.sequence, payload)
        self.sequence += 1
        self.link.feed(frame.encode())
        return frame

    def drain(self):
        data = bytearray()
        while self.link.tx.size:
            self.link.tx.flush(lambda part: (data.extend(part), len(part))[1])
        return list(Decoder().feed(data))

    def advance(self, seconds=0):
        self.now += seconds
        self.link.last_rx = self.now
        self.link.tick()
        return self.drain()

    def open(self, name='notes', session=9):
        payload = app_open(self.registry.generation, 80, 28, name)
        self.send(C.APP, T.APP_OPEN, session, payload)
        return payload, self.drain()

    def test_display_caps_yield_resume_and_old_requests_are_fenced(self):
        self.assertEqual([int(T.DISPLAY_YIELD), int(T.DISPLAY_YIELDED),
                          int(T.DISPLAY_CAPS_QUERY), int(T.DISPLAY_CAPS)], [133, 134, 135, 136])
        identity = app_identity(7, 'weston-flower')
        self.open('weston-flower')
        self.display.events.append('ready'); self.advance()
        self.send(C.APP, T.DISPLAY_CLAIM, 9, identity)
        self.display.events.append('claimed'); self.advance()
        payload = identity + struct.pack('<I', 17)
        self.send(C.APP, T.DISPLAY_YIELD, 9, payload)
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.send(C.APP, T.DISPLAY_CAPS_QUERY, payload=b'\x01')
        self.assertEqual([(f.type, f.session, f.payload) for f in self.drain()],
                         [(T.DISPLAY_CAPS, 0, b'\x01')])
        self.display.yield_display = Mock(side_effect=[False, True])
        stops = self.display.stops
        self.send(C.APP, T.DISPLAY_YIELD, 9, payload)
        self.assertFalse(self.link.claimed)
        self.assertEqual(self.drain(), [])
        self.send(C.TERMINAL, T.INPUT, 9, b'late')
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.assertEqual([(f.type, f.payload) for f in self.advance()], [(T.DISPLAY_YIELDED, payload)])
        self.send(C.APP, T.DISPLAY_YIELD, 9, payload)
        self.assertEqual(self.drain()[0].type, T.DISPLAY_YIELDED)
        self.assertEqual(self.display.yield_display.call_count, 2)
        self.send(C.APP, T.DISPLAY_CLAIM, 9, payload)
        self.display.events.append('claimed')
        self.assertEqual([(f.type, f.payload) for f in self.advance()], [(T.DISPLAY_CLAIMED, payload)])
        self.send(C.APP, T.DISPLAY_YIELD, 9, payload)
        self.assertEqual(self.drain(), [])
        self.assertTrue(self.link.claimed)
        self.display.yield_display = Mock(return_value=True)
        payload2 = identity + struct.pack('<I', 18)
        self.send(C.APP, T.DISPLAY_YIELD, 9, payload2); self.drain()
        claims = self.display.claims
        self.send(C.APP, T.DISPLAY_CLAIM, 9, payload)
        self.assertEqual(self.drain(), [])
        self.assertEqual(self.display.claims, claims)
        self.assertEqual(self.display.stops, stops)
        self.send(C.APP, T.DISPLAY_RELEASE, 9, identity)
        self.assertEqual(self.drain()[0].type, T.DISPLAY_RELEASED)
        self.assertEqual(self.display.stops, stops + 1)

    def test_new_epoch_detaches_then_attaches_same_live_desktop(self):
        self.open('weston-flower')
        self.display.events.append('ready'); self.advance()
        self.display.phase = 'claimed'
        self.display.yield_display = Mock(side_effect=[False, True, True])
        self.display._drain = Mock()
        stops = self.display.stops
        self.link.reset()
        self.assertIsNotNone(self.link.retained_desktop)
        self.assertTrue(self.link.detaching_desktop)
        self.assertFalse(self.link.claimed)
        self.link.tick()
        self.assertFalse(self.link.detaching_desktop)
        self.epoch += 1
        self.send(C.CONTROL, T.HELLO, payload=struct.pack('<HH', 512, 4096)); self.drain()
        self.assertFalse(self.link.display_caps)
        self.send(C.APP, T.DISPLAY_CAPS_QUERY, payload=b'\x01'); self.drain()
        self.assertEqual(self.open('weston-flower', 10)[1][0].type, T.APP_OPENED)
        self.assertEqual(len(self.display.started), 1)
        self.assertEqual(self.display.stops, stops)
        self.assertEqual(self.link.app_session, 10)
        self.send(C.APP, T.DISPLAY_CLAIM, 9, app_identity(7, 'weston-flower'))
        self.assertEqual(self.drain()[0].type, T.ERROR)

    @staticmethod
    def _drain_link(link):
        data = bytearray()
        while link.tx.size:
            link.tx.flush(lambda part: (data.extend(part), len(part))[1])
        return list(Decoder().feed(data))

        self.registry.entries += (host.AppEntry('galculator', 'Calculator', mode=1,
                                               argv=('/usr/bin/galculator',)),)
        self.open('weston-flower', session=9)
        self.display.events.append('ready')
        self.advance()
        old_identity = app_identity(7, 'weston-flower')
        self.send(C.APP, T.DISPLAY_CLAIM, 9, old_identity)
        self.display.events.append('claimed')
        self.advance()
        self.display.stop = Mock(side_effect=[False, True])
        self.send(C.APP, T.DISPLAY_RELEASE, 9, old_identity)
        self.assertEqual(self.drain(), [])
        self.assertEqual(self.open('galculator', session=10)[1][0].type, T.ERROR)
        self.assertEqual(len(self.display.started), 1)
        frames = self.advance()
        self.assertEqual([(f.type, f.session) for f in frames], [(T.DISPLAY_RELEASED, 9)])
        self.open('galculator', session=10)
        self.display.events.append('ready')
        self.assertEqual([f.type for f in self.advance()], [T.APP_OPENED])
        self.assertEqual(self.display.started[-1][0].id, 'galculator')
        self.assertEqual(self.link.app_session, 10)
        # Retransmission from the retired session cannot stop the new app.
        self.send(C.APP, T.DISPLAY_RELEASE, 9, old_identity)
        self.drain()
        self.assertEqual(self.display.stop.call_count, 2)
        self.assertEqual(self.link.app_session, 10)

    def test_asynchronous_release_has_no_ack_until_cleanup_and_one_attempt_per_tick(self):
        self.open('weston-flower')
        self.display.events.append('ready')
        self.advance()
        self.display.stop = Mock(side_effect=[False, False, True])
        identity = app_identity(7, 'weston-flower')
        self.send(C.APP, T.DISPLAY_RELEASE, 9, identity)
        self.assertEqual(self.drain(), [])
        self.assertIsNotNone(self.link.pending_stop)
        self.assertFalse(any(f.type == T.DISPLAY_RELEASED for f in self.advance()))
        self.assertEqual(self.display.stop.call_count, 2)
        frames = self.advance()
        self.assertEqual([(f.type, f.payload) for f in frames if f.channel == C.APP],
                         [(T.DISPLAY_RELEASED, identity)])
        self.assertEqual(self.display.stop.call_count, 3)
        self.assertIsNone(self.link.pending_stop)

    def test_failed_pending_cleanup_never_double_retries_or_floods_errors(self):
        self.open('weston-flower')
        self.display.stop = Mock(side_effect=RuntimeError('still detaching'))
        self.send(C.APP, T.APP_STOP, 9, app_identity(7, 'weston-flower'))
        self.drain()
        before = self.display.stop.call_count
        frames = self.advance()
        self.assertEqual(self.display.stop.call_count, before + 1)
        self.assertEqual(sum(f.type == T.ERROR for f in frames), 1)
        frames = self.advance()
        self.assertEqual(self.display.stop.call_count, before + 2)
        self.assertFalse(any(f.type in (T.ERROR, T.APP_STOPPED) for f in frames))

    def test_reset_keeps_pending_display_cleanup(self):
        self.open('weston-flower')
        self.display.stop = Mock(side_effect=[False, RuntimeError('still detaching'), True])
        self.link.reset()
        self.assertTrue(self.link.orphan_cleanup)
        self.assertEqual(self.link.rx.epoch, 0)
        self.assertFalse(self.link._can_open(10))
        self.link.tick()  # retries even with no live USB epoch
        self.assertTrue(self.link.orphan_cleanup)
        self.link.tick()
        self.assertFalse(self.link.orphan_cleanup)
        self.assertTrue(self.link._can_open(10))

    def test_terminal_open_echo_and_data_identity_fence(self):
        payload, frames = self.open()
        self.assertEqual([(f.channel, f.type, f.session, f.payload) for f in frames],
                         [(C.APP, T.APP_OPENED, 9, payload)])
        self.send(C.TERMINAL, T.INPUT, 8, b'wrong')
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.assertEqual(self.link.input.size, 0)
        f = self.send(C.TERMINAL, T.INPUT, 9, b'valid')
        self.link.feed(f.encode())
        self.assertEqual(self.link.input.size, 5)
        self.send(C.TERMINAL, T.CREDIT, 9, struct.pack('<I', 512))
        self.link.output(b'output')
        self.assertEqual(self.drain()[0].session, 9)

    def test_unknown_stale_and_zero_requests_are_app_errors(self):
        for generation, identifier, session in ((6, 'notes', 9), (7, 'evil', 9), (7, 'notes', 0)):
            self.send(C.APP, T.APP_OPEN, session, app_open(generation, 80, 28, identifier))
            error = self.drain()[0]
            self.assertEqual((error.channel, error.type, error.session), (C.APP, T.ERROR, session))
        self.assertIsNone(self.link.shell)

    def test_open_while_live_or_stop_ack_not_sent_is_rejected(self):
        self.open()
        shell = self.link.shell
        self.open(session=10)
        self.assertIs(self.link.shell, shell)
        self.send(C.APP, T.APP_STOP, 9, app_identity(7, 'notes'))
        self.send(C.APP, T.APP_OPEN, 10, app_open(7, 80, 28, 'notes'))
        self.assertEqual([f.type for f in self.drain()], [T.APP_STOPPED, T.ERROR])
        self.assertTrue(shell.closed)
        self.assertEqual(self.open(session=10)[1][0].type, T.APP_OPENED)

    def test_stop_matches_original_generation_across_list_refresh(self):
        self.open()
        self.registry.generation = 8
        self.send(C.APP, T.APP_STOP, 9, app_identity(8, 'notes'))
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.send(C.APP, T.APP_STOP, 9, app_identity(7, 'notes'))
        self.assertEqual(self.drain()[0].payload, app_identity(7, 'notes'))

    def test_idempotent_stop_never_stops_new_session(self):
        self.open()
        identity = app_identity(7, 'notes')
        self.send(C.APP, T.APP_STOP, 9, identity)
        self.assertEqual([f.type for f in self.drain()], [T.APP_STOPPED])
        self.open(session=10)
        shell = self.link.shell
        self.send(C.APP, T.APP_STOP, 9, identity)
        self.assertEqual(self.drain()[0].session, 9)
        self.assertIs(self.link.shell, shell)
        self.assertFalse(shell.closed)
        self.send(C.APP, T.APP_STOP, 11, identity)
        self.assertEqual(self.drain()[0].type, T.ERROR)

    def test_idempotent_stop_after_cleanup_is_safe_without_active_session(self):
        self.open()
        identity = app_identity(7, 'notes')
        self.send(C.APP, T.APP_STOP, 9, identity)
        self.assertEqual([f.type for f in self.drain()], [T.APP_STOPPED])
        # A late retry can arrive after the one-entry last_stopped cache is
        # superseded. There is no live session to stop, so ACK it safely.
        self.link.last_stopped = None
        self.send(C.APP, T.APP_STOP, 9, identity)
        self.assertEqual([(f.type, f.session) for f in self.drain()], [(T.APP_STOPPED, 9)])
        self.assertEqual(self.link.app_session, 0)

    def test_closed_ack_legacy_dynamic_retry_and_new_session(self):
        for dynamic in (False, True):
            self.setUp()
            if dynamic:
                self.open()
            else:
                self.send(C.TERMINAL, T.OPEN, 9, struct.pack('<HH', 80, 28))
                self.drain()
            self.send(C.TERMINAL, T.CLOSE, 9)
            self.assertEqual([(f.type, f.session, f.payload) for f in self.drain()], [(T.CLOSED, 9, b'')])
            self.send(C.TERMINAL, T.CLOSE, 9)
            self.assertEqual(self.drain()[0].type, T.CLOSED)
            self.open(session=10)
            shell = self.link.shell
            self.send(C.TERMINAL, T.CLOSE, 9)
            self.assertEqual(self.drain()[0].session, 9)
            self.assertFalse(shell.closed)

    def test_list_pump_keeps_snapshot_and_does_not_overflow(self):
        self.registry.entries = tuple(host.AppEntry('app%d' % n, '中' * 21) for n in range(32))
        self.link.tx = host.WriteQueue(700)
        self.link.tx.put(b'x' * 690)
        self.send(C.APP, T.APP_LIST_REQUEST, 90)
        self.assertEqual(self.link.tx.size, 690)
        self.assertEqual(len(self.link.list_pending), 32)
        self.drain()
        frames = []
        for _ in range(32):
            frames.extend(self.advance())
            self.assertLessEqual(self.link.tx.size, 700)
        lists = [f for f in frames if f.type == T.APP_LIST]
        self.assertEqual(len(lists), 32)
        self.assertEqual({f.session for f in lists}, {90})
        self.assertEqual([unpack_app_list(f.payload)[2] for f in lists], list(range(32)))
        self.send(C.APP, T.APP_LIST_REQUEST, 90)
        self.assertEqual(self.drain()[0].type, T.ERROR)

    def test_graphical_open_waits_for_verified_ready_claim_waits_for_input(self):
        payload, frames = self.open('weston-flower')
        self.assertEqual(frames, [])
        self.assertEqual(self.advance(), [])
        self.display.events.append('ready')
        self.assertEqual(self.advance()[0].payload, payload)
        identity = app_identity(7, 'weston-flower')
        self.send(C.APP, T.DISPLAY_CLAIM, 9, app_identity(8, 'weston-flower'))
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.send(C.APP, T.DISPLAY_CLAIM, 9, identity)
        self.assertEqual(self.drain(), [])
        self.display.events.append('claimed')
        self.assertEqual([(f.type, f.session, f.payload) for f in self.advance()],
                         [(T.DISPLAY_CLAIMED, 9, identity)])

    def test_graphical_input_requires_claim_and_matching_session(self):
        self.open('weston-flower')
        self.send(C.TERMINAL, T.INPUT, 9, b'x')
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.assertEqual(self.display.inputs, [])
        self.display.events.append('ready')
        self.advance()
        self.send(C.APP, T.DISPLAY_CLAIM, 9, app_identity(7, 'weston-flower'))
        self.display.events.append('claimed')
        self.advance()
        self.send(C.TERMINAL, T.INPUT, 8, b'stale')
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.send(C.TERMINAL, T.INPUT, 9, b'x')
        self.assertEqual(self.display.inputs, [b'x'])

    def test_game_edges_share_existing_epoch_claim_and_session_fence(self):
        # The display fake verifies transport admission only. Exact game argv
        # and physical mapping are tested against the real supervisor separately.
        arm, down, up = b'\xf2\xff\x00\x01', b'\xf2\x02\x02\x01', b'\xf2\x02\x02\x00'
        self.open('weston-flower')
        self.send(C.TERMINAL, T.INPUT, 9, arm)
        self.drain()
        self.assertEqual(self.display.inputs, [])
        self.display.events.append('ready'); self.advance()
        self.send(C.APP, T.DISPLAY_CLAIM, 9, app_identity(7, 'weston-flower'))
        self.display.events.append('claimed'); self.advance()
        self.send(C.TERMINAL, T.INPUT, 9, arm)
        old = self.send(C.TERMINAL, T.INPUT, 9, down)
        self.link.feed(old.encode())  # A replay cannot duplicate a DOWN.
        self.link.feed(Frame(C.TERMINAL, T.INPUT, self.epoch + 1, 9, self.sequence, up).encode())
        self.send(C.TERMINAL, T.INPUT, 8, up)
        self.assertEqual(self.display.inputs, [arm, down])
        self.drain()
        self.send(C.TERMINAL, T.INPUT, 9, up)
        self.assertEqual(self.display.inputs, [arm, down, up])
        self.link.reset()
        self.link.feed(old.encode())
        self.assertEqual(self.display.inputs, [arm, down, up])

    def test_graphical_failure_or_natural_exit_cleans_up_with_identity(self):
        for event in (TimeoutError('not ready'), 'exited'):
            self.setUp()
            self.open('weston-flower')
            self.display.events.append(event)
            frames = self.advance()
            self.assertEqual([f.type for f in frames], [T.ERROR, T.APP_STOPPED])
            self.assertEqual(frames[-1].payload, app_identity(7, 'weston-flower'))
            self.assertEqual(self.link.session, 0)

    def test_release_cleanup_failure_keeps_session_and_sends_no_success(self):
        self.open('weston-flower')
        self.display.fail_stop = True
        identity = app_identity(7, 'weston-flower')
        self.send(C.APP, T.DISPLAY_RELEASE, 9, identity)
        self.assertEqual(self.drain()[0].type, T.ERROR)
        self.assertEqual(self.link.session, 9)
        self.display.fail_stop = False
        self.send(C.APP, T.DISPLAY_RELEASE, 9, identity)
        self.assertEqual([(f.type, f.payload) for f in self.drain()], [(T.DISPLAY_RELEASED, identity)])
        self.send(C.APP, T.DISPLAY_RELEASE, 9, identity)
        self.assertEqual(self.drain()[0].type, T.DISPLAY_RELEASED)

    def test_terminal_natural_exit_is_existing_exit(self):
        self.open()
        self.link.exited(3)
        self.assertEqual([(f.type, f.session, f.payload) for f in self.drain()],
                         [(T.EXIT, 9, struct.pack('<i', 3))])
        self.assertEqual(self.link.app_session, 0)

    def test_next_timeout_sleeps_when_idle_and_wakes_for_deadlines(self):
        # After initial state refresh completes, idle loop sleeps up to 1s (not 20ms).
        self.link.next_state_refresh = 10.0
        self.link.last_ping = 0.0
        self.link.last_rx = 0.0
        self.assertEqual(self.link.next_timeout(0.0), host.IDLE_SELECT_MAX)
        self.assertAlmostEqual(self.link.next_timeout(1.75), 0.25)
        # Active display transition uses fast 20ms polling.
        self.display.phase = 'starting'
        self.assertEqual(self.link.next_timeout(0.0), host.ACTIVE_POLL_INTERVAL)
        # Claimed display honors exact touchpad gesture deadline.
        self.display.phase = 'claimed'
        self.display.next_touch_deadline = lambda: 0.12
        self.assertAlmostEqual(self.link.next_timeout(0.0), 0.12)
        self.display.next_touch_deadline = lambda: None
        self.assertEqual(self.link.next_timeout(0.0), 0.5)
        # Pending controls write wakes immediately.
        self.display.phase = 'idle'
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((70, 45)))
        self.assertEqual(self.link.next_timeout(0.0), 0.0)

class SupervisorTests(unittest.TestCase):
    def setUp(self):
        for name, value in (('SIGCONT', 18), ('SIGSTOP', 19), ('SIGKILL', 9)):
            item = patch.object(signal, name, getattr(signal, name, value), create=True)
            item.start()
            self.addCleanup(item.stop)

    def test_unconfigured_display_never_spawns(self):
        spawn = Mock()
        display = host.DisplaySupervisor(spawn=spawn)
        with self.assertRaises(ValueError):
            display.start(Registry().entries[1], 80, 28)
        spawn.assert_not_called()

    def test_configured_start_requires_real_device_and_session_configuration(self):
        display = host.DisplaySupervisor({'backend': 'weston-drm',
            'runtime_dir': '/run/mixos', 'weston_config': '/etc/mixos/weston.ini'}, spawn=Mock())
        with self.assertRaisesRegex(ValueError, 'cgroup and touch'):
            display.start(Registry().entries[1], 80, 28)
        display._spawn.assert_not_called()

    def test_spawn_and_probe_process_running_are_not_ready(self):
        display = host.DisplaySupervisor(clock=lambda: 1, touchpad_factory=lambda *a, **kw: Mock())
        display.phase, display.deadline, display.probe_deadline = 'claiming', 8, 2
        display.proc, display.probe = Mock(pid=101), Mock(pid=102)
        display.proc.poll.return_value = display.probe.poll.return_value = None
        self.assertIsNone(display.poll())
        display.probe.poll.return_value = 0
        display.entry = Registry().entries[1]
        with patch.object(display, '_reap') as reap:
            self.assertEqual(display.poll(), 'claimed')
        self.assertEqual(display.phase, 'claimed')
        reap.assert_called_once()

    def test_claim_verifies_input_after_prepared_window(self):
        display = host.DisplaySupervisor(clock=lambda: 1, touchpad_factory=lambda *a, **kw: Mock())
        display.phase, display.deadline, display.probe_deadline = 'claiming', 8, 2
        display.proc, display.probe = Mock(pid=101), Mock(pid=102)
        display.proc.poll.return_value = None
        display.probe.poll.return_value = 1
        with patch.object(display, '_reap'), patch.object(display, '_child') as child:
            self.assertIsNone(display.poll())
            child.assert_not_called()
        display.probe = Mock(pid=103)
        display.probe.poll.return_value = 0
        display.entry = Registry().entries[1]
        with patch.object(display, '_reap'), patch.object(display, '_child') as child:
            self.assertEqual(display.poll(), 'claimed')
            child.assert_not_called()  # The real mapped window was prepared before OPENED.

    def test_group_cleanup_kills_descendants_even_if_leader_exited(self):
        proc = Mock(pid=902)
        proc.poll.return_value = 0
        with patch.object(host, 'signal_group') as sig:
            host.stop_group(proc)
        self.assertEqual([call.args[1] for call in sig.call_args_list],
                         [signal.SIGTERM, signal.SIGCONT, signal.SIGKILL])
        self.assertEqual(proc.wait.call_count, 2)

class ProbeTests(unittest.TestCase):
    @staticmethod
    def events(keyboard=True, current=True):
        global_ = lambda name, interface: hybrid_probe.message(2, 0, struct.pack('<I', name) +
                                                              hybrid_probe.wire_string(interface) + struct.pack('<I', 1))
        first = global_(21, 'wl_output') + global_(22, 'wl_seat') + hybrid_probe.message(3, 0, b'\0' * 4)
        second = hybrid_probe.message(4, 1, struct.pack('<Iiii', int(current), 1024, 768, 60000))
        second += hybrid_probe.message(5, 0, struct.pack('<I', 2 if keyboard else 0))
        second += hybrid_probe.message(6, 0, b'\0' * 4)
        return [first, second]

    def invoke(self, events, peer=81, need_input=False, **requirements):
        sock = Mock()
        next_object = [2]

        def accept_requests(packet):
            # A real Wayland server rejects a skipped new ID. The old mock
            # missed this and incorrectly accepted bind(5) before sync(4).
            offset = 0
            while offset < len(packet):
                obj, code = hybrid_probe.HEADER.unpack_from(packet, offset)
                size, opcode = code >> 16, code & 0xffff
                body = packet[offset + 8:offset + size]
                if obj == 1 and opcode in (0, 1):
                    allocated = struct.unpack('<I', body)[0]
                elif obj == 2 and opcode == 0:
                    allocated = struct.unpack_from('<I', body, len(body) - 4)[0]
                else:
                    self.fail('unexpected Wayland request')
                self.assertEqual(allocated, next_object[0], 'Wayland new object IDs must be contiguous')
                next_object[0] += 1
                offset += size

        sock.sendall.side_effect = accept_requests
        sock.recv.side_effect = events
        sock.getsockopt.return_value = struct.pack('3i', peer, 1000, 1000)
        context = Mock()
        context.__enter__ = Mock(return_value=sock)
        context.__exit__ = Mock(return_value=False)
        with patch.object(hybrid_probe.socket, 'socket', return_value=context), \
                patch.object(hybrid_probe.socket, 'SO_PEERCRED', 17, create=True), \
                patch.object(hybrid_probe.socket, 'AF_UNIX', 1, create=True), \
                patch.object(hybrid_probe.os, 'getuid', return_value=1000, create=True), \
                patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=1000)), \
                patch.object(Path, 'is_symlink', return_value=False):
            return hybrid_probe.probe('/private/socket', 81, need_input, **requirements)

    def test_target_output_dimensions_and_touch_are_required(self):
        events = self.events()
        # Advertise output v4 so connector name can be independently verified.
        first_output = hybrid_probe.message(2, 0, struct.pack('<I', 21) +
            hybrid_probe.wire_string('wl_output') + struct.pack('<I', 4))
        old_length = (struct.unpack_from('<I', events[0], 4)[0] >> 16)
        events[0] = first_output + events[0][old_length:]
        name = hybrid_probe.message(4, 4, hybrid_probe.wire_string('DPI-1'))
        touch = hybrid_probe.message(5, 0, struct.pack('<I', 6))
        events[1] = events[1][:-12] + name + touch + events[1][-12:]
        requirements = dict(need_input=True, expected_output='DPI-1', width=1024, height=768, need_touch=True)
        self.assertTrue(self.invoke(events, **requirements))
        self.assertFalse(self.invoke(events, **dict(requirements, expected_output='HDMI-A-1')))
        self.assertFalse(self.invoke(events, **dict(requirements, width=800)))
        self.assertFalse(self.invoke(self.events(), **requirements))

    def test_removed_globals_and_revoked_keyboard_never_count_as_ready(self):
        first, second = self.events()
        done = second[-12:]
        for removed in (21, 22):
            revoked = hybrid_probe.message(2, 1, struct.pack('<I', removed))
            self.assertFalse(self.invoke([first, second[:-12] + revoked + done], need_input=True))
        revoked = hybrid_probe.message(5, 0, struct.pack('<I', 0))
        self.assertFalse(self.invoke([first, second[:-12] + revoked + done], need_input=True))

    def test_real_wayland_events_required_and_wrong_peer_refused(self):
        self.assertTrue(self.invoke(self.events(), need_input=True))
        self.assertFalse(self.invoke(self.events(), peer=82))
        self.assertFalse(self.invoke(self.events(current=False)))
        self.assertFalse(self.invoke(self.events(keyboard=False), need_input=True))
        self.assertTrue(self.invoke(self.events(keyboard=False)))
        self.assertFalse(self.invoke([b'']))


class DeploymentTests(unittest.TestCase):
    def test_profiles_explicit_serial_and_display_defaults(self):
        self.assertEqual(host.load_profile()['profile'], 'cm4')
        for board in ('cm4', 'cm5'):
            profile = host.load_profile(ROOT / ('linux/profiles/%s.json' % board))
            self.assertIsNone(profile['serial_device'])
            self.assertIsNone(profile['display']['backend'])
        for device in ('/dev/ttyACM0', '/dev/serial/by-id/../ttyACM0', None):
            self.assertFalse(host.stable_device(device))

@unittest.skipUnless(sys.platform == 'linux', 'real process groups require Linux')
class LinuxLifecycleTests(unittest.TestCase):
    def test_real_pty_close_reaps_leader(self):
        shell = host.PtyShell(80, 28, ['/bin/sh', '-i'])
        try:
            os.write(shell.fd, b'sleep 60 &\n')
        finally:
            shell.close()
        self.assertIsNotNone(shell.status)
        with self.assertRaises(ChildProcessError):
            os.waitpid(shell.pid, os.WNOHANG)

    def test_real_orphaned_child_group_is_killed_after_leader_exit(self):
        program = ('import os,signal,time\n'
                   'r,w=os.pipe()\n'
                   'pid=os.fork()\n'
                   'if pid == 0:\n'
                   ' os.close(r);signal.signal(signal.SIGTERM,signal.SIG_IGN);os.write(w,b"r");os.close(w);time.sleep(60)\n'
                   'else:\n'
                   ' os.close(w);os.read(r,1);print(pid,flush=True);os._exit(0)\n')
        proc = subprocess.Popen([sys.executable, '-c', program], start_new_session=True,
                                stdout=subprocess.PIPE, text=True)
        try:
            child = int(proc.stdout.readline())
            proc.wait(timeout=2)
            host.stop_group(proc)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                try:
                    state = Path('/proc/%d/stat' % child).read_text().split(') ', 1)[1][0]
                except FileNotFoundError:
                    break
                if state == 'Z':
                    break
                time.sleep(0.01)
            else:
                self.fail('descendant remained alive after group cleanup')
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)
            proc.stdout.close()

    def test_real_process_group_bounded_stop(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                start_new_session=True)
        started = time.monotonic()
        try:
            host.stop_group(proc)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertIsNotNone(proc.returncode)
        self.assertLess(time.monotonic() - started, 2)


if __name__ == '__main__':
    unittest.main()
