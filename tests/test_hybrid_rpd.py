"""Raspberry Pi Desktop (labwc) contracts; no device or package operations."""
import os
from pathlib import Path
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path[:0] = [str(ROOT / 'linux'), str(ROOT / 'tools')]

import hybrid_display as display
import hybrid_rpd as rpd
from desktop_catalog import CatalogEntry
from hybrid_window import WindowEvidence


def line(direction, text):
    return (direction + text + '\n').encode()


def panel_trace(namespace='panel', base=30):
    return b''.join((
        line('-> ', 'zwlr_layer_shell_v1#4.get_layer_surface(new id '
                    f'zwlr_layer_surface_v1#{base}, wl_surface#{base + 1}, '
                    f'wl_output#12, 2, "{namespace}")'),
        line('   ', f'zwlr_layer_surface_v1#{base}.configure(80, 1024, 64)'),
        line('-> ', f'zwlr_layer_surface_v1#{base}.ack_configure(80)'),
        line('-> ', f'wl_surface#{base + 1}.attach(wl_buffer#{base + 2}, 0, 0)'),
        line('-> ', f'wl_surface#{base + 1}.frame(new id wl_callback#{base + 3})'),
        line('-> ', f'wl_surface#{base + 1}.commit()'),
        line('   ', f'wl_surface#{base + 1}.enter(wl_output#12)'),
        line('   ', f'wl_callback#{base + 3}.done(100)'),
    ))


OUTPUT = b''.join((
    line('-> ', 'wl_registry#2.bind(9, "wl_output", 4, new id wl_output#12)'),
    line('   ', 'wl_output#12.name("DPI-1")'),
    line('   ', 'wl_output#12.mode(3, 1024, 768, 60000)'),
))
TRACE = OUTPUT + panel_trace()
ENTRY = CatalogEntry('mixos-desktop', 'Desktop', 1, ('/usr/bin/labwc-pi',))


def child(result=None, pid=123):
    proc = Mock(stdout=None, pid=pid)
    proc.poll.return_value = result
    return proc


class LayerEvidenceTests(unittest.TestCase):
    def test_panel_requires_output_identity_and_a_real_frame(self):
        evidence = rpd.LayerEvidence()
        self.assertFalse(evidence.feed(TRACE[:-1]))
        self.assertTrue(evidence.feed(TRACE[-1:]))
        self.assertTrue(evidence.mapped)
        self.assertEqual(evidence.pending, b'')

    def test_missing_any_required_event_is_rejected(self):
        for missing in (b'bind(', b'.name(', b'.mode(', b'get_layer_surface', b'configure(',
                        b'ack_configure', b'attach(', b'frame(', b'commit(', b'enter(', b'done('):
            with self.subTest(missing=missing):
                partial = b'\n'.join(line for line in TRACE.splitlines() if missing not in line)
                self.assertFalse(rpd.LayerEvidence().feed(partial))

    def test_official_wf_panel_uses_xdg_output_name_and_unfocus_namespace(self):
        trace = b''.join((
            line('-> ', 'wl_registry#2.bind(9, "wl_output", 4, new id wl_output#12)'),
            line('-> ', 'zxdg_output_manager_v1#5.get_xdg_output(new id zxdg_output_v1#21, wl_output#12)'),
            line('   ', 'zxdg_output_v1#21.name("DPI-1")'),
            line('   ', 'wl_output#12.mode(3, 1024, 768, 60000)'),
        )) + panel_trace('$unfocus panel')
        self.assertTrue(rpd.LayerEvidence().feed(trace))

    def test_only_the_official_panel_namespace_is_accepted(self):
        self.assertFalse(rpd.LayerEvidence().feed(OUTPUT + panel_trace('background')))
        self.assertFalse(rpd.LayerEvidence().feed(OUTPUT + panel_trace('panel', 40).replace(
            b'wl_output#12', b'wl_output#99')))
        self.assertFalse(rpd.LayerEvidence().feed(b'READY\nlabwc started\nwayland-0\n'))
        self.assertFalse(rpd.LayerEvidence().feed(WindowEvidence().pending))


        broken = TRACE.replace(
            b'-> wl_surface#31.commit()\n',
            b'')
        self.assertFalse(rpd.LayerEvidence().feed(broken))
        for event in (
                b' -> wl_surface#31.attach(nil, 0, 0)\n',
                b' -> wl_surface#31.destroy()\n',
                b' -> zwlr_layer_surface_v1#30.destroy()\n',
                b'    zwlr_layer_surface_v1#30.closed()\n',
                b'    wl_surface#31.leave(wl_output#12)\n',
                b'    zwlr_layer_surface_v1#30.configure(81, 1024, 64)\n'
                b' -> zwlr_layer_surface_v1#30.ack_configure(81)\n'):
            self.assertFalse(rpd.LayerEvidence().feed(TRACE.replace(
                b'   wl_callback#33.done(100)\n', event + b'   wl_callback#33.done(100)\n')), event)

    def test_debug_timestamps_queue_prefixes_and_protocol_errors(self):
        def annotated(data):
            return b''.join(b'[2162987.978] {Default Queue} ' + raw + b'\n'
                            for raw in data.splitlines())

        self.assertTrue(rpd.LayerEvidence().feed(annotated(TRACE)))
        self.assertFalse(rpd.LayerEvidence().feed(
            annotated(TRACE + b' wl_display#1.error(nil, 1, "failure")')))
        for prefix in (b'{unterminated ', b'{unexpected}{extra} ', b'{' + b'x' * 65 + b'} '):
            malformed = b''.join(prefix + raw + b'\n' for raw in TRACE.splitlines())
            self.assertFalse(rpd.LayerEvidence().feed(malformed))

    def test_memory_limits_fail_closed(self):
        evidence = rpd.LayerEvidence()
        self.assertFalse(evidence.feed(b'x' * 100000))
        self.assertTrue(evidence.failed)
        self.assertLessEqual(len(evidence.pending), 16384)
        flood = b''.join(
            f' -> wl_registry#2.bind({n}, "wl_output", 4, new id wl_output#{n})\n'.encode()
            for n in range(65))
        bounded = rpd.LayerEvidence()
        self.assertFalse(bounded.feed(flood + TRACE))
        self.assertTrue(bounded.failed)


class RpdIdentityTests(unittest.TestCase):
    def test_config_checks_exact_package_autostart_and_executables(self):
        with patch.object(rpd, '_trusted_file', side_effect=lambda path, executable=False: Path(path)), \
                patch.object(Path, 'read_text', return_value=rpd.AUTOSTART):
            rpd.validate_config()
        with patch.object(rpd, '_trusted_file', side_effect=lambda path, executable=False: Path(path)), \
                patch.object(Path, 'read_text', return_value=rpd.AUTOSTART.replace('wf-panel-pi', 'other-panel')):
            with self.assertRaisesRegex(ValueError, 'autostart'):
                rpd.validate_config()

    def test_root_owned_fixed_files_and_executables_are_required(self):
        regular = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=0)
        directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        with patch.object(Path, 'lstat', autospec=True,
                          side_effect=lambda path: directory if str(path) in ('/', '/usr', '/usr/bin')
                          else regular):
            rpd._trusted_file('/usr/bin/labwc', executable=True)
        for mode, uid in ((stat.S_IFLNK | 0o777, 0), (stat.S_IFREG | 0o644, 1000),
                          (stat.S_IFREG | 0o666, 0)):
            with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=mode, st_uid=uid)):
                with self.assertRaisesRegex(ValueError, 'Raspberry Pi desktop'):
                    rpd._trusted_file('/usr/bin/labwc')

    def test_same_pid_must_be_labwc_in_the_exact_session_cgroup(self):
        group = '/sys/fs/cgroup/system.slice/mixosd.service/mixos-graph-' + 'a' * 32
        with patch.object(os, 'getuid', return_value=1000, create=True), \
                patch.object(Path, 'stat', return_value=SimpleNamespace(st_uid=1000)), \
                patch.object(os, 'readlink', return_value=rpd.LABWC), \
                patch.object(Path, 'read_text', return_value='0::' + group[len('/sys/fs/cgroup'):] + '\n'):
            self.assertTrue(rpd.process_identity(42, rpd.LABWC, group))
            with patch.object(os, 'readlink', return_value='/usr/bin/pcmanfm-pi'):
                self.assertFalse(rpd.process_identity(42, rpd.LABWC, group))
            with patch.object(Path, 'read_text', return_value='0::/user.slice/other\n'):
                self.assertFalse(rpd.process_identity(42, rpd.LABWC, group))
        self.assertFalse(rpd.process_identity(1, rpd.LABWC, group))


class SupervisorRpdTests(unittest.TestCase):
    def supervisor(self, entry=ENTRY):
        supervisor = display.DisplaySupervisor(entry_validator=lambda e: True, keyboard_factory=Mock,
                                              session_factory=Mock, clock=lambda: 0)
        supervisor.entry, supervisor.phase, supervisor.deadline = entry, 'starting', 8
        supervisor.env = {'PATH': '/usr/bin:/bin'}
        supervisor.runtime = SimpleNamespace(name='/run/mixos/display-abcdefgh', cleanup=Mock(return_value=True))
        supervisor.session_group = Mock(path='/sys/fs/cgroup/system.slice/mixosd.service/mixos-graph-' + 'a' * 32)
        supervisor.keyboard = Mock()
        supervisor.proc, supervisor.bus = child(), child(pid=124)
        return supervisor

    def test_only_exact_labwc_catalog_identity_selects_raspberry_pi_desktop(self):
        for entry, expected in (
                (ENTRY, True),
                (CatalogEntry('other', 'Other', 1, ENTRY.argv), False),
                (CatalogEntry('mixos-desktop', 'Other', 1, ('/usr/bin/foot',)), False),
                (CatalogEntry('mixos-desktop', 'Other', 1, ENTRY.argv + ('--extra',)), False)):
            self.assertEqual(display.DisplaySupervisor._is_desktop(entry), expected)

    def test_start_uses_labwc_pi_and_official_session_environment(self):
        supervisor = self.supervisor()
        with patch.object(supervisor, '_validate', return_value=(None, '/run/mixos', 'card1')), \
                patch.object(display, 'PrivateRuntime', return_value=supervisor.runtime), \
                patch.dict(os.environ, {'HOME': str(Path.home()), 'WLR_BACKENDS': 'x11', 'DISPLAY': ':0'}), \
                patch.object(supervisor, '_audio_environment', return_value={}), \
                patch.object(supervisor, '_private_directory', side_effect=lambda path: path), \
                patch.object(supervisor, '_prepare_rpd_scale'), \
                patch.object(supervisor, '_prepare_gui_ime'), \
                patch.object(supervisor, '_child', side_effect=[child(), child()]) as spawn:
            supervisor.start(ENTRY, 80, 28)
        self.assertEqual(spawn.call_args_list[1].args[0], [rpd.LAUNCHER])
        self.assertTrue(spawn.call_args_list[1].kwargs['debug'])
        self.assertEqual(supervisor.env['WAYLAND_DISPLAY'], rpd.SOCKET)
        self.assertEqual(supervisor.env['XDG_CURRENT_DESKTOP'], 'rpd-labwc')
        self.assertEqual(supervisor.env['DESKTOP_SESSION'], 'rpd-labwc')
        self.assertEqual(supervisor.env['WLR_BACKENDS'], 'drm,libinput')
        self.assertEqual(supervisor.env['WLR_DRM_DEVICES'], '/dev/dri/card1')
        self.assertNotIn('LD_LIBRARY_PATH', supervisor.env)
        self.assertIsInstance(supervisor.evidence, rpd.LayerEvidence)

    def test_existing_apps_keep_weston_and_window_evidence(self):
        entry = CatalogEntry('foot', 'Terminal', 1, ('/usr/bin/foot',))
        supervisor = self.supervisor(entry)
        with patch.object(supervisor, '_validate', return_value=('/etc/mixos/weston.ini', '/run/mixos', 'card1')), \
                patch.object(display, 'PrivateRuntime', return_value=supervisor.runtime), \
                patch.dict(os.environ, {'HOME': str(Path.home())}), \
                patch.object(supervisor, '_audio_environment', return_value={}), \
                patch.object(supervisor, '_private_directory', side_effect=lambda path: path), \
                patch.object(supervisor, '_prepare_rpd_scale'), \
                patch.object(supervisor, '_prepare_gui_ime'), \
                patch.object(supervisor, '_child', side_effect=[child(), child()]) as spawn:
            supervisor.start(entry, 80, 28)
        self.assertEqual(spawn.call_args_list[1].args[0][0], '/usr/bin/weston')
        self.assertIn('--socket=mixos-display', spawn.call_args_list[1].args[0])
        self.assertIsInstance(supervisor.evidence, WindowEvidence)

    def test_probe_authenticates_labwc_pid_on_the_exact_private_socket(self):
        supervisor = self.supervisor()
        supervisor.config = dict(output='DPI-1', width=1024, height=768)
        with patch.object(supervisor, '_child', return_value=child()) as spawn:
            supervisor._start_probe()
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[argv.index('--socket') + 1].replace('\\', '/'),
                         supervisor.runtime.name + '/' + rpd.SOCKET)
        self.assertEqual(argv[argv.index('--pid') + 1], str(supervisor.proc.pid))

    def test_panel_mapping_requires_live_labwc_identity(self):
        supervisor = self.supervisor()
        supervisor.phase, supervisor.deadline = 'mapping', 8
        supervisor.evidence = rpd.LayerEvidence()
        supervisor.evidence.feed(TRACE)
        with patch.object(supervisor, '_rpd_identity', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'identity'):
                supervisor.poll()
        supervisor.session_group.set_frozen.assert_not_called()
        with patch.object(supervisor, '_rpd_identity', return_value=True):
            self.assertEqual(supervisor.poll(), 'ready')
        supervisor.session_group.set_frozen.assert_not_called()

    def test_ime_starts_only_after_authenticated_output_probe(self):
        supervisor = self.supervisor()
        supervisor.probe, supervisor.probe_deadline = child(0), 1
        with patch.object(Path, 'is_socket', return_value=True), patch.object(supervisor, '_reap'), \
                patch.object(display, 'is_safe_executable', return_value=True), \
                patch.object(supervisor, '_child', return_value=child(pid=125)) as spawn:
            supervisor.poll()
        self.assertEqual(spawn.call_args.args[0], ['/usr/bin/fcitx5'])
        self.assertEqual(supervisor.phase, 'mapping')
        self.assertIsNotNone(supervisor.ime)

    def test_clean_labwc_exit_is_fatal_before_handoff(self):
        supervisor = self.supervisor()
        supervisor.phase, supervisor.proc = 'mapping', child(0)
        with self.assertRaisesRegex(RuntimeError, 'compositor exited'):
            supervisor.poll()

    def test_stop_preserves_touch_and_cgroup_barriers_before_reaping_ime(self):
        supervisor = self.supervisor()
        supervisor.phase, supervisor.touch_owned = 'claimed', True
        supervisor.ime, supervisor.app = child(), child()
        with patch.object(supervisor, '_child', return_value=child()) as spawn:
            self.assertFalse(supervisor.stop())
        self.assertEqual(supervisor.touch_action, 'unbind')
        supervisor.session_group.stop.assert_not_called()
        supervisor.touch_proc.poll.return_value = 0
        supervisor.session_group.stop.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'cgroup cleanup'):
            supervisor.stop()
        supervisor.ime.wait.assert_not_called()
        supervisor.session_group.stop.return_value = True
        with patch.object(supervisor, '_reap'):
            self.assertTrue(supervisor.stop())
        self.assertIsNone(supervisor.ime)
        self.assertIsNone(supervisor.app)
        self.assertEqual(supervisor.phase, 'idle')

    def test_prepare_rpd_scale_writes_flat_libinput_and_upgrades_unmodified_v1(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            supervisor = self.supervisor()
            supervisor.env = {'XDG_CONFIG_HOME': td}
            rc = Path(td) / 'labwc/rc.xml'
            rc.parent.mkdir(parents=True, mode=0o700)
            rc.write_text(display._RPD_LABWC_TOUCH_CONFIG_V1, encoding='utf-8')
            supervisor._prepare_rpd_scale()
            text = rc.read_text(encoding='utf-8')
            self.assertIn('<accelProfile>flat</accelProfile>', text)
            self.assertIn('MixOS graphical keyboard', text)
            # Custom user edits are preserved.
            rc.write_text('<openbox_config><custom/></openbox_config>\n', encoding='utf-8')
            supervisor._prepare_rpd_scale()
            self.assertEqual(rc.read_text(encoding='utf-8'), '<openbox_config><custom/></openbox_config>\n')


if __name__ == '__main__':
    unittest.main()
