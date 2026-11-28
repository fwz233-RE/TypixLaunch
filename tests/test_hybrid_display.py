"""Native graphical session contracts; no real device or root commands."""
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch, mock_open
import errno
import stat
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
import hybrid_display as display
from hybrid_window import WindowEvidence
from desktop_catalog import CatalogEntry


def proc(result=None):
    p = Mock(stdout=None, pid=123)
    p.poll.return_value = result
    return p


class WindowTests(unittest.TestCase):
    SAMPLE = (b' -> xdg_wm_base#3.get_xdg_surface(new id xdg_surface#9, wl_surface#8)\n'
              b' -> xdg_surface#9.get_toplevel(new id xdg_toplevel#10)\n'
              b'    xdg_surface#9.configure(11)\n'
              b' -> xdg_surface#9.ack_configure(11)\n'
              b' -> wl_surface#8.attach(wl_buffer#12, 0, 0)\n'
              b' -> wl_surface#8.frame(new id wl_callback#13)\n'
              b' -> wl_surface#8.commit()\n'
              b'    wl_callback#13.done(100)\n')

    def test_real_configure_buffer_commit_not_process_spawn_or_null_buffer(self):
        for marker in (b'#', b'@'):
            evidence = WindowEvidence()
            data = self.SAMPLE.replace(b'#', marker)
            for byte in data[:-1]:
                self.assertFalse(evidence.feed(bytes([byte])))
            self.assertTrue(evidence.feed(data[-1:]))
        for missing in (b'get_toplevel', b'ack_configure', b'attach', b'commit', b'.frame', b'.done'):
            evidence = WindowEvidence()
            incomplete = b'\n'.join(line for line in self.SAMPLE.split(b'\n') if missing not in line)
            self.assertFalse(evidence.feed(incomplete))
        self.assertFalse(WindowEvidence().feed(self.SAMPLE.replace(b'wl_buffer#12', b'nil')))

    def test_unrelated_surface_and_bounded_log(self):
        self.assertFalse(WindowEvidence().feed(self.SAMPLE.replace(b'wl_surface#8.commit', b'wl_surface#99.commit')))
        evidence = WindowEvidence()
        evidence.feed(b'x' * 100000)
        self.assertLessEqual(len(evidence.pending), 16384)
        evidence = WindowEvidence()
        evidence.feed(self.SAMPLE)
        evidence.feed(b'private later input')
        self.assertEqual(evidence.pending, b'')


class DisplayTests(unittest.TestCase):
    def setUp(self):
        self.now = [0]
        self.d = display.DisplaySupervisor({'backend': 'weston-drm', 'cgroup': True, 'touch': True,
             'output': 'DPI-1', 'width': 1024, 'height': 768}, clock=lambda: self.now[0],
             entry_validator=Mock(return_value=True), touchpad_factory=lambda *a, **kw: Mock())
        self.d.entry = CatalogEntry('foot', 'Terminal', 1, ('/usr/bin/foot',))
        self.d.env = {'PATH': '/usr/bin:/bin', 'HOME': '/home/pi'}
        self.d.runtime = SimpleNamespace(name='/run/mixos/test', cleanup=Mock())
        self.d.session_group = Mock()
        self.d.keyboard = Mock()
        self.d.session_group.stop.return_value = True
        self.d.proc, self.d.bus = proc(), proc()
        self.d.phase, self.d.deadline = 'starting', 8

    def test_calculator_uses_native_window_without_changing_other_app_shells(self):
        calculator = CatalogEntry('galculator', 'Calculator', 0, ('/usr/bin/galculator',))
        self.assertEqual(self.d._compositor_shell(calculator), 'desktop-shell.so')
        chromium = CatalogEntry('chromium', 'Chromium', 0, ('/usr/bin/chromium',))
        self.assertEqual(self.d._compositor_shell(chromium), 'kiosk-shell.so')
        for entry in (self.d.entry,
                      CatalogEntry('firefox', 'Firefox', 0, ('/usr/bin/firefox',)),
                      CatalogEntry('galculator', 'Calculator', 0, ('/usr/bin/other',)),
                      CatalogEntry('other', 'Other', 0, ('/usr/bin/galculator',))):
            self.assertEqual(self.d._compositor_shell(entry), 'kiosk-shell.so')
        d = display.DisplaySupervisor(keyboard_factory=Mock, session_factory=Mock)
        with patch.object(d, '_validate', return_value=('/etc/mixos/weston.ini', '/run/mixos', 'card0')), \
                patch.dict(display.os.environ, {'HOME': str(Path.home())}), \
                patch.object(d, '_audio_environment', return_value={}), \
                patch.object(d, '_private_directory', side_effect=lambda path: path), \
                patch.object(display, 'PrivateRuntime', return_value=self.d.runtime), \
                patch.object(d, '_child', side_effect=[proc(), proc()]) as child:
            d.start(calculator, 80, 28)
        args = child.call_args_list[-1].args[0]
        self.assertIn('--shell=desktop-shell.so', args)
        self.assertNotIn('--shell=kiosk-shell.so', args)
        self.assertNotIn('GDK_SCALE', d.env)
        d.session_group.start.assert_called_once_with()

    def test_early_exit_identifies_failed_process_not_a_previous_live_session(self):
        for attr, label in (('app', 'application'), ('proc', 'compositor'), ('bus', 'session bus')):
            with self.subTest(attr=attr):
                previous = getattr(self.d, attr)
                setattr(self.d, attr, proc(1))
                self.d.phase = 'mapping'
                with self.assertRaisesRegex(RuntimeError, label + r' exited \(status=1, phase=mapping\)'):
                    self.d.poll()
                setattr(self.d, attr, previous)

    def test_mapping_accepts_successful_multiprocess_launcher_exit(self):
        self.d.phase = 'mapping'
        self.d.app = proc(0)
        app = self.d.app
        self.d.evidence.mapped = False
        with patch.object(self.d, '_reap') as reap:
            self.assertIsNone(self.d.poll())
        reap.assert_not_called()
        app.wait.assert_called_once_with(timeout=0.3)
        self.assertTrue(self.d.app_launcher_exited)
        self.assertIsNone(self.d.app)
        self.d.evidence.mapped = True
        self.assertEqual(self.d.poll(), 'ready')

    def test_exited_launcher_pipe_retains_late_child_first_frame(self):
        self.d.phase = 'mapping'
        launcher = self.d.app = proc(0)
        launcher.stdout = Mock()
        self.d.streams[launcher] = True
        with patch.object(display.os, 'read', side_effect=BlockingIOError):
            self.assertIsNone(self.d.poll())
        self.assertIsNone(self.d.app)
        self.assertIn(launcher, self.d.streams)
        launcher.stdout.close.assert_not_called()
        # The real child writes AFTER the launcher has exited. Losing this
        # reader was the device's reproducible Firefox mapping timeout.
        with patch.object(display.os, 'read', side_effect=[WindowTests.SAMPLE, BlockingIOError()]):
            self.assertEqual(self.d.poll(), 'ready')
        self.assertTrue(self.d.evidence.mapped)
        launcher.stdout.close.assert_not_called()
        self.d.phase = 'claimed'
        with patch.object(display.os, 'read', side_effect=BlockingIOError):
            self.assertIsNone(self.d.poll())
        # EOF after handoff is a normal application exit, not an endless live
        # session merely because self.app no longer refers to the launcher.
        with patch.object(display.os, 'read', return_value=b''):
            self.assertEqual(self.d.poll(), 'exited')
        launcher.stdout.close.assert_called_once_with()
        self.assertNotIn(launcher, self.d.streams)

    def test_successful_launcher_exit_after_ready_keeps_inherited_pipe(self):
        for phase in ('ready', 'claiming', 'claimed'):
            with self.subTest(phase=phase):
                self.setUp()
                self.d.phase = phase
                launcher = self.d.app = proc(0)
                launcher.stdout = Mock()
                self.d.streams[launcher] = True
                # An outstanding bounded bind keeps claiming from probing.
                if phase == 'claiming':
                    self.d.touch_proc, self.d.touch_deadline = proc(), 3
                with patch.object(display.os, 'read', side_effect=BlockingIOError):
                    self.assertIsNone(self.d.poll())
                self.assertTrue(self.d.app_launcher_exited)
                self.assertIn(launcher, self.d.streams)
                launcher.stdout.close.assert_not_called()

    def test_retained_launcher_reader_closes_only_after_verified_cgroup_stop(self):
        launcher = proc(0)
        launcher.stdout = Mock()
        self.d.streams[launcher] = True
        self.d.app = None
        self.d.app_launcher_exited = True
        self.d.session_group.stop.return_value = False
        with patch.object(display.os, 'read', side_effect=BlockingIOError):
            with self.assertRaisesRegex(RuntimeError, 'cgroup cleanup'):
                self.d.stop()
            launcher.stdout.close.assert_not_called()
            self.d.session_group.stop.return_value = True
            self.assertTrue(self.d.stop())
        launcher.stdout.close.assert_called_once_with()
        self.assertEqual(self.d.streams, {})

    def test_missing_first_frame_still_times_out_after_launcher_success(self):
        self.d.phase = 'mapping'
        self.d.app = proc(0)
        self.assertIsNone(self.d.poll())
        self.now[0] = self.d.deadline
        with self.assertRaisesRegex(TimeoutError, 'mapping'):
            self.d.poll()
        self.assertFalse(self.d.evidence.mapped)

    def test_mapping_rejects_nonzero_launcher_exit(self):
        self.d.phase = 'mapping'
        self.d.app = proc(1)
        with self.assertRaisesRegex(RuntimeError, r'application exited \(status=1, phase=mapping\)'):
            self.d.poll()

    def test_firefox_uses_persistent_private_profile_without_remote_forwarding(self):
        self.d.entry = CatalogEntry('firefox', 'Firefox', 1, ('/usr/bin/firefox',))
        self.d.state_root = Path('/home/pi/.local/share/mixos/desktop/firefox')
        with patch.object(self.d, '_private_directory', side_effect=lambda path: path):
            self.assertEqual(self.d._application_argv(), ['/usr/bin/firefox', '--no-remote',
                             '--profile', str(self.d.state_root / 'browser-profile')])
        self.d.entry = CatalogEntry('firefox', 'Firefox', 1, ('/usr/bin/firefox', '--new-window'))
        self.assertEqual(self.d._application_argv(), ['/usr/bin/firefox', '--new-window'])

    def test_first_pointer_event_only_after_verified_output_and_without_clicks(self):
        self.d.probe, self.d.probe_deadline = proc(1), 1
        with patch.object(Path, 'is_socket', return_value=True), patch.object(self.d, '_reap'):
            self.d.poll()
        self.d.keyboard.move.assert_not_called()
        self.d.probe = proc(0)
        with patch.object(Path, 'is_socket', return_value=True), \
                patch.object(self.d, '_reap'), patch.object(self.d, '_child', return_value=proc()):
            self.d.poll()
        self.d.keyboard.move.assert_called_once_with(1, 0)
        self.d.keyboard.click.assert_not_called()
        self.d.poll()
        self.d.keyboard.move.assert_called_once_with(1, 0)

    def test_window_gets_separate_cold_start_deadline(self):
        self.now[0] = 7
        self.d.probe, self.d.probe_deadline = proc(0), 8
        with patch.object(Path, 'is_socket', return_value=True), \
                patch.object(self.d, '_reap'), patch.object(self.d, '_child', return_value=proc()):
            self.d.poll()
        self.assertEqual(self.d.phase, 'mapping')
        self.assertEqual(self.d.deadline, 21)
        self.now[0] = 9
        self.assertIsNone(self.d.poll())
        self.now[0] = 21
        with self.assertRaisesRegex(TimeoutError, 'mapping'):
            self.d.poll()

    def test_touchpad_open_poll_pause_close_before_unbind(self):
        self.d.keyboard = Mock()
        pad = Mock()
        self.d.touchpad_factory = Mock(return_value=pad)
        self.d.phase, self.d.touch_owned = 'claiming', True
        self.d.touch_proc = proc(0)
        self.d.probe, self.d.probe_deadline = proc(0), 1
        with patch.object(self.d, '_reap'):
            self.assertEqual(self.d.poll(), 'claimed')
        self.d.touchpad_factory.assert_called_once_with(self.d.keyboard, clock=self.d.clock)
        pad.open.assert_called_once_with()
        self.d.poll()
        pad.poll.assert_called_with(enabled=True)
        self.assertFalse(hasattr(self.d, 'set_locked'))
        def spawn_unbind(*args, **kwargs):
            pad.close.assert_called_once_with()
            return proc()
        with patch.object(self.d, '_child', side_effect=spawn_unbind):
            self.assertFalse(self.d.stop())
        self.assertIsNone(self.d.touchpad)

    def test_failed_touchpad_open_never_claims_and_is_closed_before_detach(self):
        pad = Mock()
        pad.open.side_effect = OSError('not ready')
        self.d.touchpad_factory = Mock(return_value=pad)
        self.d.phase, self.d.touch_owned = 'claiming', True
        self.d.touch_proc = proc(0)
        with patch.object(self.d, '_reap'), self.assertRaises(OSError):
            self.d.poll()
        self.assertEqual(self.d.phase, 'claiming')
        with patch.object(self.d, '_child', return_value=proc()):
            self.assertFalse(self.d.stop())
        pad.close.assert_called_once_with()

    def test_claim_retries_udev_permission_race_without_rebinding(self):
        first, ready = Mock(), Mock()
        first.open.side_effect = PermissionError(errno.EACCES, 'udev pending')
        self.d.touchpad_factory = Mock(side_effect=[first, ready])
        self.d.phase, self.d.touch_owned = 'claiming', True
        self.d.touch_proc = proc(0)
        self.d.probe, self.d.probe_deadline = proc(0), 1
        with patch.object(self.d, '_reap'):
            self.assertIsNone(self.d.poll())
            self.assertIsNone(self.d.touchpad)
            self.assertIsNone(self.d.touch_proc)
            self.assertEqual(self.d.poll(), 'claimed')
        first.close.assert_called_once_with()
        ready.open.assert_called_once_with()

    def test_failed_detach_has_bounded_retry_not_hot_loop(self):
        self.d.phase, self.d.touch_owned = 'stopping', True
        self.d.touch_action, self.d.touch_proc = 'unbind', proc(1)
        with patch.object(self.d, '_reap'), self.assertRaisesRegex(RuntimeError, 'detach'):
            self.d.stop()
        with patch.object(self.d, '_child', return_value=proc()) as child:
            for _ in range(10):
                self.assertFalse(self.d.stop())
            child.assert_not_called()
            self.now[0] = 2
            self.assertFalse(self.d.stop())
            child.assert_called_once()
        self.assertTrue(self.d.touch_owned)

    def test_catalog_validator_replaces_legacy_five_app_allowlist(self):
        validator = Mock(return_value=True)
        d = display.DisplaySupervisor(self.d.config, entry_validator=validator)
        entry = CatalogEntry('trusted-new', 'New app', 0, ('/usr/bin/new-app',),
                             desktop_path='/usr/share/applications/trusted-new.desktop',
                             desktop_id='trusted-new.desktop', desktop_sha256='a' * 64,
                             locale='C')
        d._validate_entry(entry)
        validator.assert_called_once_with(entry)

    def test_legacy_or_arbitrary_app_entry_cannot_pass_production_validation(self):
        d = display.DisplaySupervisor(self.d.config)
        d.phase = 'idle'
        legacy = SimpleNamespace(id='foot', mode=1, argv=('/usr/bin/foot',))
        with self.assertRaisesRegex(ValueError, 'trusted desktop snapshot'):
            d._validate_entry(legacy)

    def test_audio_environment_uses_only_fixed_same_uid_endpoints(self):
        with patch.object(display.os, 'getuid', return_value=1000, create=True), \
                patch.object(self.d, '_audio_endpoint', side_effect=lambda uid, leaf:
                    '/run/user/%d/%s' % (uid, leaf)):
            env = self.d._audio_environment()
        self.assertEqual(env, {'PIPEWIRE_REMOTE': '/run/user/1000/pipewire-0',
                               'PULSE_SERVER': 'unix:/run/user/1000/pulse/native'})
        self.assertNotIn('DISPLAY', env)
        self.assertNotIn('DBUS_SESSION_BUS_ADDRESS', env)

    def test_missing_audio_endpoint_is_diagnosed_without_copying_external_environment(self):
        with patch.object(display.os, 'getuid', return_value=1000, create=True), \
                patch.object(self.d, '_audio_endpoint', side_effect=[FileNotFoundError,
                                                                        FileNotFoundError]), \
                patch.object(display.sys, 'stderr') as stderr:
            env = self.d._audio_environment()
        self.assertEqual(env, {})
        text = ''.join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn('PIPEWIRE_REMOTE', text)
        self.assertIn('PULSE_SERVER', text)

    def test_audio_environment_waits_briefly_for_late_same_uid_sockets(self):
        calls = {'pipewire-0': 0, 'pulse/native': 0}
        def endpoint(uid, leaf):
            calls[leaf] += 1
            if calls[leaf] == 1:
                raise FileNotFoundError(leaf)
            return '/run/user/%d/%s' % (uid, leaf)
        sleeps = []
        def fake_sleep(dt):
            sleeps.append(dt)
            self.now[0] += dt
        with patch.object(display.os, 'getuid', return_value=1000, create=True), \
                patch.object(self.d, '_audio_endpoint', side_effect=endpoint), \
                patch.object(display.sys, 'stderr') as stderr:
            env = self.d._audio_environment(wait=1.0, sleep=fake_sleep)
        self.assertEqual(env, {'PIPEWIRE_REMOTE': '/run/user/1000/pipewire-0',
                               'PULSE_SERVER': 'unix:/run/user/1000/pulse/native'})
        self.assertEqual(len(sleeps), 1)
        stderr.write.assert_not_called()

    def test_audio_endpoint_rejects_unsafe_uid_or_leaf(self):
        for uid, leaf in ((0, 'pipewire-0'), (1000, 'other'), ('1000', 'pipewire-0')):
            with self.subTest(uid=uid, leaf=leaf), self.assertRaises(ValueError):
                self.d._audio_endpoint(uid, leaf)

        d = display.DisplaySupervisor(keyboard_factory=Mock, session_factory=Mock)
        processes = [proc(), proc()]
        with patch.object(d, '_validate', return_value=('/etc/mixos/weston.ini', '/run/mixos', 'card0')), \
                patch.dict(display.os.environ, {'HOME': str(Path.home()), 'DISPLAY': ':99',
                           'PULSE_SERVER': 'tcp:untrusted', 'PIPEWIRE_REMOTE': '/tmp/untrusted',
                           'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/tmp/untrusted'}), \
                patch.object(d, '_audio_environment', return_value={
                    'PIPEWIRE_REMOTE': '/run/user/1000/pipewire-0',
                    'PULSE_SERVER': 'unix:/run/user/1000/pulse/native'}), \
                patch.object(d, '_private_directory', side_effect=lambda path: path), \
                patch.object(display, 'PrivateRuntime', return_value=self.d.runtime), \
                patch.object(d, '_child', side_effect=processes) as child:
            d.start(self.d.entry, 80, 28)
        d.keyboard.open.assert_called_once_with()
        self.assertEqual(d.phase, 'starting')
        self.assertIsNone(d.app)
        commands = [c.args[0] for c in child.call_args_list]
        self.assertEqual(commands[0][0], '/usr/bin/dbus-daemon')
        self.assertIn('--nofork', commands[0])
        self.assertIn('--backend=drm', commands[1])
        self.assertIn('--drm-device=card0', commands[1])
        self.assertIn('--renderer=pixman', commands[1])
        self.assertEqual(d.env['GDK_BACKEND'], 'wayland')
        self.assertNotIn('GDK_SCALE', d.env)
        self.assertNotIn('QT_SCALE_FACTOR', d.env)
        self.assertEqual(d.env['XCURSOR_SIZE'], '24')
        self.assertNotIn('DISPLAY', d.env)
        self.assertEqual(d.env['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=/run/mixos/test/bus')
        self.assertEqual(d.env['XDG_RUNTIME_DIR'], '/run/mixos/test')
        self.assertEqual(d.env['PIPEWIRE_REMOTE'], '/run/user/1000/pipewire-0')
        self.assertEqual(d.env['PULSE_SERVER'], 'unix:/run/user/1000/pulse/native')

    def test_output_probe_spawns_app_but_not_ready_until_real_window(self):
        self.d.probe, self.d.probe_deadline = proc(0), 1
        with patch.object(Path, 'is_socket', return_value=True), \
                patch.object(self.d, '_reap'), patch.object(self.d, '_child', return_value=proc()) as child:
            self.assertIsNone(self.d.poll())
        child.assert_called_once_with(['/usr/bin/foot', '--font=monospace:size=12', '--', '/bin/sh'], debug=True)
        self.assertEqual(self.d.phase, 'mapping')
        self.assertIsNone(self.d.poll())
        self.d.evidence.feed(WindowTests.SAMPLE)
        self.assertEqual(self.d.poll(), 'ready')
        self.d.session_group.set_frozen.assert_not_called()
        self.assertEqual(self.d.diagnostics, b'')

    def test_probe_requires_exact_lcd_and_after_claim_touch_keyboard(self):
        for phase in ('starting', 'claiming'):
            self.d.phase = phase
            with patch.object(self.d, '_child', return_value=proc()) as child:
                self.d._start_probe()
            args = child.call_args.args[0]
            for part in ('--output', 'DPI-1', '--width', '1024', '--height', '768'):
                self.assertIn(part, args)
            self.assertEqual('--input' in args, phase == 'claiming')
            self.assertEqual('--pointer' in args, phase == 'claiming')
            self.assertNotIn('--touch', args)  # physical touch is a private touchpad source

    def test_claim_binding_only_after_ready_and_bounded_to_esp_budget(self):
        with self.assertRaises(ValueError):
            self.d.claim()
        self.d.phase = 'ready'
        with patch.object(self.d, '_child', return_value=proc()) as child:
            self.assertFalse(self.d.claim())
        self.assertTrue(self.d.touch_owned)
        self.assertEqual(self.d.deadline, 4)
        self.assertLess(self.d.touch_deadline, 4)
        child.assert_called_once_with(self.d._touch_argv('bind'), grouped=False)
        self.d.session_group.set_frozen.assert_not_called()
        with patch.object(self.d, '_start_probe') as probe:
            self.assertIsNone(self.d.poll())
            probe.assert_not_called()
        self.d.touch_proc.poll.return_value = 1
        with patch.object(self.d, '_reap'), self.assertRaisesRegex(RuntimeError, 'Goodix bind failed'):
            self.d.poll()

    def test_claim_success_requires_bind_and_second_output_input_probe(self):
        self.d.phase = 'claiming'
        self.d.touch_proc = proc(0)
        self.d.probe, self.d.probe_deadline = proc(0), 1
        with patch.object(self.d, '_reap'):
            self.assertEqual(self.d.poll(), 'claimed')
        self.assertIsNone(self.d.touch_proc)

    def test_keepalive_yield_waits_for_unbind_and_resume_never_restarts_or_freezes(self):
        self.d.keepalive = True
        self.d.phase, self.d.touch_owned = 'claimed', True
        group, compositor, keyboard = self.d.session_group, self.d.proc, self.d.keyboard
        unbind = proc()
        pad = self.d.touchpad = Mock()
        with patch.object(self.d, '_child', return_value=unbind) as child:
            self.assertFalse(self.d.yield_display())
            child.assert_called_once_with(self.d._touch_argv('unbind'), grouped=False)
        self.assertEqual(self.d.phase, 'yielding')
        pad.close.assert_called_once_with()
        keyboard.release_game.assert_called()
        with self.assertRaises(ValueError):
            self.d.input(b'late')
        group.stop.assert_not_called()
        group.set_frozen.assert_not_called()
        self.assertFalse(self.d.yield_display())
        unbind.poll.return_value = 0
        with patch.object(self.d, '_reap'):
            self.assertTrue(self.d.yield_display())
        self.assertEqual(self.d.phase, 'yielded')
        self.assertIs(self.d.proc, compositor)
        self.assertIs(self.d.keyboard, keyboard)
        with patch.object(self.d, '_child', return_value=proc()) as child:
            self.assertFalse(self.d.claim())
            child.assert_called_once_with(self.d._touch_argv('bind'), grouped=False)
        group.start.assert_not_called()
        group.set_frozen.assert_not_called()
        group.stop.assert_not_called()

    def test_keepalive_failed_unbind_withholds_yield_without_stopping_desktop(self):
        self.d.keepalive = True
        self.d.phase, self.d.touch_owned = 'claimed', True
        self.d.touch_action, self.d.touch_proc = 'unbind', proc(1)
        with patch.object(self.d, '_reap'), self.assertRaisesRegex(RuntimeError, 'detach'):
            self.d.yield_display()
        self.assertEqual(self.d.phase, 'yielding')
        self.assertTrue(self.d.touch_owned)
        self.d.session_group.stop.assert_not_called()
        self.d.session_group.set_frozen.assert_not_called()

    def test_mapping_timeout_and_any_child_failure_are_errors(self):
        self.d.phase = 'mapping'
        self.now[0] = 8
        with self.assertRaises(TimeoutError):
            self.d.poll()
        self.now[0] = 0
        self.d.bus.poll.return_value = 1
        with self.assertRaises(RuntimeError):
            self.d.poll()

    def test_stop_must_verify_touch_then_all_cgroup_descendants(self):
        self.d.touch_owned = True
        unbind = proc()
        with patch.object(self.d, '_child', return_value=unbind) as child:
            self.assertFalse(self.d.stop())
        child.assert_called_once_with(self.d._touch_argv('unbind'), grouped=False)
        self.d.session_group.stop.assert_not_called()
        self.assertFalse(self.d.stop())
        unbind.poll.return_value = 0
        group = self.d.session_group
        with patch.object(self.d, '_reap'):
            self.assertTrue(self.d.stop())
        group.stop.assert_called_once_with()
        self.assertEqual(self.d.phase, 'idle')
        self.assertIsNone(self.d.runtime)

    def test_failed_stop_retains_ownership_and_no_new_start(self):
        self.d.touch_owned, self.d.touch_action = True, 'unbind'
        self.d.touch_proc = proc(1)
        with patch.object(self.d, '_reap'), self.assertRaisesRegex(RuntimeError, 'detach'):
            self.d.stop()
        self.assertTrue(self.d.touch_owned)
        self.d.session_group.stop.assert_not_called()
        self.assertIsNotNone(self.d.runtime)
        self.d.touch_owned = False
        self.d.session_group.stop.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'cgroup cleanup'):
            self.d.stop()
        self.assertIsNotNone(self.d.session_group)
        self.assertNotEqual(self.d.phase, 'idle')

    def test_active_privileged_helper_waits_without_blocking_or_success(self):
        self.d.touch_proc, self.d.touch_deadline = proc(), 2.4
        self.assertFalse(self.d.stop())
        self.d.session_group.stop.assert_not_called()
        self.now[0] = 3
        with self.assertRaises(TimeoutError):
            self.d.stop()
        self.assertTrue(self.d.touch_uncertain)
        self.d.touch_proc.poll.return_value = 0
        with self.assertRaisesRegex(RuntimeError, 'no proven terminal state'):
            self.d.stop()

    def test_root_timeout_result_poison_cannot_be_cleared_by_driver_absence(self):
        for code in (124, 137, -9):
            self.d.touch_uncertain = False
            self.d.touch_proc = proc(code)
            with patch.object(self.d, '_reap'), self.assertRaisesRegex(RuntimeError, 'timeout'):
                self.d.stop()
            self.assertTrue(self.d.touch_uncertain)

    def test_two_complete_display_lifetimes_can_reenter_after_verified_release(self):
        entry, runtime = self.d.entry, self.d.runtime
        self.d.phase = 'idle'
        self.d.keyboard_factory = Mock
        self.d.session_factory = Mock
        with patch.object(self.d, '_validate', return_value=('/etc/mixos/weston.ini', '/run/mixos', 'card0')), \
                patch.dict(display.os.environ, {'HOME': str(Path.home())}), \
                patch.object(self.d, '_audio_environment', return_value={}), \
                patch.object(self.d, '_private_directory', side_effect=lambda path: path), \
                patch.object(display, 'PrivateRuntime', return_value=runtime), \
                patch.object(self.d, '_child', side_effect=lambda *a, **kw: proc()), \
                patch.object(Path, 'is_socket', return_value=True), patch.object(self.d, '_reap'):
            for _ in range(2):
                self.d.start(entry, 80, 28)
                self.d.probe, self.d.probe_deadline = proc(0), 1
                self.assertIsNone(self.d.poll())
                self.d.evidence.feed(WindowTests.SAMPLE)
                self.assertEqual(self.d.poll(), 'ready')
                self.assertFalse(self.d.claim())
                self.d.touch_proc.poll.return_value = 0
                self.d.probe, self.d.probe_deadline = proc(0), 1
                self.assertEqual(self.d.poll(), 'claimed')
                self.assertFalse(self.d.stop())
                self.assertEqual(self.d.touch_action, 'unbind')
                self.d.touch_proc.poll.return_value = 0
                self.assertTrue(self.d.stop())
                self.assertEqual(self.d.phase, 'idle')
                self.assertFalse(self.d.touch_uncertain)
                self.assertFalse(self.d.touch_owned)

    def test_clean_bind_failure_allows_reentry_only_after_verified_detach(self):
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, Frame, app_identity
        harness = LinkTests()
        harness.setUp()
        link = harness.link
        link.display = self.d
        link.app_entry, link.app_identity = self.d.entry, (7, 'foot')
        link.app_session = link.session = 9
        link.pending_claim = Frame(C.APP, T.DISPLAY_CLAIM, 44, 9,
                                   payload=app_identity(7, 'foot'))
        self.d.phase, self.d.touch_owned, self.d.touch_action = 'claiming', True, 'bind'
        self.d.touch_proc = proc(1)  # Orderly verification failure, not timeout's 124.
        unbind = proc()
        with patch.object(self.d, '_child', return_value=unbind), patch.object(self.d, '_reap'):
            frames = harness.advance()
            self.assertEqual([f.type for f in frames], [T.ERROR])
            self.assertFalse(link._can_open(10))
            self.assertFalse(self.d.touch_uncertain)
            self.assertEqual(self.d.touch_action, 'unbind')
            self.assertEqual(harness.advance(), [])
            unbind.poll.return_value = 0
            self.assertEqual([f.type for f in harness.advance()], [T.APP_STOPPED])
        self.assertTrue(link._can_open(10))
        self.assertEqual(self.d.phase, 'idle')

    def test_interrupted_bind_withholds_release_and_reentry_even_after_link_reset(self):
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, Frame, app_identity
        for result in (124, 137, -9):
            with self.subTest(result=result):
                self.setUp()
                harness = LinkTests()
                harness.setUp()
                link = harness.link
                link.display = self.d
                link.app_entry, link.app_identity = self.d.entry, (7, 'foot')
                link.app_session = link.session = 9
                link.pending_claim = Frame(C.APP, T.DISPLAY_CLAIM, 44, 9,
                                           payload=app_identity(7, 'foot'))
                self.d.phase, self.d.touch_owned, self.d.touch_action = 'claiming', True, 'bind'
                self.d.touch_proc = proc(result)
                with patch.object(self.d, '_reap'):
                    self.assertEqual([f.type for f in harness.advance()], [T.ERROR])
                self.assertTrue(self.d.touch_uncertain)
                self.assertFalse(link._can_open(10))
                self.assertEqual(harness.advance(), [])
                link.reset()
                self.assertTrue(link.orphan_cleanup)
                self.assertFalse(link._can_open(10))
                self.d.session_group.stop.assert_not_called()

    def test_touch_exit_diagnostic_contains_only_operation_and_status(self):
        self.d.touch_proc, self.d.touch_action = proc(124), 'bind'
        self.d.diagnostics = b'private URL or document metadata'
        with patch.object(display.sys, 'stderr') as stderr, patch.object(self.d, '_reap'):
            self.d._finish_touch(124)
        self.assertEqual(''.join(call.args[0] for call in stderr.write.call_args_list),
                         'mixosd: Goodix bind helper exited: status=124\n')
        self.assertIsNone(self.d.touch_proc)

    def test_input_only_when_claimed(self):
        self.d.keyboard = Mock()
        for phase in ('starting', 'ready', 'claiming'):
            self.d.phase = phase
            with self.assertRaises(ValueError):
                self.d.input(b'x')
        self.d.phase = 'claimed'
        self.d.input(b'x')
        self.d.keyboard.send.assert_called_once_with(b'x')

    def test_alt_space_toggles_touchpad_and_direct_touch_with_debounce(self):
        pad1, pad2 = Mock(), Mock()
        pad1.fd, pad2.fd = 11, 12
        self.d.touchpad_factory = Mock(side_effect=[pad2])
        self.d.touchpad = pad1
        self.d.phase = 'claimed'
        self.assertEqual(self.d.touch_mode, 'touchpad')
        self.assertEqual(self.d.touch_fd(), 11)
        # Alt+Space switches to direct touch and releases EVIOCGRAB (closes reader).
        self.now[0] = 1.0
        self.d.input(display.TOUCH_MODE_TOGGLE_KEY)
        self.assertEqual(self.d.touch_mode, 'direct')
        self.assertIsNone(self.d.touchpad)
        self.assertIsNone(self.d.touch_fd())
        pad1.close.assert_called_once_with()
        self.d.keyboard.release_buttons.assert_called_once_with()
        self.d.keyboard.send.assert_not_called()
        # Rapid repeat within debounce window is ignored.
        self.now[0] = 1.15
        self.d.input(display.TOUCH_MODE_TOGGLE_KEY)
        self.assertEqual(self.d.touch_mode, 'direct')
        # After debounce, Alt+Space re-opens touchpad and reveals cursor.
        self.now[0] = 1.5
        self.d.input(display.TOUCH_MODE_TOGGLE_KEY)
        self.assertEqual(self.d.touch_mode, 'touchpad')
        self.assertIs(self.d.touchpad, pad2)
        self.assertEqual(self.d.touch_fd(), 12)
        pad2.open.assert_called_once_with()
        self.assertEqual([c.args for c in self.d.keyboard.move.call_args_list], [(1, 0), (-1, 0)])
        self.d.keyboard.send.assert_not_called()

    def test_runtime_touchpad_read_error_recovers_without_killing_desktop(self):
        broken, recovered = Mock(), Mock()
        broken.poll.side_effect = OSError('transient read error')
        self.d.touchpad_factory = Mock(return_value=recovered)
        self.d.touchpad = broken
        self.d.phase = 'claimed'
        self.now[0] = 1.0
        self.assertIsNone(self.d.poll())
        broken.close.assert_called_once_with()
        self.assertIsNone(self.d.touchpad)
        self.assertEqual(self.d.phase, 'claimed')
        self.now[0] = 1.6
        self.assertIsNone(self.d.poll())
        recovered.open.assert_called_once_with()
        recovered.poll.assert_called_once_with(enabled=True)

    def test_runtime_failure_releases_then_notes_translate_and_gui_can_open(self):
        import struct
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, app_identity, app_open
        for application in ('shell', 'foot'):
            with self.subTest(application=application):
                self.setUp()
                harness = LinkTests()
                harness.setUp()
                link = harness.link
                link.display = self.d
                entry = self.d.entry
                link.app_entry, link.app_identity = entry, (7, 'foot')
                link.app_session = link.session = 9
                old = self.d.runtime
                old.cleanup.side_effect = PermissionError(errno.EACCES, 'private-document-secret')
                old.abandon = Mock()
                old.reap_abandoned = Mock()
                with patch.object(self.d, '_reap'), patch.object(display.sys, 'stderr') as stderr:
                    harness.send(C.APP, T.DISPLAY_RELEASE, 9, app_identity(7, 'foot'))
                self.assertEqual([f.type for f in harness.drain()], [T.DISPLAY_RELEASED])
                self.assertEqual(self.d.phase, 'idle')
                self.assertIsNone(link.pending_stop)
                self.assertIsNone(self.d.runtime)
                self.assertEqual(self.d.retained_runtimes, [old])
                old.abandon.assert_called_once_with()
                self.assertNotIn('private-document-secret', ''.join(c.args[0] for c in stderr.write.call_args_list))
                if application != 'foot':
                    encoded = application.encode()
                    harness.send(C.TERMINAL, T.OPEN, 10,
                                 struct.pack('<HHB', 80, 28, len(encoded)) + encoded)
                    self.assertEqual([f.type for f in harness.drain()], [T.OPENED])
                    self.assertEqual(link.shell.app, application)
                else:
                    harness.registry.entries = (entry,)
                    new_runtime = SimpleNamespace(name='/run/mixos/new', cleanup=Mock())
                    with patch.object(self.d, '_validate', return_value=('/etc/mixos/weston.ini', '/run/mixos', 'card0')), \
                            patch.object(display, 'PrivateRuntime', return_value=new_runtime), \
                            patch.dict(display.os.environ, {'HOME': str(Path.home())}), \
                            patch.object(self.d, '_audio_environment', return_value={}), \
                            patch.object(self.d, '_private_directory', side_effect=lambda p: p), \
                            patch.object(self.d, '_child', side_effect=lambda *a, **kw: proc()):
                        self.d.keyboard_factory, self.d.session_factory = Mock, Mock
                        harness.send(C.APP, T.APP_OPEN, 10, app_open(7, 80, 28, 'foot'))
                    self.assertEqual(harness.drain(), [])
                    self.assertEqual(self.d.phase, 'starting')
                    self.assertIs(self.d.runtime, new_runtime)
                    self.assertIsNotNone(link.pending_open)
                    self.assertIsNot(self.d.runtime, old)

    def test_unmount_timeout_releases_hardware_and_late_helper_cannot_touch_next_runtime(self):
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, app_identity
        harness = LinkTests()
        harness.setUp()
        link = harness.link
        link.display = self.d
        link.app_entry, link.app_identity = self.d.entry, (7, 'foot')
        link.app_session = link.session = 9
        fixture = RuntimeTests()
        fixture.setUp()
        old = fixture.r
        self.d.runtime = old
        target = old.name + '/gvfs'
        with patch.object(old, '_mounts', return_value={target: 54}), patch.object(self.d, '_reap'):
            harness.send(C.APP, T.DISPLAY_RELEASE, 9, app_identity(7, 'foot'))
            self.assertEqual(harness.drain(), [])
            self.assertEqual(self.d.cleanup_stage, 'runtime')
            helper = old.proc
            fixture.now[0] = old.deadline
            self.assertEqual([f.type for f in harness.advance()], [T.DISPLAY_RELEASED])
            self.assertTrue(link._can_open(10))
            self.assertEqual(self.d.retained_runtimes, [old])
            helper.kill.assert_called()
            fresh = Mock()
            self.d.runtime = fresh
            helper.poll.return_value = 0
            old.reap_abandoned()
            old._remove.assert_not_called()
            fresh.cleanup.assert_not_called()
            self.assertIs(self.d.runtime, fresh)

    def test_runtime_pending_delays_ack_until_safe_completion(self):
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, app_identity
        harness = LinkTests()
        harness.setUp()
        link = harness.link
        link.display = self.d
        link.app_entry, link.app_identity = self.d.entry, (7, 'foot')
        link.app_session = link.session = 9
        self.d.runtime.cleanup.side_effect = [False, True]
        with patch.object(self.d, '_reap'):
            harness.send(C.APP, T.DISPLAY_RELEASE, 9, app_identity(7, 'foot'))
            self.assertEqual(harness.drain(), [])
            self.assertFalse(link._can_open(10))
            self.assertEqual([f.type for f in harness.advance()], [T.DISPLAY_RELEASED])
        self.assertTrue(link._can_open(10))

    def test_hardware_failure_never_attempts_runtime_housekeeping(self):
        for stage in ('touch', 'cgroup'):
            self.setUp()
            self.d.touch_uncertain = stage == 'touch'
            self.d.session_group.stop.return_value = False
            with self.assertRaises(RuntimeError):
                self.d.stop()
            self.d.runtime.cleanup.assert_not_called()
            self.assertEqual(self.d.retained_runtimes, [])
            self.assertEqual(self.d.cleanup_stage, stage)
            self.assertNotEqual(self.d.phase, 'idle')

    def test_unknown_cleanup_programming_error_is_not_swallowed(self):
        self.d.runtime.cleanup.side_effect = ValueError('unexpected implementation fault')
        with patch.object(self.d, '_reap'), self.assertRaises(ValueError):
            self.d.stop()
        self.assertEqual(self.d.phase, 'stopping')
        self.assertEqual(self.d.retained_runtimes, [])

    def test_retention_cap_refuses_new_gui_without_blocking_tui(self):
        import struct
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, app_open
        harness = LinkTests()
        harness.setUp()
        link = harness.link
        link.display = self.d
        entry = self.d.entry
        harness.registry.entries = (entry,)
        self.d.phase, self.d.runtime = 'idle', None
        self.d.retained_runtimes = [Mock(), Mock()]
        with patch.object(self.d, '_validate', return_value=('/etc/mixos/weston.ini', '/run/mixos', 'card0')), \
                patch.object(display, 'PrivateRuntime') as runtime:
            harness.send(C.APP, T.APP_OPEN, 10, app_open(7, 80, 28, 'foot'))
        self.assertEqual([f.type for f in harness.drain()], [T.ERROR])
        runtime.assert_not_called()
        self.assertEqual(self.d.phase, 'idle')
        harness.send(C.TERMINAL, T.OPEN, 11, struct.pack('<HHB', 80, 28, 5) + b'shell')
        self.assertEqual([f.type for f in harness.drain()], [T.OPENED])

    def test_journal_failure_logs_only_fixed_stage_and_numeric_sessions(self):
        from test_hybrid_linux import LinkTests
        from protocol import Channel as C, Type as T, Frame
        harness = LinkTests()
        harness.setUp()
        harness.link.display = self.d
        self.d.phase, self.d.cleanup_stage = 'stopping', 'runtime'
        with patch.object(display.sys, 'stderr') as stderr:
            harness.link.error(Frame(C.APP, T.APP_STOP, 44, 123), 'SECRET user URL/path')
        text = ''.join(c.args[0] for c in stderr.write.call_args_list)
        self.assertIn('session=123 active_session=0 phase=stopping stage=runtime', text)
        self.assertNotIn('SECRET', text)

    def test_root_touch_command_has_no_user_path_or_arbitrary_action(self):
        for action in ('bind', 'unbind'):
            args = self.d._touch_argv(action)
            self.assertEqual(args[:5], ['/usr/bin/sudo', '-n', '/usr/bin/timeout', '-s', 'TERM'])
            self.assertEqual(args[-4:], ['/usr/bin/python3', '-I', '/opt/mixos/linux/hybrid_touch.py', action])
        with self.assertRaises(ValueError):
            self.d._touch_argv('bind ../../driver')


class RuntimeTests(unittest.TestCase):
    """Kernel snapshots/processes are simulated, never mounts or fusermount."""
    def setUp(self):
        self.now = [0.0]
        self.r = display.PrivateRuntime.__new__(display.PrivateRuntime)
        self.r.clock = lambda: self.now[0]
        self.r.spawn = Mock(return_value=proc())
        self.r.name = '/run/mixos/display-123abcde'
        self.r.uid, self.r.gid = 1000, 20
        self.r.identity, self.r._root_identity = (1, 42), (1, 41)
        self.r.proc, self.r.target = None, None
        self.r.deadline, self.r.failed = 0, False
        self.r.attempted = set()
        self.r._verify = Mock()
        self.r._remove = Mock()

    def mount(self, leaf='gvfs', ident=54, **changes):
        values = dict(target=self.r.name + '/' + leaf, root='/',
                      kind='fuse.gvfsd-fuse' if leaf == 'gvfs' else 'fuse.portal',
                      source='gvfsd-fuse' if leaf == 'gvfs' else 'portal',
                      flags='rw,nosuid,nodev', options='rw,user_id=1000,group_id=20')
        values.update(changes)
        return ('%d 24 0:39 {root} {target} {flags} shared:168 - '
                '{kind} {source} {options}\n' % ident).format(**values)

    def snapshot(self, text):
        with patch('builtins.open', mock_open(read_data=text)):
            return self.r._mounts()

    def test_exact_two_mounts_and_sibling_ignored(self):
        mounts = self.snapshot(self.mount() + self.mount('doc', 55) +
                               self.mount(target=self.r.name + '-other/gvfs'))
        self.assertEqual(mounts, {self.r.name + '/gvfs': 54, self.r.name + '/doc': 55})

    def test_reject_mount_policy_before_any_helper_or_deletion(self):
        for changes in (
                {'target': self.r.name}, {'target': self.r.name + '/other'},
                {'target': self.r.name + '/doc/child'}, {'target': self.r.name + '/gvfs/../doc'},
                {'target': self.r.name + '/gvfs\\040bad'},
                {'root': '/subdir'}, {'kind': 'ext4'}, {'source': 'other'},
                {'flags': 'rw,nodev'}, {'options': 'rw,user_id=0,group_id=20'},
                {'options': 'rw,user_id=1000,group_id=1000'},
                {'options': 'rw,user_id=1000,group_id=20,allow_other'},
                {'options': 'rw,user_id=1000,group_id=20,allow_root'},
                {'options': 'rw,user_id=1000,user_id=1000,group_id=20'}):
            with self.subTest(changes=changes), self.assertRaises(display.RuntimeCleanupError):
                self.snapshot(self.mount(**changes))
        self.r.spawn.assert_not_called()
        self.r._remove.assert_not_called()

    def test_stacked_unknown_and_oversized_mountinfo_rejected(self):
        for text in (self.mount() + self.mount(ident=99), 'malformed\n',
                     'x' * (self.r.MOUNT_LIMIT + 1), self.mount(target='/bad\\999')):
            with self.subTest(size=len(text)), self.assertRaises(display.RuntimeCleanupError):
                self.snapshot(text)

    def test_octal_decoding_does_not_reinterpret_literal_backslash(self):
        self.assertEqual(self.r._decode(r'/a\040b\011c\012d\134040'), '/a b\tc\nd\\040')

    def test_no_mounts_removes_directory_without_helper(self):
        with patch.object(self.r, '_mounts', return_value={}):
            self.assertTrue(self.r.cleanup())
        self.r._remove.assert_called_once_with()
        self.r.spawn.assert_not_called()

    def test_unmount_argv_bounded_and_verified_before_removal(self):
        target = self.r.name + '/gvfs'
        with patch.object(self.r, '_mounts', side_effect=[{target: 54}, {target: 54}, {}]):
            self.assertFalse(self.r.cleanup())
            self.assertFalse(self.r.cleanup())
            self.r._remove.assert_not_called()
            self.r.proc.poll.return_value = 0
            self.assertTrue(self.r.cleanup())
        args, options = self.r.spawn.call_args
        self.assertEqual(args[0], ['/usr/bin/fusermount3', '-u', '-z', '--', target])
        self.assertNotIn('shell', options)
        self.assertEqual(options['env'], {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
        self.assertEqual(self.r.deadline, 1.0)
        self.r._remove.assert_called_once_with()

    def test_nonzero_result_requires_actual_mount_absence(self):
        target = self.r.name + '/gvfs'
        with patch.object(self.r, '_mounts', return_value={target: 54}):
            self.r.cleanup()
            self.r.proc.poll.return_value = 1
            with self.assertRaisesRegex(display.RuntimeCleanupError, 'unverified'):
                self.r.cleanup()
        self.r._remove.assert_not_called()

    def test_success_result_still_rejects_replaced_mount(self):
        target = self.r.name + '/gvfs'
        with patch.object(self.r, '_mounts', side_effect=[{target: 54}, {target: 54}, {target: 99}]):
            self.r.cleanup()
            self.r.proc.poll.return_value = 0
            with self.assertRaisesRegex(display.RuntimeCleanupError, 'unverified'):
                self.r.cleanup()
        self.r._remove.assert_not_called()

    def test_changed_snapshot_before_spawn_never_unmounts(self):
        target = self.r.name + '/gvfs'
        with patch.object(self.r, '_mounts', side_effect=[{target: 54}, {target: 99}]):
            with self.assertRaisesRegex(display.RuntimeCleanupError, 'changed'):
                self.r.cleanup()
        self.r.spawn.assert_not_called()

    def test_two_helpers_then_no_mounts(self):
        a, b = self.r.name + '/doc', self.r.name + '/gvfs'
        with patch.object(self.r, '_mounts', side_effect=[{a: 1, b: 2}, {a: 1, b: 2},
                                                       {b: 2}, {b: 2}, {}]):
            self.r.cleanup()
            self.r.proc.poll.return_value = 0
            self.assertFalse(self.r.cleanup())
            self.assertTrue(self.r.cleanup())
        self.assertEqual(self.r.spawn.call_count, 2)

    def test_reappeared_completed_mount_never_unmounted_again(self):
        a, b = self.r.name + '/doc', self.r.name + '/gvfs'
        with patch.object(self.r, '_mounts', side_effect=[{a: 1}, {a: 1}, {b: 2}, {b: 2}, {a: 3}]):
            self.r.cleanup()
            self.r.proc.poll.return_value = 0
            self.r.cleanup()
            with self.assertRaisesRegex(display.RuntimeCleanupError, 'reappeared'):
                self.r.cleanup()
        self.assertEqual(self.r.spawn.call_count, 2)
        self.r._remove.assert_not_called()

    def test_timeout_and_late_success_never_resume_cleanup(self):
        for result in (None, 0):
            with self.subTest(result=result):
                self.setUp()
                target = self.r.name + '/gvfs'
                with patch.object(self.r, '_mounts', return_value={target: 54}):
                    self.r.cleanup()
                    helper = self.r.proc
                    helper.poll.return_value = result
                    self.now[0] = self.r.deadline  # Exact boundary is expired.
                    with self.assertRaisesRegex(display.RuntimeCleanupError, 'timeout'):
                        self.r.cleanup()
                    helper.poll.return_value = 0
                    self.r.reap_abandoned()
                    self.assertIsNone(self.r.proc)
                    with self.assertRaisesRegex(display.RuntimeCleanupError, 'retained'):
                        self.r.cleanup()
                self.r._remove.assert_not_called()
                self.assertEqual(self.r.spawn.call_count, 1)

    def test_identity_symlink_owner_and_mode_validation(self):
        for mode, uid in ((stat.S_IFLNK | 0o700, 1000), (stat.S_IFREG | 0o700, 1000),
                          (stat.S_IFDIR | 0o777, 1000), (stat.S_IFDIR | 0o700, 0)):
            path = Mock()
            path.lstat.return_value = SimpleNamespace(st_mode=mode, st_uid=uid)
            with self.assertRaises(display.RuntimeCleanupError):
                display.PrivateRuntime._directory(path, 1000)

    def test_original_runtime_and_root_identity_required(self):
        del self.r._verify
        for name in ('/tmp/display-123abcde', '/run/mixos/display-123abcde/../other',
                     '/run/mixos/display-123abcde/gvfs', '/run/mixos/display-123abcde-other'):
            self.r.name = name
            with patch.object(self.r, '_ancestors'), self.assertRaises(display.RuntimeCleanupError):
                self.r._verify()
        self.r.name = '/run/mixos/display-123abcde'
        with patch.object(self.r, '_ancestors'), patch.object(self.r, '_directory', return_value=(1, 999)):
            with self.assertRaises(display.RuntimeCleanupError):
                self.r._verify()

    def test_mount_appearing_at_delete_boundary_prevents_traversal(self):
        del self.r._remove
        with patch.object(self.r, '_mounts', return_value={self.r.name + '/gvfs': 99}), \
                patch.object(display.os, 'open') as opened:
            with self.assertRaisesRegex(display.RuntimeCleanupError, 'reappeared'):
                self.r._remove()
        opened.assert_not_called()

    def test_retained_limit_survives_restart_and_never_adopts_old_paths(self):
        entries = Mock()
        entries.__enter__ = Mock(return_value=iter([SimpleNamespace(name='display-old1'),
                                                  SimpleNamespace(name='display-old2')]))
        entries.__exit__ = Mock(return_value=False)
        with patch.object(display.os, 'geteuid', return_value=1000, create=True), \
                patch.object(display.os, 'getegid', return_value=20, create=True), \
                patch.object(display.PrivateRuntime, '_ancestors'), \
                patch.object(display.PrivateRuntime, '_directory', return_value=(1, 41)), \
                patch.object(display.os, 'scandir', return_value=entries), \
                patch.object(display.tempfile, 'mkdtemp') as mkdir:
            with self.assertRaisesRegex(display.RuntimeCleanupError, 'retained-limit'):
                display.PrivateRuntime()
            mkdir.assert_not_called()


@unittest.skipUnless(sys.platform == 'linux', 'Linux fd-relative runtime removal')
class RuntimeFilesystemTests(unittest.TestCase):
    """Ordinary-user temporary files only, no mount or helper execution."""
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'display-123abcde'
        self.path.mkdir(mode=0o700)
        self.r = display.PrivateRuntime.__new__(display.PrivateRuntime)
        self.r.ROOT, self.r.name = str(self.root), str(self.path)
        self.r.clock = lambda: 0
        info, root = self.path.stat(), self.root.stat()
        self.r.identity = (info.st_dev, info.st_ino)
        self.r._root_identity = (root.st_dev, root.st_ino)
        self.r._verify = Mock()  # Temporary fixture, never production /run/mixos.
        self.r._mounts = Mock(return_value={})

    def test_fd_cleanup_unlinks_symlink_without_touching_external_tree(self):
        external = self.root / 'external'
        external.mkdir()
        (external / 'document').write_text('must survive')
        (self.path / 'link').symlink_to(external, target_is_directory=True)
        (self.path / 'private').mkdir()
        (self.path / 'private' / 'socket-placeholder').write_text('temporary')
        self.r._remove()
        self.assertFalse(self.path.exists())
        self.assertEqual((external / 'document').read_text(), 'must survive')

    def test_large_tree_is_retained_with_bounded_deletion(self):
        for number in range(257):
            (self.path / str(number)).touch()
        with self.assertRaisesRegex(display.RuntimeCleanupError, 'tree-limit'):
            self.r._remove()
        self.assertTrue(self.path.is_dir())
        self.assertGreaterEqual(len(list(self.path.iterdir())), 1)

    def test_changed_root_identity_never_deletes(self):
        (self.path / 'keep').touch()
        self.r._root_identity = (0, 0)
        with self.assertRaisesRegex(display.RuntimeCleanupError, 'identity'):
            self.r._remove()
        self.assertTrue((self.path / 'keep').exists())


if __name__ == '__main__':
    unittest.main()
