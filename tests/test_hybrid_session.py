"""Host-only cgroup tests: in-memory cgroups and mocked syscalls, no devices."""
from contextlib import ExitStack
import io
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
import hybrid_child
import hybrid_session as session


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration


class Node:
    def __init__(self, inode, uid=1000):
        self.st_dev, self.st_ino = 29, inode
        self.st_mode, self.st_uid = stat.S_IFDIR | 0o700, uid
        self.children, self.members = {}, set()
        self.domain = 'domain'
        self.events = None
        self.symlink = False
        self.removed = False
        self.frozen = False

    def freeze(self, value):
        self.frozen = value
        for child in self.children.values():
            child.freeze(value)

    def populated(self):
        return bool(self.members or any(node.populated() for node in self.children.values()))

    def kill(self):
        self.members.clear()
        for child in self.children.values():
            child.kill()


class FakeFS:
    uid = 1000

    def __init__(self):
        self.membership = '/system.slice/mixosd.service'
        self.root_path = session.CGROUP_MOUNT + self.membership
        self.mountinfo = '1 0 0:29 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n'
        self.root = Node(1)
        self.root.members.add('daemon')
        self.ops, self.denied = [], set()
        self.counter = 1
        self.kill_clears = True
        self.freeze_completes = True

    def read_system(self, path):
        self.ops.append(('system', path))
        return '0::' + self.membership + '\n' if path.endswith('/cgroup') else self.mountinfo

    def open_dir(self, path):
        self.ops.append(('open', path))
        if path != self.root_path or self.root.symlink:
            raise OSError('invalid/symlink root')
        return self.root

    def open_child(self, fd, name):
        node = fd.children[name]
        if node.symlink:
            raise OSError('symlink child')
        return node

    def info(self, fd):
        return fd

    def close(self, fd):
        self.ops.append(('close', fd.st_ino))

    def read(self, fd, name):
        if fd.removed:
            raise OSError('removed cgroup')
        if name == 'cgroup.type':
            return fd.domain + '\n'
        if name == 'cgroup.controllers':
            return 'cpu memory pids\n'
        if name == 'cgroup.events':
            return fd.events if fd.events is not None else 'populated %d\nfrozen %d\n' % (fd.populated(), fd.frozen)
        raise AssertionError(name)

    def writable(self, fd, name):
        if name in self.denied:
            raise PermissionError(name)

    def write(self, fd, name, text):
        if fd.removed:
            raise OSError('removed cgroup')
        self.ops.append(('write', fd.st_ino, name, text))
        self.writable(fd, name)
        if name == 'cgroup.kill':
            assert fd is not self.root
            assert text == '1'
            if self.kill_clears:
                fd.kill()
        elif name == 'cgroup.freeze':
            assert fd is not self.root
            assert text in ('0', '1')
            if self.freeze_completes:
                fd.freeze(text == '1')
        elif name == 'cgroup.procs':
            assert text.isdigit()
            fd.members.add('calling-wrapper')
        else:
            raise AssertionError(name)

    def mkdir(self, fd, name):
        if name in fd.children:
            raise FileExistsError(name)
        self.counter += 1
        fd.children[name] = Node(self.counter)
        self.ops.append(('mkdir', fd.st_ino, name))

    def rmdir(self, fd, name):
        node = fd.children[name]
        if node.populated() or node.children:
            raise OSError('not empty')
        self.ops.append(('rmdir', node.st_ino))
        node.removed = True
        del fd.children[name]

    def directories(self, fd):
        if any(node.symlink for node in fd.children.values()):
            raise OSError('symlink in subtree')
        return list(fd.children)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.fs, self.clock = FakeFS(), Clock()

    def make(self, **kwargs):
        return session.CgroupSession(enabled=True, fs=self.fs, clock=self.clock,
                                     sleep=self.clock.sleep, timeout=0.12, **kwargs)

    def test_default_disabled_does_no_io_and_does_not_rewrite_argv(self):
        fs = Mock()
        obj = session.CgroupSession(fs=fs).start()
        original = ['/usr/bin/weston', '--backend=drm']
        self.assertEqual(obj.wrap_argv(original), original)
        self.assertTrue(obj.stop())
        self.assertEqual(fs.mock_calls, [])

    def test_opt_in_wraps_every_process_and_retains_local_command(self):
        obj = self.make(child_script='/opt/mixos/linux/hybrid_child.py').start()
        self.assertEqual(self.fs.root.members, {'daemon'})
        for argv in (['/usr/bin/weston'], ['/usr/bin/weston-terminal', 'literal;not-a-shell'],
                     ['/usr/bin/python3', '-I', '/opt/mixos/linux/hybrid_probe.py']):
            wrapped = obj.wrap_argv(argv)
            self.assertEqual(wrapped[:3], ['/usr/bin/python3', '-I', '/opt/mixos/linux/hybrid_child.py'])
            self.assertEqual(wrapped[3:7], ['--delegate', self.fs.root_path, '--session', obj.name])
            self.assertEqual(wrapped[9:], ['--', *argv])
            self.assertNotIn('shell', wrapped)
        self.assertFalse(any(op[0] == 'write' for op in self.fs.ops))
        self.assertTrue(obj.stop())

    def test_kill_covers_descendants_independent_of_process_groups(self):
        obj, other = self.make().start(), self.make().start()
        owned = self.fs.root.children[obj.name]
        owned.members.update({'weston', 'terminal', 'setsid-shell'})
        self.fs.mkdir(owned, 'nested')
        owned.children['nested'].members.add('setsid-grandchild')
        self.fs.root.children[other.name].members.add('other-session')
        self.assertTrue(obj.stop())
        self.assertEqual(self.fs.root.members, {'daemon'})
        self.assertEqual(self.fs.root.children[other.name].members, {'other-session'})
        self.assertNotIn(obj.name, self.fs.root.children)
        self.assertEqual([op for op in self.fs.ops if op[0] == 'write'],
                         [('write', owned.st_ino, 'cgroup.kill', '1')])
        self.assertTrue(obj.stop())
        self.assertTrue(other.stop())

    def test_populated_timeout_is_bounded_and_retryable(self):
        obj = self.make().start()
        self.fs.root.children[obj.name].members.add('stuck')
        self.fs.kill_clears = False
        self.assertFalse(obj.stop())
        self.assertIn('remains populated', obj.last_error)
        self.assertLessEqual(self.clock.now, 0.12 + 1e-9)
        self.assertIn(obj.name, self.fs.root.children)
        with self.assertRaises(session.SessionError):
            obj.wrap_argv(['/usr/bin/weston'])
        self.fs.kill_clears = True
        self.assertTrue(obj.stop())
        self.assertIsNone(obj.last_error)

    def test_nonadvancing_clock_cannot_loop_forever(self):
        obj = self.make().start()
        obj.clock, obj.sleep = lambda: 0, Mock()
        self.fs.root.children[obj.name].members.add('stuck')
        self.fs.kill_clears = False
        self.assertFalse(obj.stop())
        self.assertLessEqual(obj.sleep.call_count, 7)

    def test_malformed_events_never_count_as_empty(self):
        for events in ('', 'populated 2\n', 'populated 0\npopulated 1\n'):
            with self.subTest(events=events):
                obj = self.make().start()
                self.fs.root.children[obj.name].events = events
                self.assertFalse(obj.stop())
                self.assertIn(obj.name, self.fs.root.children)

    def test_missing_cgroup_kill_permissions_fail_before_spawn(self):
        self.fs.denied.add('cgroup.kill')
        obj = self.make()
        with self.assertRaises(session.SessionError):
            obj.start()
        self.assertEqual(self.fs.root.children, {})
        self.assertFalse(any(op[0] == 'write' for op in self.fs.ops))
        with self.assertRaises(session.SessionError):
            obj.wrap_argv(['/usr/bin/weston'])

    def test_root_service_parent_sibling_and_arbitrary_roots_rejected(self):
        for root in (session.CGROUP_MOUNT, '/tmp/cgroup', self.fs.root_path + '/..',
                     session.CGROUP_MOUNT + '/system.slice',
                     session.CGROUP_MOUNT + '/system.slice/other.service'):
            with self.subTest(root=root), self.assertRaises(session.SessionError):
                self.make(delegate_root=root).start()
        self.assertEqual(self.fs.root.children, {})

    def test_unsupported_membership_mount_owner_type_and_symlink_fail_closed(self):
        changes = [('membership', '/'), ('membership', '/user.slice'),
                   ('membership', '/system.slice/../evil.service'),
                   ('membership', '/system.slice/mixosd.service/child'),
                   ('mountinfo', '1 0 0:29 / /sys/fs/cgroup rw - cgroup cgroup rw\n'),
                   ('mountinfo', '1 0 0:29 /hidden /sys/fs/cgroup rw - cgroup2 cgroup rw\n'),
                   ('uid', 0)]
        for key, value in changes:
            with self.subTest(key=key, value=value):
                self.fs = FakeFS()
                setattr(self.fs, key, value)
                with self.assertRaises(session.SessionError):
                    self.make().start()
        for key, value in [('st_uid', 0), ('st_mode', stat.S_IFDIR | 0o777),
                           ('domain', 'threaded'), ('symlink', True)]:
            with self.subTest(key=key):
                self.fs = FakeFS()
                setattr(self.fs.root, key, value)
                with self.assertRaises(session.SessionError):
                    self.make().start()

    def test_nested_mount_in_service_refused(self):
        self.fs.mountinfo += '2 1 0:30 / /sys/fs/cgroup/system.slice/mixosd.service/sub rw - tmpfs tmpfs rw\n'
        with self.assertRaises(session.SessionError):
            self.make().start()

    def test_replaced_or_symlinked_session_is_never_killed(self):
        for symlink in (False, True):
            obj = self.make().start()
            substitute = Node(999)
            substitute.symlink = symlink
            self.fs.root.children[obj.name] = substitute
            with self.assertRaises((session.SessionError, OSError)):
                obj.wrap_argv(['/usr/bin/weston'])
            self.assertFalse(obj.stop())
            self.assertFalse(any(op[0] == 'write' for op in self.fs.ops))

    def test_late_join_race_fails_until_group_can_be_removed(self):
        obj = self.make().start()
        original = self.fs.rmdir

        def raced_remove(fd, name):
            self.fs.root.children[obj.name].members.add('late-wrapper')
            original(fd, name)

        self.fs.rmdir = raced_remove
        self.assertFalse(obj.stop())
        self.fs.rmdir = original
        self.assertTrue(obj.stop())

    def test_existing_session_name_is_never_adopted_or_removed(self):
        token = 'a' * 32
        name = 'mixos-graph-' + token
        self.fs.mkdir(self.fs.root, name)
        existing = self.fs.root.children[name]
        existing.members.add('prior-session')
        with patch.object(session.uuid, 'uuid4', return_value=SimpleNamespace(hex=token)):
            with self.assertRaises(session.SessionError):
                self.make().start()
        self.assertIs(self.fs.root.children[name], existing)
        self.assertEqual(existing.members, {'prior-session'})
        self.assertFalse(any(op[0] == 'write' for op in self.fs.ops))

    def test_denied_kill_is_not_success_and_never_falls_back_to_other_targets(self):
        obj = self.make().start()
        self.fs.denied.add('cgroup.kill')
        self.assertFalse(obj.stop())
        self.assertIn(obj.name, self.fs.root.children)
        self.assertEqual(self.fs.root.members, {'daemon'})
        self.assertIn('cgroup.kill', obj.last_error)

    def test_denied_child_join_never_executes_command(self):
        obj = self.make().start()
        self.fs.denied.add('cgroup.procs')
        execute = Mock()
        with self.assertRaises(PermissionError):
            session.enter_and_exec(obj.root, obj.name, '%d:%d' % obj._identity,
                                   ['/bin/true'], fs=self.fs, execv=execute)
        execute.assert_not_called()

    def test_cleanup_descendant_count_is_bounded(self):
        obj = self.make().start()
        for i in range(session.MAX_REMOVE + 1):
            self.fs.mkdir(self.fs.root.children[obj.name], 'nested-%d' % i)
        self.assertFalse(obj.stop())
        self.assertIn('bounded', obj.last_error)
        self.assertIn(obj.name, self.fs.root.children)
        self.assertTrue(obj.stop())

    def test_start_and_argv_contract(self):
        obj = self.make()
        with self.assertRaises(session.SessionError):
            obj.wrap_argv(['/usr/bin/weston'])
        obj.start()
        with self.assertRaises(session.SessionError):
            obj.start()
        for argv in ('/bin/sh -c x', [], ['weston'], ['/bin/a', None], ['/bin/a\x00']):
            with self.subTest(argv=argv), self.assertRaises(session.SessionError):
                obj.wrap_argv(argv)
        for timeout in (0, -1, float('inf'), float('nan'), 31):
            with self.assertRaises(ValueError):
                session.CgroupSession(timeout=timeout)
        with self.assertRaises(ValueError):
            session.CgroupSession(enabled='yes')

    def test_child_joins_self_before_exec_without_subprocess_or_env_changes(self):
        obj = self.make().start()
        argv = obj.wrap_argv(['/usr/bin/weston', '--socket=wayland-0'])
        executed = []

        def execv(executable, command):
            executed.append((executable, command))
            writes = [op for op in self.fs.ops if op[0] == 'write']
            self.assertEqual(writes, [('write', obj._identity[1], 'cgroup.procs', str(session.os.getpid()))])

        with patch.object(session.os, 'execv', side_effect=execv) as call:
            session.enter_and_exec(argv[4], argv[6], argv[8], argv[10:], fs=self.fs)
        call.assert_called_once_with('/usr/bin/weston', ['/usr/bin/weston', '--socket=wayland-0'])
        self.assertEqual(executed[0][0], '/usr/bin/weston')
        self.assertTrue(obj.stop())

    def test_child_rejects_wrong_inode_parent_root_path_and_service(self):
        obj = self.make().start()
        identity = '%d:%d' % obj._identity
        for root, name, token in [(obj.root, obj.name, '29:99999'),
                                   (obj.root, '../other', identity),
                                   (session.CGROUP_MOUNT, obj.name, identity),
                                   (obj.root, obj.name, '-1:2')]:
            execute = Mock()
            with self.subTest(root=root, name=name, token=token), self.assertRaises(session.SessionError):
                session.enter_and_exec(root, name, token, ['/bin/true'], fs=self.fs, execv=execute)
            execute.assert_not_called()
        self.assertFalse(any(op[0] == 'write' for op in self.fs.ops))

    def test_child_cli_only_accepts_exact_local_wrapper_format(self):
        call = Mock()
        with patch.object(sys, 'stderr', io.StringIO()):
            for args in ([], ['--help'], ['bind'], ['--delegate', '/arbitrary'],
                         ['--delegate=x', '--session', 'x', '--identity', '1:2', '--', '/bin/a']):
                self.assertEqual(hybrid_child.main(args, enter=call), 2)
        call.assert_not_called()
        args = ['--delegate', '/fixed', '--session', 'name', '--identity', '1:2', '--', '/bin/a']
        self.assertEqual(hybrid_child.main(args, enter=call), 0)
        call.assert_called_once_with('/fixed', 'name', '1:2', ['/bin/a'])

    def test_isolated_child_loads_only_fixed_sibling(self):
        module = hybrid_child._session_module()
        self.assertEqual(Path(module.__file__).name, 'hybrid_session.py')
        self.assertTrue(callable(module.enter_and_exec))


class NativePathTests(unittest.TestCase):
    def test_all_directory_components_and_control_files_use_nofollow(self):
        with ExitStack() as stack:
            for name, value in [('O_DIRECTORY', 0x10000), ('O_NOFOLLOW', 0x20000), ('O_CLOEXEC', 0x80000)]:
                stack.enter_context(patch.object(session.os, name, value, create=True))
            opened = stack.enter_context(patch.object(session.os, 'open', side_effect=range(10, 30)))
            stack.enter_context(patch.object(session.os, 'close'))
            write = stack.enter_context(patch.object(session.os, 'write', return_value=1))
            fs = session.LinuxFS()
            fd = fs.open_dir('/sys/fs/cgroup/system.slice/mixosd.service')
            fs.write(fd, 'cgroup.kill', '1')
            for call in opened.call_args_list:
                self.assertTrue(call.args[1] & 0x20000)
            self.assertEqual([call.args[0] for call in opened.call_args_list],
                             ['/', 'sys', 'fs', 'cgroup', 'system.slice', 'mixosd.service', 'cgroup.kill'])
            write.assert_called_once()

    def test_noncanonical_paths_and_components_rejected_without_os_io(self):
        with patch.object(session.os, 'open') as opened:
            for path in ('/', '/sys//cgroup', '/sys/../cgroup', 'relative', '/sys/./cgroup', '/sys/evil\\x'):
                with self.subTest(path=path), self.assertRaises(session.SessionError):
                    session.LinuxFS().open_dir(path)
            opened.assert_not_called()


if __name__ == '__main__':
    unittest.main()
