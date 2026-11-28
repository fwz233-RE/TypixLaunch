#!/usr/bin/env python3
"""Opt-in, unprivileged cgroup-v2 lifetime for ONE graphical session.

CgroupSession(enabled=True).start() requires a systemd service with Delegate=yes,
whose current cgroup is a domain owned by this uid. It creates a fresh direct
child, never moves the daemon, and never enables controllers. wrap_argv() is for
locally reviewed argv ONLY, not USB or desktop-provided command strings. The
parent must use the returned argv with shell=False and its existing safe env.


stop() kills only the pinned child, verifies populated=0, then removes it. False
means cleanup is NOT proven; retain the session and retry, never report CLOSED.
Stop spawning before stop(). A failed/timed-out stop disables further wrapping.
There is deliberately no process-group, sudo, or arbitrary-PID fallback.

Disabled by default. LinuxFS can be replaced by an in-memory implementation for
host tests; constructing/using a disabled session performs no filesystem I/O.
"""
import math
import os
import posixpath
import re
import stat
import time
import uuid

CGROUP_MOUNT = '/sys/fs/cgroup'
SESSION_RE = re.compile(r'mixos-graph-[0-9a-f]{32}\Z')
POLL_INTERVAL = 0.02
MAX_REMOVE = 256


class SessionError(RuntimeError):
    pass


def _absolute_parts(path):
    if (not isinstance(path, str) or not path.startswith('/') or
            '\\' in path or '\x00' in path):
        raise SessionError('expected a canonical absolute Linux path')
    parts = path[1:].split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise SessionError('non-canonical or root path refused')
    return parts


def _component(name):
    if not name or name in ('.', '..') or '/' in name or '\\' in name or '\x00' in name:
        raise SessionError('invalid cgroup component')
    return name


def _identity(info):
    return (info.st_dev, info.st_ino)


def _owned_directory(info, uid):
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
        raise SessionError('cgroup must be owned by this uid and not writable by others')


class LinuxFS:
    """Small injectable fd-based backend. No symlink component is followed."""
    @property
    def uid(self):
        return os.geteuid()

    def open_dir(self, path):
        parts = _absolute_parts(path)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open('/', flags)
        try:
            for part in parts:
                new_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new_fd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def open_child(self, fd, name):
        return os.open(_component(name), os.O_RDONLY | os.O_DIRECTORY |
                       os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=fd)

    def info(self, fd):
        return os.fstat(fd)

    def close(self, fd):
        os.close(fd)

    def read(self, fd, name, limit=65536):
        handle = os.open(_component(name), os.O_RDONLY | os.O_CLOEXEC |
                         os.O_NOFOLLOW, dir_fd=fd)
        try:
            data = bytearray()
            while len(data) <= limit:
                part = os.read(handle, min(4096, limit + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            if len(data) > limit:
                raise SessionError('oversized cgroup metadata')
            return data.decode('ascii')
        finally:
            os.close(handle)

    def read_system(self, path):
        # /proc/self is a symlink; a numeric PID path avoids that exception.
        parent, name = posixpath.split(path)
        fd = self.open_dir(parent)
        try:
            return self.read(fd, name, 1024 * 1024)
        finally:
            self.close(fd)

    def writable(self, fd, name):
        handle = os.open(_component(name), os.O_WRONLY | os.O_CLOEXEC |
                         os.O_NOFOLLOW, dir_fd=fd)
        os.close(handle)

    def write(self, fd, name, text):
        handle = os.open(_component(name), os.O_WRONLY | os.O_CLOEXEC |
                         os.O_NOFOLLOW, dir_fd=fd)
        try:
            data = text.encode('ascii')
            if os.write(handle, data) != len(data):
                raise SessionError('short cgroup control write')
        finally:
            os.close(handle)

    def mkdir(self, fd, name):
        os.mkdir(_component(name), mode=0o700, dir_fd=fd)

    def rmdir(self, fd, name):
        os.rmdir(_component(name), dir_fd=fd)

    def directories(self, fd):
        result = []
        for name in os.listdir(fd):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise SessionError('symlink in session cgroup refused')
            if stat.S_ISDIR(info.st_mode):
                result.append(name)
        return result


def _current_root(fs, pid=None):
    """Authorize ONLY this process's service, not a caller-selected ancestor."""
    pid = os.getpid() if pid is None else pid
    entries = fs.read_system('/proc/%d/cgroup' % pid).splitlines()
    unified = [line[3:] for line in entries if line.startswith('0::')]
    if len(unified) != 1:
        raise SessionError('one unified cgroup-v2 membership is required')
    parts = _absolute_parts(unified[0])
    if not parts[-1].endswith('.service'):
        raise SessionError('daemon must reside directly in its delegated service cgroup')
    root = CGROUP_MOUNT + unified[0]
    mounts = []
    for line in fs.read_system('/proc/%d/mountinfo' % pid).splitlines():
        before, sep, after = line.partition(' - ')
        fields, kind = before.split(), after.split()
        if sep and len(fields) >= 6 and kind:
            mounts.append((fields[3], fields[4], kind[0]))
    if sum(item == ('/', CGROUP_MOUNT, 'cgroup2') for item in mounts) != 1:
        raise SessionError('standard, non-namespaced cgroup-v2 mount required')
    if any(mount == root or root.startswith(mount + '/') or mount.startswith(root + '/')
           for _, mount, _ in mounts if mount.startswith(CGROUP_MOUNT + '/')):
        raise SessionError('nested mounts in the delegated subtree refused')
    return root


def _open_delegate(fs, expected=None):
    if fs.uid == 0:
        raise SessionError('graphical sessions must run as an ordinary service user')
    root = _current_root(fs)
    if expected is not None and root != expected:
        raise SessionError('requested root is not this process\'s service cgroup')
    fd = fs.open_dir(root)
    try:
        _owned_directory(fs.info(fd), fs.uid)
        if fs.read(fd, 'cgroup.type').strip() != 'domain':
            raise SessionError('delegated service must be a domain cgroup')
        fs.read(fd, 'cgroup.controllers')
        return root, fd
    except BaseException:
        fs.close(fd)
        raise


def _event_flag(fs, fd, name):
    lines = [line.split() for line in fs.read(fd, 'cgroup.events').splitlines()]
    matches = [item for item in lines if item and item[0] == name]
    if len(matches) != 1 or len(matches[0]) != 2 or matches[0][1] not in ('0', '1'):
        raise SessionError('invalid cgroup.events %s state' % name)
    return matches[0][1] == '1'


def _populated(fs, fd):
    return _event_flag(fs, fd, 'populated')


def _argv(argv):
    if (not isinstance(argv, (list, tuple)) or not argv or
            any(not isinstance(item, str) or '\x00' in item for item in argv) or
            not argv[0].startswith('/')):
        raise SessionError('local argv with an absolute executable is required')
    return list(argv)


class CgroupSession:
    def __init__(self, enabled=False, *, delegate_root=None, fs=None,
                 clock=time.monotonic, sleep=time.sleep, timeout=2.0,
                 child_script=None):
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be a boolean')
        if not math.isfinite(timeout) or not 0 < timeout <= 30:
            raise ValueError('cleanup timeout must be in (0, 30] seconds')
        self.enabled = enabled
        self.fs = fs if fs is not None else LinuxFS()
        self.clock, self.sleep, self.timeout = clock, sleep, timeout
        self.delegate_root = delegate_root
        self.child_script = child_script or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                        'hybrid_child.py')
        self.root = self.path = self.name = None
        self._root_fd = self._fd = self._identity = None
        self._started = self._stopping = False
        self.last_error = None

    def start(self):
        if self._started:
            raise SessionError('session already started; use a fresh object for each lifetime')
        if not self.enabled:
            self._started = True
            return self
        fs = self.fs
        try:
            self.root, self._root_fd = _open_delegate(fs, self.delegate_root)
            self.name = 'mixos-graph-' + uuid.uuid4().hex
            self.path = self.root + '/' + self.name
            fs.mkdir(self._root_fd, self.name)  # exclusive: NEVER adopt an old session
            self._fd = fs.open_child(self._root_fd, self.name)
            info = fs.info(self._fd)
            _owned_directory(info, fs.uid)
            self._identity = _identity(info)
            if fs.read(self._fd, 'cgroup.type').strip() != 'domain' or _populated(fs, self._fd):
                raise SessionError('new session cgroup must be an empty domain')
            fs.writable(self._fd, 'cgroup.procs')
            fs.writable(self._fd, 'cgroup.kill')  # fail closed before launching anything
            self._started = True
            return self
        except Exception as exc:
            # Only rmdir a pinned, still-empty directory we created, never kill it.
            if self._fd is not None:
                try:
                    self._verify()
                    fs.rmdir(self._root_fd, self.name)
                except Exception:
                    pass
            self._close_fds()
            self.last_error = str(exc)
            raise SessionError('cannot create delegated graphical session: ' + str(exc)) from exc

    def _verify(self):
        check = self.fs.open_child(self._root_fd, self.name)
        try:
            if _identity(self.fs.info(check)) != self._identity:
                raise SessionError('session cgroup identity changed')
        finally:
            self.fs.close(check)

    def wrap_argv(self, argv):
        argv = _argv(argv)
        if not self._started or self._stopping:
            raise SessionError('session is not accepting children')
        if not self.enabled:
            return argv
        self._verify()
        return ['/usr/bin/python3', '-I', self.child_script,
                '--delegate', self.root, '--session', self.name,
                '--identity', '%d:%d' % self._identity, '--', *argv]

    def _remove_descendants(self, fd, budget, deadline):
        if budget[0] <= 0 or self.clock() > deadline:
            raise SessionError('bounded empty-cgroup removal exhausted')
        budget[0] -= 1
        for name in self.fs.directories(fd):
            child = self.fs.open_child(fd, name)
            try:
                if _populated(self.fs, child):
                    raise SessionError('session repopulated during cleanup')
                self._remove_descendants(child, budget, deadline)
            finally:
                self.fs.close(child)
            self.fs.rmdir(fd, name)

    def stop(self):
        self._stopping = True
        if not self.enabled or self._fd is None:
            return True
        deadline = self.clock() + self.timeout
        try:
            self._verify()
            self.fs.write(self._fd, 'cgroup.kill', '1')
            # Iteration bound also protects injected/stalled clocks in tests.
            for _ in range(math.ceil(self.timeout / POLL_INTERVAL) + 1):
                if not _populated(self.fs, self._fd):
                    self._remove_descendants(self._fd, [MAX_REMOVE], deadline)
                    self._verify()
                    # Removal closes the late-join race: an already-open child fd
                    # can no longer accept processes once rmdir succeeds.
                    self.fs.rmdir(self._root_fd, self.name)
                    self._close_fds()
                    self.last_error = None
                    return True
                remaining = deadline - self.clock()
                if remaining <= 0:
                    break
                self.sleep(min(POLL_INTERVAL, remaining))
            raise SessionError('session remains populated after cgroup.kill')
        except Exception as exc:
            self.last_error = str(exc)
            return False

    def _close_fds(self):
        for attr in ('_fd', '_root_fd'):
            fd = getattr(self, attr)
            if fd is not None:
                self.fs.close(fd)
                setattr(self, attr, None)


# Short spelling for callers; both names have the same opt-in behavior.
Session = CgroupSession


def enter_and_exec(delegate, name, identity, argv, *, fs=None, execv=None):
    """Called only by the local child wrapper; exec preserves its PID and env.

    CLI arguments are not authority: membership must match the requested service,
    and the existing cgroup's dev/inode must match the parent's creation token.
    This is lifetime containment, NOT a sandbox against malicious same-uid code
    capable of migrating itself to other writable delegated cgroups.
    """
    fs = fs if fs is not None else LinuxFS()
    argv = _argv(argv)
    if not isinstance(name, str) or not SESSION_RE.fullmatch(name):
        raise SessionError('invalid session name')
    if not isinstance(identity, str) or not re.fullmatch(r'[0-9]+:[0-9]+', identity):
        raise SessionError('invalid session identity')
    expected = tuple(int(value) for value in identity.split(':'))
    _, root_fd = _open_delegate(fs, delegate)
    fd = None
    try:
        fd = fs.open_child(root_fd, name)  # never mkdir from a child
        info = fs.info(fd)
        _owned_directory(info, fs.uid)
        if _identity(info) != expected or fs.read(fd, 'cgroup.type').strip() != 'domain':
            raise SessionError('session was not the cgroup created by the parent')
        fs.write(fd, 'cgroup.procs', str(os.getpid()))  # move only this wrapper process
    finally:
        if fd is not None:
            fs.close(fd)
        fs.close(root_fd)
    (os.execv if execv is None else execv)(argv[0], argv)
