"""Goodix helper tests use a fake config/sysfs boundary; no root or device access."""
import io
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
import hybrid_touch as touch

TOUCH_NODE = touch.DT_ROOT + '/i2c@0/ft6236@5d'
OTHER_TOUCH_NODE = touch.DT_ROOT + '/i2c@0/ft6236@14'
V2_CONFIG = {'version': 2, 'touch_node': TOUCH_NODE, 'touch_address': '005d'}


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleep_calls = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleep_calls.append(seconds)
        self.now += seconds


class FakeTouchFS:
    def __init__(self):
        self.config = b'{"version":1,"touch_device":"13-005d"}'
        self.compat = b'goodix,gt911\x00'
        self.current_driver = None
        self.input = False
        self.writes = []
        self.bind_result = 'ready'
        self.unbind_result = 'gone'
        self.nodes = {'13-005d': TOUCH_NODE, '13-0014': OTHER_TOUCH_NODE}

    def read_config(self):
        return self.config

    def device_names(self):
        return list(self.nodes)

    def touch_node(self, device):
        return self.nodes[device]

    def compatible(self, device):
        self.assert_device(device)
        return self.compat

    def driver(self, device):
        self.assert_device(device)
        return self.current_driver

    def input_present(self, device):
        self.assert_device(device)
        return self.input

    def write_control(self, action, device):
        self.assert_device(device)
        self.writes.append((action, device))
        if action == 'bind' and self.bind_result == 'ready':
            self.current_driver = touch.DRIVER_PATH
            self.input = True
        if action == 'unbind' and self.unbind_result == 'gone':
            self.current_driver = None
            self.input = False

    def assert_device(self, device):
        if device not in self.nodes:
            raise AssertionError(device)


class TouchHelperTests(unittest.TestCase):
    def setUp(self):
        self.fs = FakeTouchFS()
        self.clock = Clock()

    def ensure(self, action, **kwargs):
        return touch.ensure_touch(action, fs=self.fs, clock=self.clock,
                                  sleep=self.clock.sleep, euid=0, timeout=0.16, **kwargs)

    def test_bind_triggers_only_fixed_driver_and_verifies_input(self):
        self.assertTrue(self.ensure('bind'))
        self.assertEqual(self.fs.writes, [('bind', '13-005d')])
        self.assertEqual(self.fs.current_driver, touch.DRIVER_PATH)
        self.assertTrue(self.fs.input)

    def test_bind_is_idempotent_only_when_driver_and_input_are_ready(self):
        self.fs.current_driver, self.fs.input = touch.DRIVER_PATH, True
        self.assertTrue(self.ensure('bind'))
        self.assertEqual(self.fs.writes, [])

    def test_bind_does_not_report_success_for_driver_without_input(self):
        self.fs.current_driver = touch.DRIVER_PATH
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('bind')
        self.assertEqual(self.fs.writes, [])

    def test_unbind_stops_fixed_driver_and_waits_for_input_to_disappear(self):
        self.fs.current_driver, self.fs.input = touch.DRIVER_PATH, True
        self.assertTrue(self.ensure('unbind'))
        self.assertEqual(self.fs.writes, [('unbind', '13-005d')])
        self.assertIsNone(self.fs.current_driver)
        self.assertFalse(self.fs.input)

    def test_unbind_without_driver_is_idempotent(self):
        self.assertTrue(self.ensure('unbind'))
        self.assertEqual(self.fs.writes, [])

    def test_unbind_without_driver_is_idempotent_even_with_stale_input_view(self):
        self.fs.input = True
        self.assertTrue(self.ensure('unbind'))
        self.assertEqual(self.fs.writes, [])

    def test_other_driver_is_rejected_without_writing_control_file(self):
        self.fs.current_driver = '/sys/bus/i2c/drivers/unreviewed'
        for action in ('bind', 'unbind'):
            with self.subTest(action=action), self.assertRaisesRegex(touch.TouchError, 'another driver'):
                self.ensure(action)
        self.assertEqual(self.fs.writes, [])

    def test_config_requires_exact_v1_and_reviewed_address(self):
        invalid = [
            b'[]',
            b'{"version":2,"touch_device":"13-005d"}',
            b'{"version":1,"touch_device":"13-005c"}',
            b'{"version":1,"touch_device":"/sys/devices/evil"}',
            b'{"version":1,"touch_device":"13-0014","extra":true}',
            b'{"version":1,"touch_device":"13-005d","touch_device":"13-0014"}',
            b'{"version":true,"touch_device":"13-005d"}',
        ]
        for data in invalid:
            with self.subTest(data=data):
                self.fs.config = data
                with self.assertRaises(touch.TouchError):
                    touch.load_config(self.fs)

    def test_0014_is_allowed_but_is_still_checked_as_goodix(self):
        self.fs.config = b'{"version":1,"touch_device":"13-0014"}'
        self.assertTrue(self.ensure('bind'))
        self.assertEqual(self.fs.writes, [('bind', '13-0014')])
        self.fs.compat = b'goodix,gt911\x00goodix,other\x00'
        self.fs.current_driver, self.fs.input = None, False
        self.fs.writes.clear()
        self.assertTrue(self.ensure('bind'))
        self.assertEqual(self.fs.writes, [('bind', '13-0014')])

    def test_compatible_must_include_exact_goodix_gt911_node(self):
        for value in (b'', b'goodix,gt9xx\x00', b'not-goodix,gt911\x00', b'goodix,gt911x\x00'):
            with self.subTest(value=value):
                self.fs.compat = value
                with self.assertRaisesRegex(touch.TouchError, 'compatible'):
                    self.ensure('bind')
                self.assertEqual(self.fs.writes, [])

    def test_root_and_action_are_fixed(self):
        with self.assertRaisesRegex(touch.TouchError, 'root'):
            touch.ensure_touch('bind', fs=self.fs, euid=1000)
        with self.assertRaisesRegex(touch.TouchError, 'only bind or unbind'):
            touch.ensure_touch('scan', fs=self.fs, euid=0)
        self.assertEqual(touch.main(['13-005d', 'bind'], fs=self.fs, euid=0), 2)
        self.assertEqual(self.fs.writes, [])

    def test_bind_timeout_is_bounded_and_does_not_fake_input(self):
        self.fs.bind_result = 'stuck'
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('bind')
        self.assertLessEqual(self.clock.now, 0.16 + 1e-9)
        self.assertEqual(self.fs.writes, [('bind', '13-005d')])
        self.assertEqual(self.fs.current_driver, None)
        self.assertFalse(self.fs.input)

    def test_unbind_timeout_keeps_failure_visible(self):
        self.fs.current_driver, self.fs.input = touch.DRIVER_PATH, True
        self.fs.unbind_result = 'stuck'
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('unbind')
        self.assertLessEqual(self.clock.now, 0.16 + 1e-9)
        self.assertEqual(self.fs.writes, [('unbind', '13-005d')])
        self.assertEqual(self.fs.current_driver, touch.DRIVER_PATH)
        self.assertTrue(self.fs.input)

    def test_default_poll_failure_leaves_grace_before_root_timeout(self):
        self.fs.current_driver = touch.DRIVER_PATH
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            touch.ensure_touch('bind', fs=self.fs, clock=self.clock,
                               sleep=self.clock.sleep, euid=0)
        self.assertAlmostEqual(self.clock.now, touch.VERIFY_TIMEOUT)
        self.assertLessEqual(touch.VERIFY_TIMEOUT, 1.5)
        self.assertEqual(self.fs.writes, [])

    def test_deadline_includes_configuration_and_rejects_late_ready_state(self):
        original = self.fs.read_config
        def slow_config():
            self.clock.now = 0.2
            return original()
        self.fs.read_config = slow_config
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('bind')
        self.assertEqual(self.fs.writes, [])
        self.fs.read_config = original
        self.clock.now = 0
        self.fs.current_driver = touch.DRIVER_PATH
        def late_input(device):
            self.clock.now = 0.2
            return True
        self.fs.input_present = late_input
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('bind')

    def test_slow_control_write_cannot_report_late_success(self):
        original = self.fs.write_control
        def slow_write(action, device):
            original(action, device)
            self.clock.now = 0.2
        self.fs.write_control = slow_write
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('bind')
        self.assertEqual(self.fs.writes, [('bind', '13-005d')])

    @unittest.skipUnless(sys.platform == 'linux', 'requires local GNU timeout, no device access')
    def test_real_root_budget_with_fake_hardware_fails_normally_not_by_signal(self):
        # No sudo, sysfs writes or root process: the Python-only euid seam and
        # in-memory hardware reproduce the old 2s/2s race under real timeout.
        script = ("import sys; sys.path.insert(0, %r); "
                  "from test_hybrid_touch import FakeTouchFS; import hybrid_touch as t; "
                  "fs=FakeTouchFS(); fs.current_driver=t.DRIVER_PATH; "
                  "raise SystemExit(t.main(['bind'], fs=fs, euid=0%s))")
        # Stage the unchanged helper and fixture on the native temporary filesystem,
        # like the installed target. Importing the test tree across WSL's Windows
        # mount can alone consume the entire 0.5s startup margin. Both the 1.5s
        # production deadline and the real 2s watchdog remain unchanged.
        with tempfile.TemporaryDirectory(prefix='mixos-touch-budget-') as directory:
            shutil.copyfile(touch.__file__, Path(directory) / 'hybrid_touch.py')
            shutil.copyfile(__file__, Path(directory) / 'test_hybrid_touch.py')
            for option, code in (('', 1), (', timeout=2.0', 124)):
                with self.subTest(option=option):
                    result = subprocess.run(
                        ['/usr/bin/timeout', '-s', 'TERM', '-k', '0.2s', '2s',
                         sys.executable, '-B', '-c', script % (directory, option)],
                        cwd=directory, capture_output=True, timeout=4)
                    self.assertEqual(result.returncode, code, result.stderr)
                    if code == 1:
                        self.assertIn(b'not verified before deadline', result.stderr)

    def test_driver_is_checked_again_during_polling(self):
        self.fs.bind_result = 'stuck'
        calls = {'n': 0}
        original = self.fs.driver

        def changing_driver(device):
            calls['n'] += 1
            if calls['n'] == 3:
                self.fs.current_driver = '/sys/bus/i2c/drivers/other'
            return original(device)

        self.fs.driver = changing_driver
        with self.assertRaisesRegex(touch.TouchError, 'another driver'):
            self.ensure('bind')

    def test_stalled_clock_has_a_fixed_polling_iteration_bound(self):
        self.fs.bind_result = 'stuck'
        sleep = Mock()
        with self.assertRaises(touch.TouchError):
            touch.ensure_touch('bind', fs=self.fs, euid=0, clock=lambda: 0,
                               sleep=sleep, timeout=0.1)
        self.assertLessEqual(sleep.call_count, 3)
        self.assertEqual(self.fs.writes, [('bind', '13-005d')])

    def test_io_failures_and_invalid_config_return_failure_exit_status(self):
        with patch.object(touch.sys, 'stderr', io.StringIO()):
            self.fs.write_control = Mock(side_effect=OSError('probe failed: I2C -6'))
            self.assertEqual(touch.main(['bind'], fs=self.fs, euid=0), 1)
            self.fs.read_config = Mock(side_effect=PermissionError('untrusted file'))
            self.assertEqual(touch.main(['bind'], fs=self.fs, euid=0), 1)
        for data in (b'\xff', b'{', b'{"version":1}'):
            self.fs.read_config = Mock(return_value=data)
            with self.assertRaises(touch.TouchError):
                touch.load_config(self.fs)

    def test_invalid_timeouts_fail_before_config_or_device_access(self):
        fs = Mock()
        for timeout in (0, -1, 11, float('inf'), float('nan')):
            with self.assertRaises(touch.TouchError):
                touch.ensure_touch('bind', fs=fs, euid=0, timeout=timeout)
        self.assertEqual(fs.mock_calls, [])

    def test_fixed_cli_has_no_shell_or_path_arguments(self):
        with patch.object(touch.sys, 'stderr', io.StringIO()):
            for args in ([], ['--help'], ['bind', '13-005d'], ['unbind', '/sys/x'],
                         ['bind;id'], ['bind', '--']):
                self.assertEqual(touch.main(args, fs=self.fs, euid=0), 2)
        self.assertEqual(self.fs.writes, [])
        self.assertEqual(touch.main(['bind'], fs=self.fs, euid=0,
                                    clock=self.clock, sleep=self.clock.sleep, timeout=0.16), 0)


class TouchIdentityTests(unittest.TestCase):
    def setUp(self):
        self.fs = FakeTouchFS()
        self.fs.config = json.dumps(V2_CONFIG).encode('utf-8')
        self.fs.nodes = {'15-0014': OTHER_TOUCH_NODE, '15-005d': TOUCH_NODE}
        self.clock = Clock()

    def ensure(self, action):
        return touch.ensure_touch(action, fs=self.fs, clock=self.clock,
                                  sleep=self.clock.sleep, euid=0, timeout=0.16)

    def test_v2_resolves_exact_node_and_address_after_bus_renumbering(self):
        for bus in ('15', '3', '128'):
            with self.subTest(bus=bus):
                self.fs.nodes = {bus + '-0014': OTHER_TOUCH_NODE, bus + '-005d': TOUCH_NODE}
                self.assertEqual(touch.resolve_touch_device(fs=self.fs), bus + '-005d')
        self.assertEqual(self.fs.writes, [])

    def test_bind_and_unbind_share_resolved_device_not_stale_bus_or_other_address(self):
        self.assertTrue(self.ensure('bind'))
        self.assertTrue(self.ensure('unbind'))
        self.assertEqual(self.fs.writes, [('bind', '15-005d'), ('unbind', '15-005d')])

    def test_resolver_reads_unbound_identity_without_root_driver_or_input_access(self):
        self.fs.driver = Mock(side_effect=AssertionError('driver state is irrelevant'))
        self.fs.input_present = Mock(side_effect=AssertionError('no input access'))
        self.fs.write_control = Mock(side_effect=AssertionError('no control writes'))
        with patch.object(touch, 'HardwareFS', return_value=self.fs):
            self.assertEqual(touch.resolve_touch_device(), '15-005d')
        self.fs.driver.assert_not_called()
        self.fs.input_present.assert_not_called()
        self.fs.write_control.assert_not_called()

    def test_v1_remains_pinned_without_any_node_enumeration(self):
        self.fs.config = b'{"version":1,"touch_device":"13-005d"}'
        self.fs.nodes['13-005d'] = TOUCH_NODE
        self.fs.device_names = Mock(side_effect=AssertionError('v1 must not enumerate'))
        self.fs.touch_node = Mock(side_effect=AssertionError('v1 must not infer a node'))
        self.assertEqual(touch.resolve_touch_device(fs=self.fs), '13-005d')
        self.fs.device_names.assert_not_called()
        self.fs.touch_node.assert_not_called()

    def test_matching_node_at_wrong_address_is_not_a_fallback(self):
        self.fs.nodes = {'15-0014': TOUCH_NODE}
        with self.assertRaisesRegex(touch.TouchError, 'no matching'):
            self.ensure('bind')
        self.assertEqual(self.fs.writes, [])

    def test_only_goodix_at_wrong_node_is_not_a_fallback(self):
        for nodes in ({}, {'15-005d': OTHER_TOUCH_NODE},
                      {'15-005d': TOUCH_NODE + '-other'}, {'15-005d': TOUCH_NODE + '/child'}):
            with self.subTest(nodes=nodes):
                self.fs.nodes = nodes
                for action in ('bind', 'unbind'):
                    with self.assertRaisesRegex(touch.TouchError, 'no matching'):
                        self.ensure(action)
        self.assertEqual(self.fs.writes, [])

    def test_matching_node_is_selected_instead_of_first_compatible_device(self):
        self.fs.nodes = {'1-005d': OTHER_TOUCH_NODE, '15-005d': TOUCH_NODE,
                         '16-005d': touch.DT_ROOT + '/i2c@1/ft6236@5d'}
        self.assertEqual(touch.resolve_touch_device(fs=self.fs), '15-005d')

    def test_ambiguous_identity_rejects_both_actions_before_any_driver_access(self):
        self.fs.nodes['16-005d'] = TOUCH_NODE
        self.fs.compatible = Mock(side_effect=AssertionError('do not rank ambiguous devices'))
        self.fs.driver = Mock(side_effect=AssertionError('no driver access'))
        for action in ('bind', 'unbind'):
            with self.subTest(action=action), self.assertRaisesRegex(touch.TouchError, 'ambiguous'):
                self.ensure(action)
        self.fs.compatible.assert_not_called()
        self.fs.driver.assert_not_called()
        self.assertEqual(self.fs.writes, [])

    def test_missing_of_node_does_not_match(self):
        self.fs.nodes['14-005d'] = None
        original = self.fs.touch_node
        def missing_node(device):
            if device == '14-005d':
                raise FileNotFoundError('no of_node')
            return original(device)
        self.fs.touch_node = missing_node
        self.assertEqual(touch.resolve_touch_device(fs=self.fs), '15-005d')
        del self.fs.nodes['15-005d']
        with self.assertRaisesRegex(touch.TouchError, 'no matching'):
            touch.resolve_touch_device(fs=self.fs)

    def test_metadata_errors_are_not_silently_ignored(self):
        for error in (PermissionError('denied'), OSError('metadata unavailable'),
                      touch.TouchError('redirected identity')):
            with self.subTest(error=error):
                self.fs.touch_node = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    self.ensure('bind')
        self.assertEqual(self.fs.writes, [])

    def test_v2_still_requires_exact_gt911_compatibility(self):
        for compatible in (b'', b'goodix,gt911x\x00', b'goodix,gt9271\x00'):
            with self.subTest(compatible=compatible):
                self.fs.compat = compatible
                with self.assertRaisesRegex(touch.TouchError, 'compatible'):
                    touch.resolve_touch_device(fs=self.fs)
                with self.assertRaisesRegex(touch.TouchError, 'compatible'):
                    self.ensure('bind')
        self.assertEqual(self.fs.writes, [])

    def test_explicit_0014_node_and_address_are_supported(self):
        self.fs.config = json.dumps(dict(V2_CONFIG, touch_node=OTHER_TOUCH_NODE,
                                         touch_address='0014')).encode('utf-8')
        self.assertEqual(touch.resolve_touch_device(fs=self.fs), '15-0014')
        self.assertTrue(self.ensure('bind'))
        self.assertEqual(self.fs.writes, [('bind', '15-0014')])

    def test_v2_rejects_invalid_schema_paths_and_address_before_enumeration(self):
        invalid = [
            {'version': 2, 'touch_node': TOUCH_NODE},
            {'version': 2, 'touch_address': '005d'},
            dict(V2_CONFIG, touch_device='15-005d'),
            dict(V2_CONFIG, extra=True),
            dict(V2_CONFIG, version=2.0),
            dict(V2_CONFIG, version=True),
            dict(V2_CONFIG, version=3),
        ]
        for value in ('5d', '005D', '0x5d', '0015', '15-005d', 93, None, ['005d']):
            invalid.append(dict(V2_CONFIG, touch_address=value))
        for value in (None, 1, [], '', 'i2c@0/ft6236@5d', '/i2c@0/ft6236@5d',
                      '/proc/device-tree/i2c@0/ft6236@5d', touch.DT_ROOT,
                      touch.DT_ROOT + '-other/i2c@0/ft6236@5d',
                      TOUCH_NODE + '/', TOUCH_NODE + '/.', TOUCH_NODE + '/../ft6236@5d',
                      touch.DT_ROOT + '//i2c@0/ft6236@5d', TOUCH_NODE + '\x00',
                      TOUCH_NODE + '\n', TOUCH_NODE + '\\child', TOUCH_NODE + ' '):
            invalid.append(dict(V2_CONFIG, touch_node=value))
        self.fs.device_names = Mock(side_effect=AssertionError('invalid config must fail first'))
        for config in invalid:
            with self.subTest(config=config):
                self.fs.config = json.dumps(config).encode('utf-8')
                with self.assertRaises(touch.TouchError):
                    touch.resolve_touch_device(fs=self.fs)
        self.fs.config = ('{"version":2,"touch_node":%s,"touch_address":"005d",'
                          '"touch_address":"0014"}' % json.dumps(TOUCH_NODE)).encode('utf-8')
        with self.assertRaisesRegex(touch.TouchError, 'duplicate'):
            touch.resolve_touch_device(fs=self.fs)
        self.fs.device_names.assert_not_called()
        self.assertEqual(self.fs.writes, [])

    def test_resolution_is_included_in_control_deadline(self):
        original = self.fs.touch_node
        def slow_node(device):
            self.clock.now = 0.2
            return original(device)
        self.fs.touch_node = slow_node
        with self.assertRaisesRegex(touch.TouchError, 'not verified'):
            self.ensure('bind')
        self.assertEqual(self.fs.writes, [])


class FakeOS:
    """Minimal Linux metadata API: never invokes host open/stat or device I/O."""
    O_RDONLY, O_WRONLY = 0, 1
    O_DIRECTORY, O_NOFOLLOW, O_CLOEXEC, O_NONBLOCK = 2, 4, 8, 16

    def __init__(self):
        self.files, self.links, self.handles, self.offsets = {}, {}, {}, {}
        self.opens, self.writes, self.closed = [], [], []
        self.path = SimpleNamespace(realpath=self.realpath, isdir=self.isdir)
        self.add('/', mode=stat.S_IFDIR | 0o755)
        self.add('/etc', mode=stat.S_IFDIR | 0o755)
        self.add('/etc/mixos', mode=stat.S_IFDIR | 0o755)
        self.add(touch.CONFIG_PATH, b'{"version":1,"touch_device":"13-005d"}')
        self.add(touch.DEVICE_ROOT, mode=stat.S_IFDIR | 0o755)
        self.device = self.add_device('13-005d', TOUCH_NODE)

    def add_device(self, name, node):
        device = '/sys/devices/platform/soc/i2c-%s/%s' % (name.split('-')[0], name)
        self.add(device, mode=stat.S_IFDIR | 0o755)
        self.links[touch.DEVICE_ROOT + '/' + name] = device
        self.links[device + '/of_node'] = node
        self.add(node, mode=stat.S_IFDIR | 0o755)
        self.add(node + '/compatible', b'goodix,gt911\x00')
        return device

    def add(self, path, data=b'', mode=stat.S_IFREG | 0o644, uid=0, rdev=0):
        self.files[path] = SimpleNamespace(st_mode=mode, st_uid=uid, st_rdev=rdev, data=data)

    def ready(self):
        self.links[self.device + '/driver'] = touch.DRIVER_PATH
        root = self.device + '/input'
        self.add(root, mode=stat.S_IFDIR | 0o755)
        self.add(root + '/input8', mode=stat.S_IFDIR | 0o755)
        self.add(root + '/input8/name', touch.INPUT_NAME + b'\n')
        self.add(root + '/input8/event3', mode=stat.S_IFDIR | 0o755)
        self.add(root + '/input8/event3/dev', b'13:67\n')
        self.links['/sys/class/input/event3'] = root + '/input8/event3'
        self.add('/dev/input/event3', mode=stat.S_IFCHR | 0o600, rdev=(13, 67))

    def realpath(self, path):
        for _ in range(20):
            previous = path
            for source in sorted(self.links, key=len, reverse=True):
                if path == source or path.startswith(source + '/'):
                    path = self.links[source] + path[len(source):]
                    break
            if path == previous:
                return path
        raise OSError('symlink loop')

    def isdir(self, path):
        info = self.files.get(self.realpath(path))
        return bool(info and stat.S_ISDIR(info.st_mode))

    def open(self, path, flags, *, dir_fd=None):
        if dir_fd is not None:
            path = self.handles[dir_fd].rstrip('/') + '/' + path
        self.opens.append((path, flags))
        if flags & self.O_NOFOLLOW and path in self.links:
            raise OSError('symlink refused')
        if path not in self.files:
            raise FileNotFoundError(path)
        if flags & self.O_DIRECTORY and not stat.S_ISDIR(self.files[path].st_mode):
            raise OSError('expected directory')
        handle = len(self.opens) + 10
        self.handles[handle], self.offsets[handle] = path, 0
        return handle

    def fstat(self, handle):
        return self.files[self.handles[handle]]

    def read(self, handle, size):
        offset = self.offsets[handle]
        data = self.files[self.handles[handle]].data[offset:offset + size]
        self.offsets[handle] += len(data)
        return data

    def close(self, handle):
        self.closed.append(handle)

    def lstat(self, path):
        if path in self.links:
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def listdir(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        prefix = path + '/'
        return sorted({item[len(prefix):].split('/')[0] for item in (*self.files, *self.links)
                       if item.startswith(prefix)})

    def write(self, handle, data):
        self.writes.append((self.handles[handle], data))
        return len(data)

    def major(self, value):
        return value[0]

    def minor(self, value):
        return value[1]


class HardwareFilesystemTests(unittest.TestCase):
    def setUp(self):
        self.os = FakeOS()
        self.fs = touch.HardwareFS(os_api=self.os)

    def test_v2_real_sysfs_boundary_resolves_new_bus_without_device_io(self):
        self.os.files[touch.CONFIG_PATH].data = json.dumps(V2_CONFIG).encode('utf-8')
        del self.os.links[touch.DEVICE_ROOT + '/13-005d']
        self.os.add_device('15-0014', OTHER_TOUCH_NODE)
        self.os.device = self.os.add_device('15-005d', TOUCH_NODE)
        # Unbound devices are resolvable: no driver link or input node is needed.
        self.assertEqual(touch.resolve_touch_device(fs=self.fs), '15-005d')
        self.os.ready()
        self.os.files[self.os.device + '/input/input8/name'].data = (
            b'15-005d Goodix Capacitive TouchScreen\n')
        self.assertTrue(touch.ensure_touch('bind', fs=self.fs, euid=0))
        self.assertEqual(self.os.writes, [])
        self.assertTrue(all(path in ('/', '/etc', '/etc/mixos', touch.CONFIG_PATH) or
                            path.startswith((touch.DT_ROOT + '/', self.os.device + '/input/'))
                            for path, _ in self.os.opens))
        self.assertFalse(any(path.startswith('/dev/') for path, _ in self.os.opens))

    def test_stale_v1_bus_is_rejected_without_fallback_to_existing_goodix(self):
        del self.os.links[touch.DEVICE_ROOT + '/13-005d']
        self.os.add_device('15-005d', TOUCH_NODE)
        for action in ('bind', 'unbind'):
            with self.subTest(action=action), self.assertRaises(touch.TouchError):
                touch.ensure_touch(action, fs=self.fs, euid=0)
        self.assertEqual(self.os.writes, [])

    def test_v2_actual_kernel_mapping_ambiguity_is_rejected(self):
        self.os.files[touch.CONFIG_PATH].data = json.dumps(V2_CONFIG).encode('utf-8')
        self.os.add_device('15-005d', TOUCH_NODE)
        with self.assertRaisesRegex(touch.TouchError, 'ambiguous'):
            touch.resolve_touch_device(fs=self.fs)
        self.assertEqual(self.os.writes, [])

    def test_device_enumeration_filters_names_and_limits_kernel_entries(self):
        self.os.add(touch.DEVICE_ROOT + '/i2c-13', mode=stat.S_IFDIR | 0o755)
        self.os.add(touch.DEVICE_ROOT + '/13-0038', mode=stat.S_IFDIR | 0o755)
        self.assertEqual(self.fs.device_names(), ['13-005d'])
        self.os.listdir = Mock(return_value=['i2c-13'] * 4097)
        with self.assertRaisesRegex(touch.TouchError, 'too many'):
            self.fs.device_names()

    def test_touch_node_requires_canonical_existing_kernel_tree_target(self):
        self.assertEqual(self.fs.touch_node('13-005d'), TOUCH_NODE)
        link = self.os.device + '/of_node'
        for node in ('/tmp/fake-dt', touch.DT_ROOT + '-other/touch@5d', touch.DT_ROOT):
            with self.subTest(node=node):
                self.os.add(node, mode=stat.S_IFDIR | 0o755)
                self.os.links[link] = node
                with self.assertRaises(touch.TouchError):
                    self.fs.touch_node('13-005d')
        self.os.links[link] = touch.DT_ROOT + '/missing'
        with self.assertRaises(touch.TouchError):
            self.fs.touch_node('13-005d')
        del self.os.links[link]
        self.os.add(link, mode=stat.S_IFDIR | 0o755)
        with self.assertRaisesRegex(touch.TouchError, 'non-symlink'):
            self.fs.touch_node('13-005d')

    def test_v2_rejects_device_or_tree_redirection_before_control_write(self):
        self.os.files[touch.CONFIG_PATH].data = json.dumps(V2_CONFIG).encode('utf-8')
        for link, destination in (
                (touch.DEVICE_ROOT + '/13-005d', '/tmp/13-005d'),
                (self.os.device + '/of_node', '/tmp/forged-node')):
            with self.subTest(link=link):
                original = self.os.links[link]
                self.os.links[link] = destination
                self.os.add(destination, mode=stat.S_IFDIR | 0o755)
                with self.assertRaises(touch.TouchError):
                    touch.ensure_touch('bind', fs=self.fs, euid=0)
                self.os.links[link] = original
        self.assertEqual(self.os.writes, [])

    def test_config_checks_pinned_root_owned_parents_and_file(self):
        self.assertEqual(touch.load_config(self.fs), '13-005d')
        self.assertEqual([path for path, _ in self.os.opens],
                         ['/', '/etc', '/etc/mixos', touch.CONFIG_PATH])
        self.assertTrue(all(flags & self.os.O_NOFOLLOW for _, flags in self.os.opens))
        self.assertEqual(len(self.os.closed), 4)

    def test_config_rejects_symlinks_at_every_component(self):
        for path in ('/', '/etc', '/etc/mixos', touch.CONFIG_PATH):
            with self.subTest(path=path):
                os_api = FakeOS()
                os_api.links[path] = '/untrusted'
                with self.assertRaises(OSError):
                    touch.HardwareFS(os_api=os_api).read_config()

    def test_config_rejects_nonroot_owner_or_nonroot_write_permission(self):
        for path in ('/', '/etc', '/etc/mixos', touch.CONFIG_PATH):
            for attribute, value in (('st_uid', 1000), ('st_mode', 0o777 | stat.S_IFDIR)):
                with self.subTest(path=path, attribute=attribute):
                    os_api = FakeOS()
                    setattr(os_api.files[path], attribute, value)
                    with self.assertRaises(touch.TouchError):
                        touch.HardwareFS(os_api=os_api).read_config()
        for mode in (stat.S_IFREG | 0o664, stat.S_IFREG | 0o646, stat.S_IFIFO | 0o600):
            self.os.files[touch.CONFIG_PATH].st_mode = mode
            with self.assertRaises(touch.TouchError):
                self.fs.read_config()

    def test_config_and_metadata_are_size_bounded(self):
        self.os.files[touch.CONFIG_PATH].data = b' ' * 4097
        with self.assertRaisesRegex(touch.TouchError, 'oversized'):
            self.fs.read_config()

    def test_device_and_device_tree_kernel_symlinks_are_allowed(self):
        self.assertEqual(self.fs.compatible('13-005d'), b'goodix,gt911\x00')
        self.assertIsNone(self.fs.driver('13-005d'))
        self.os.ready()
        self.assertEqual(self.fs.driver('13-005d'), touch.DRIVER_PATH)
        self.assertTrue(self.fs.input_present('13-005d'))
        self.assertFalse(any(path.startswith('/dev/') for path, _ in self.os.opens))

    def test_real_618_kernel_device_prefixed_name_is_verified_without_io(self):
        self.os.ready()
        path = self.os.device + '/input/input8/name'
        self.os.files[path].data = b'13-005d Goodix Capacitive TouchScreen\n'
        self.assertTrue(self.fs.input_present('13-005d'))
        self.assertTrue(touch.ensure_touch('bind', fs=self.fs, euid=0))
        self.assertEqual(self.os.writes, [])
        self.assertFalse(any(path.startswith('/dev/') for path, _ in self.os.opens))
        # The label is just one check, not a substitute for the same-device
        # sysfs identity and real evdev character node with the exact dev_t.
        self.os.files['/dev/input/event3'].st_rdev = (13, 99)
        self.assertFalse(self.fs.input_present('13-005d'))
        self.os.files['/dev/input/event3'].st_rdev = (13, 67)
        self.os.links['/sys/class/input/event3'] = '/sys/devices/unrelated/event3'
        self.assertFalse(self.fs.input_present('13-005d'))

    def test_prefix_is_exactly_the_reviewed_device_never_a_substring(self):
        self.os.ready()
        path = self.os.device + '/input/input8/name'
        for name in (b'14-005d ', b'13-0014 ', b'evil ', b'13-005d  ', b'013-005d '):
            with self.subTest(name=name):
                self.os.files[path].data = name + touch.INPUT_NAME + b'\n'
                self.assertFalse(self.fs.input_present('13-005d'))
        self.os.files[path].data = b'13-005d ' + touch.INPUT_NAME + b' other\n'
        self.assertFalse(self.fs.input_present('13-005d'))

    def test_escaping_sysfs_device_or_device_tree_is_rejected(self):
        self.os.links[touch.DEVICE_ROOT + '/13-005d'] = '/tmp/13-005d'
        self.os.add('/tmp/13-005d', mode=stat.S_IFDIR | 0o755)
        with self.assertRaises(touch.TouchError):
            self.fs.compatible('13-005d')
        self.os.links[touch.DEVICE_ROOT + '/13-005d'] = self.os.device
        self.os.links[self.os.device + '/of_node'] = '/tmp/fake-dt'
        with self.assertRaises(touch.TouchError):
            self.fs.compatible('13-005d')

    def test_correct_driver_without_actual_input_is_not_ready(self):
        self.os.links[self.os.device + '/driver'] = touch.DRIVER_PATH
        self.assertFalse(self.fs.input_present('13-005d'))
        self.os.ready()
        del self.os.files['/dev/input/event3']
        self.assertFalse(self.fs.input_present('13-005d'))

    def test_unrelated_input_wrong_name_or_event_number_is_rejected(self):
        self.os.ready()
        name_path = self.os.device + '/input/input8/name'
        self.os.files[name_path].data = b'Some Other Touchscreen\n'
        self.assertFalse(self.fs.input_present('13-005d'))
        self.os.files[name_path].data = touch.INPUT_NAME + b'\n'
        self.os.files['/dev/input/event3'].st_rdev = (13, 999)
        self.assertFalse(self.fs.input_present('13-005d'))
        self.os.files['/dev/input/event3'].st_rdev = (13, 67)
        self.os.links['/sys/class/input/event3'] = '/sys/devices/unrelated/input8/event3'
        self.assertFalse(self.fs.input_present('13-005d'))

    def test_redirected_input_attributes_or_dev_nodes_are_rejected(self):
        self.os.ready()
        event_path = self.os.device + '/input/input8/event3'
        self.os.links[event_path] = '/sys/devices/other/event3'
        with self.assertRaises(touch.TouchError):
            self.fs.input_present('13-005d')
        self.os.links.pop(event_path)
        self.os.links['/dev/input/event3'] = '/dev/input/event9'
        self.assertFalse(self.fs.input_present('13-005d'))

    def test_only_fixed_control_file_and_configured_address_are_written(self):
        for action in ('bind', 'unbind'):
            self.os.add(touch.DRIVER_PATH + '/' + action)
            self.fs.write_control(action, '13-005d')
        self.assertEqual(self.os.writes,
                         [(touch.DRIVER_PATH + '/bind', b'13-005d'),
                          (touch.DRIVER_PATH + '/unbind', b'13-005d')])
        self.assertTrue(all(flags & self.os.O_NOFOLLOW for _, flags in self.os.opens))
        for action, device in (('drivers_probe', '13-005d'), ('bind', '../evil'), ('unbind', '13-0042')):
            with self.assertRaises(touch.TouchError):
                self.fs.write_control(action, device)

    def test_short_control_write_and_sysfs_permission_error_fail_closed(self):
        self.os.add(touch.DRIVER_PATH + '/bind')
        self.os.write = Mock(return_value=1)
        with self.assertRaisesRegex(touch.TouchError, 'short'):
            self.fs.write_control('bind', '13-005d')
        self.os.write = Mock(side_effect=PermissionError('read-only sysfs'))
        with self.assertRaises(PermissionError):
            self.fs.write_control('bind', '13-005d')


if __name__ == '__main__':
    unittest.main()
