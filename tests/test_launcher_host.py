"""Native launcher extensions: pure wire fakes, no serial/hardware/service writes."""
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
import test_hybrid_linux as fixtures
from hybrid_icons import PENDING as ICON_PENDING
from hybrid_controls import PENDING as CONTROL_PENDING, SystemControls, percentages, SINK_NAME
from protocol import Channel as C, Type as T, APP_ICON_BYTES, APP_ICON_CHUNK, APP_ICON_HEADER, app_list


class Controls:
    def __init__(self):
        self.work = self.answer = None
        self.calls = []
    def start(self, token, values=None):
        if self.work is not None:
            return False
        self.work = token
        self.calls.append((token, values))
        return True
    def poll(self):
        if self.answer is None:
            return CONTROL_PENDING
        result, self.answer, self.work = self.answer, None, None
        return result
    def finish(self, values=(70, 45), error=None):
        self.answer = (self.work, values, error)


class LauncherHostTests(unittest.TestCase):
    setUp = fixtures.LinkTests.setUp
    send = fixtures.LinkTests.send
    drain = fixtures.LinkTests.drain
    advance = fixtures.LinkTests.advance
    open = fixtures.LinkTests.open

    def test_native_icon_wire_chunk_and_final_chunk_preserve_original_pixels(self):
        image = bytes((n % 251 for n in range(APP_ICON_BYTES)))
        self.link.icons = Mock(request=Mock(return_value=image))
        for offset in (0, APP_ICON_CHUNK, (APP_ICON_BYTES // APP_ICON_CHUNK) * APP_ICON_CHUNK):
            request = APP_ICON_HEADER.pack(7, 1, offset)
            self.send(C.APP, T.APP_ICON_REQUEST, 200, request)
            frames = [f for f in self.advance() if f.type == T.APP_ICON_DATA]
            self.assertEqual(len(frames), 1)
            self.assertEqual(frames[0].payload, request + b'\0' + image[offset:offset + APP_ICON_CHUNK])
            self.assertLessEqual(len(frames[0].payload), 512)

    def test_icon_missing_and_bad_length_are_explicit_not_substituted(self):
        for image in (None, b'x'):
            self.link.icons = Mock(request=Mock(return_value=image))
            request = APP_ICON_HEADER.pack(7, 1, 0)
            self.send(C.APP, T.APP_ICON_REQUEST, 200, request)
            self.assertEqual([f.payload for f in self.advance() if f.type == T.APP_ICON_DATA], [request + b'\1'])

    def test_background_icon_decode_does_not_starve_heartbeat_or_grow_queue(self):
        self.link.icons = Mock(request=Mock(return_value=ICON_PENDING))
        for n in range(20):
            self.send(C.APP, T.APP_ICON_REQUEST, 200 + n, APP_ICON_HEADER.pack(7, 1, 0))
        self.assertEqual(self.link.icon_pending.session, 219)
        frames = self.advance(2.1)
        self.assertTrue(any(f.type == T.PING for f in frames))
        self.assertFalse(any(f.type == T.APP_ICON_DATA for f in frames))
        self.open('weston-flower')
        self.assertIsNone(self.link.icon_pending)

    def test_icon_bad_offset_generation_index_and_epoch_revocation(self):
        for payload in (b'', APP_ICON_HEADER.pack(6, 0, 0), APP_ICON_HEADER.pack(7, 2, 0),
                        APP_ICON_HEADER.pack(7, 0, 1), APP_ICON_HEADER.pack(7, 0, APP_ICON_BYTES)):
            self.send(C.APP, T.APP_ICON_REQUEST, 200, payload)
            self.assertTrue(any(f.type == T.ERROR for f in self.drain()))
        self.send(C.APP, T.APP_ICON_REQUEST, 200, APP_ICON_HEADER.pack(7, 1, 0))
        self.link.reset()
        self.assertIsNone(self.link.icon_pending)

    def test_128_catalog_entries_fit_wire_and_129_are_refused(self):
        entries = [fixtures.host.AppEntry('app-%d' % n, 'App') for n in range(128)]
        self.assertEqual(len(app_list(7, entries)), 128)
        with self.assertRaises(ValueError):
            app_list(7, entries + [fixtures.host.AppEntry('too-many', 'App')])

    def test_controls_hold_opened_until_applied_without_blocking_heartbeat(self):
        worker = self.link.controls = Controls()
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((70, 45)))
        self.open('weston-flower')
        self.display.events.append('ready')
        self.assertFalse(any(f.type == T.APP_OPENED for f in self.advance(2.1)))
        self.assertTrue(self.link.display_prepared)
        self.assertEqual(worker.calls[0], ((44, 401), (70, 45)))
        worker.finish()
        frames = self.advance()
        self.assertTrue(any(f.type == T.APP_OPENED for f in frames))
        self.assertEqual([f.payload for f in frames if f.type == T.CONTROLS_STATE], [bytes((70, 45, 0))])

    def test_controls_failure_stops_graphics_instead_of_claiming_unsynced_display(self):
        worker = self.link.controls = Controls()
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((70, 45)))
        self.open('weston-flower')
        self.display.events.append('ready')
        self.advance()
        worker.finish(values=None, error='permission denied')
        frames = self.advance()
        self.assertFalse(any(f.type == T.APP_OPENED for f in frames))
        self.assertTrue(any(f.type == T.ERROR for f in frames))
        self.assertIsNone(self.link.app_entry)

    def test_latest_controls_supersede_slow_old_apply_and_linux_changes_flow_back(self):
        worker = self.link.controls = Controls()
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((70, 45))); self.advance()
        self.send(C.APP, T.CONTROLS_SET, 402, bytes((80, 55)))
        worker.finish(); frames = self.advance()
        self.assertFalse(any(f.type == T.CONTROLS_STATE for f in frames))
        self.assertEqual(worker.calls[-1], ((44, 402), (80, 55)))
        worker.finish((80, 55)); self.advance()
        self.advance(1.1); worker.finish((50, 30))
        self.assertEqual([f.payload for f in self.advance() if f.type == T.CONTROLS_STATE], [bytes((50, 30, 0))])
        self.send(C.APP, T.CONTROLS_SET, 402, bytes((80, 55)))
        self.assertFalse(any(f.type == T.ERROR for f in self.drain()))

    def test_controls_poll_backs_off_when_display_idle_and_fast_on_active_or_error(self):
        worker = self.link.controls = Controls()
        self.display.phase = 'idle'
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((70, 45))); self.advance()
        worker.finish((70, 45)); self.advance()
        # Idle display with healthy controls does not respawn wpctl at 1s.
        self.advance(2.0)
        self.assertEqual(len(worker.calls), 1)
        self.advance(3.1)
        self.assertEqual(len(worker.calls), 2)
        # Transient error falls back to 1s recovery polling even while idle.
        worker.finish(values=None, error='transient'); self.advance()
        self.advance(1.1)
        self.assertEqual(len(worker.calls), 3)

    def test_controls_ranges_and_same_identity_mutation_rejected(self):
        for payload in (b'', bytes((0, 0)), bytes((75, 20)), bytes((100, 101)), bytes((110, 20))):
            self.send(C.APP, T.CONTROLS_SET, 401, payload)
            self.assertTrue(any(f.type == T.ERROR for f in self.drain()))
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((70, 45)))
        self.send(C.APP, T.CONTROLS_SET, 401, bytes((80, 45)))
        self.assertTrue(any(f.type == T.ERROR for f in self.drain()))


class SystemControlTests(unittest.TestCase):
    def setUp(self):
        uid = patch('hybrid_controls.os.getuid', return_value=1000, create=True)
        uid.start()
        self.addCleanup(uid.stop)

    def test_no_other_audio_sink_can_be_modified(self):
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='id 48, type PipeWire:Interface:Node\n * node.name = "HDMI"\n'))
        backend = SystemControls(run=runner)
        backend._level = Mock(return_value=15)
        with self.assertRaises(OSError):
            backend.apply(70, 45)
        self.assertEqual(runner.call_count, 1)
        backend._level.assert_called_once_with('max_brightness')

    def test_fixed_bounded_audio_commands_and_backlight_roundtrip(self):
        seen, levels = [], {'max_brightness':15, 'brightness':5}
        def run(argv, **kw):
            seen.append(argv)
            self.assertLessEqual(kw['timeout'], 1.0)
            self.assertNotIn('shell', kw)
            text = ''
            if argv[1]=='inspect': text='id 48, type PipeWire:Interface:Node\n * node.name = "%s"\n' % SINK_NAME
            if argv[1]=='get-volume': text='Volume: 0.45\n'
            return SimpleNamespace(returncode=0, stdout=text)
        backend = SystemControls(run=run)
        def level(name, write=None):
            if write is not None: levels[name]=write
            return levels[name]
        backend._level=level
        self.assertEqual(backend.apply(70,45),(70,45))
        self.assertEqual(levels['brightness'],11)
        self.assertIn(['/usr/bin/wpctl','set-volume','48','0.45'],seen)
        for pair in ((True,50),(0,0),(110,0),(75,20),(100,-1),(100,101)):
            with self.assertRaises(ValueError): percentages(*pair)

    def test_sink_retries_transient_boot_failure_and_auto_null(self):
        responses = [
            SimpleNamespace(returncode=1, stdout=''),
            SimpleNamespace(returncode=0, stdout='id 30, type PipeWire:Interface:Node\n * node.name = "auto_null"\n'),
            SimpleNamespace(returncode=0, stdout='id 48, type PipeWire:Interface:Node\n * node.name = "%s"\n' % SINK_NAME),
        ]
        sleeps = []
        runner = Mock(side_effect=responses)
        backend = SystemControls(run=runner, sleep=sleeps.append)
        self.assertEqual(backend._sink(), '48')
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(len(sleeps), 2)
