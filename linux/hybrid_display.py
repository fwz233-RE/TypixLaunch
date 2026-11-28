"""Real native Wayland application sessions on an explicitly selected DRM output.

The protocol host owns the LCD/I2C handoff. This module never toggles that MUX.
OPEN prepares an actual mapped application behind the ESP display. Negotiated
keepalive sessions keep running during handoff; CLAIM binds the touchscreen and
opens its exclusive touchpad reader, then verifies keyboard/pointer readiness.
YIELD detaches input only. Legacy RELEASE also requires full cgroup cleanup.
"""
import errno
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from desktop_catalog import (APPROVED_GRAPHICAL, CatalogEntry, is_safe_executable,
                             validate_launch_entry)
from hybrid_session import CgroupSession
from hybrid_window import WindowEvidence
import hybrid_rpd as rpd
from hybrid_touchpad import Touchpad
from hybrid_input import GAME_PREFIX


# Exact reviewed games only; a matching ID or executable alone is insufficient.
MANAGED_GAME_ARGV = {
    'mixos-doom': ('/usr/games/chocolate-doom', '-iwad', '/usr/share/games/doom/freedoom1.wad',
                   '-window', '-width', '512', '-height', '384'),
    'retroarch': ('/usr/bin/retroarch', '--config=/etc/mixos/retroarch.cfg'),
}


RUNTIME_RETAIN_LIMIT = 2
# RPD startup can briefly wait for seatd/DRM ownership while the ESP still
# owns the panel MUX. Keep this bounded, but do not treat an 8-second cold
# start as a compositor crash. The firmware's 30-second OPEN budget remains
# the outer bound for the complete handoff.
RPD_START_TIMEOUT = 15
RPD_MAPPING_TIMEOUT = 14
# The 1024x768 panel is physically small. Keep the official labwc desktop
# session, but make its default Wayland output 25% larger through kanshi.
# This is deliberately fractional: scale=2 makes the desktop too coarse, while
# toolkit-specific GDK/QT multipliers would double-scale selected applications.
RPD_OUTPUT_SCALE = 1.25
RPD_KANSHI_CONFIG = ('profile {\n'
                     f'    output DPI-1 scale {RPD_OUTPUT_SCALE:g}\n'
                     '}\n')
_RPD_LABWC_TOUCH_CONFIG_V1 = (
    '<?xml version="1.0"?>\n'
    '<openbox_config xmlns="http://openbox.org/3.4/rc">\n'
    '  <touch deviceName="" mapToOutput="DPI-1" mouseEmulation="yes"/>\n'
    '</openbox_config>\n'
)
RPD_LABWC_TOUCH_CONFIG = (
    '<?xml version="1.0"?>\n'
    '<openbox_config xmlns="http://openbox.org/3.4/rc">\n'
    '  <touch deviceName="" mapToOutput="DPI-1" mouseEmulation="yes"/>\n'
    '  <libinput>\n'
    '    <device category="MixOS graphical keyboard">\n'
    '      <accelProfile>flat</accelProfile>\n'
    '      <pointerSpeed>0.0</pointerSpeed>\n'
    '    </device>\n'
    '  </libinput>\n'
    '</openbox_config>\n'
)
FOOT_FONT_SIZE = 12  # compositor output scaling applies on top of logical points
# Alt+Space (emitted by mix_input.c as ESC + space) toggles touchpad vs direct touch.
TOUCH_MODE_TOGGLE_KEY = b'\x1b '
TOUCH_TOGGLE_DEBOUNCE = 0.40
AUDIO_WAIT_SECONDS = 2.0
AUDIO_WAIT_STEP = 0.10


class RuntimeCleanupError(RuntimeError):
    """Fixed diagnostic codes only; never include application paths/content."""


class PrivateRuntime:
    """One freshly created runtime, never adopts directories from earlier runs.

    Cleanup is called ONLY after touch detach and cgroup removal. Two direct
    FUSE mounts are supported; unknown, nested or replaced mounts are retained,
    never traversed. Helpers are asynchronous and timeout retains the entire
    directory, so a late exit cannot affect a new session's fresh path.
    This is lifecycle containment, not a sandbox against hostile same-UID code.
    """
    ROOT = '/run/mixos'
    MAX_RETAINED = RUNTIME_RETAIN_LIMIT
    UNMOUNT_SECONDS = 1.0
    MOUNT_LIMIT = 1024 * 1024
    TYPES = {'gvfs': ('fuse.gvfsd-fuse', 'gvfsd-fuse'),
             'doc': ('fuse.portal', 'portal')}

    def __init__(self, *, clock=time.monotonic, spawn=subprocess.Popen):
        self.clock, self.spawn = clock, spawn
        self.proc = None
        self.deadline = 0
        self.target = None
        self.attempted = set()
        self.failed = False
        self.uid, self.gid = os.geteuid(), os.getegid()
        if self.uid == 0:
            raise RuntimeCleanupError('runtime-owner')
        self._ancestors()
        self._root_identity = self._directory(Path(self.ROOT), self.uid)
        # Count even old/inaccessible residues across daemon restarts. Never
        # touch those paths; at the cap only new graphical sessions are denied.
        with os.scandir(self.ROOT) as entries:
            retained = 0
            for entry in entries:
                if entry.name.startswith('display-'):
                    retained += 1
                    if retained >= self.MAX_RETAINED:
                        raise RuntimeCleanupError('runtime-retained-limit')
        self.name = tempfile.mkdtemp(prefix='display-', dir=self.ROOT)
        self.identity = self._directory(Path(self.name), self.uid)

    @staticmethod
    def _directory(path, owner):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077):
            raise RuntimeCleanupError('runtime-identity')
        return info.st_dev, info.st_ino

    @staticmethod
    def _ancestors():
        for path in ('/', '/run'):
            info = Path(path).lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise RuntimeCleanupError('runtime-ancestor')

    def _verify(self):
        self._ancestors()
        if (not re.fullmatch(r'/run/mixos/display-[a-z0-9_]{8}', self.name) or
                self._directory(Path(self.ROOT), self.uid) != self._root_identity or
                self._directory(Path(self.name), self.uid) != self.identity):
            raise RuntimeCleanupError('runtime-identity')

    @staticmethod
    def _decode(value):
        # mountinfo uses exactly these four octal escapes, not shell quoting.
        if re.search(r'\\(?!040|011|012|134)', value):
            raise RuntimeCleanupError('mountinfo-format')
        return re.sub(r'\\(040|011|012|134)',
                      lambda match: chr(int(match[1], 8)), value)

    def _mounts(self):
        self._verify()
        with open('/proc/self/mountinfo', 'r', encoding='utf-8', errors='surrogateescape') as stream:
            text = stream.read(self.MOUNT_LIMIT + 1)
        if len(text) > self.MOUNT_LIMIT:
            raise RuntimeCleanupError('mountinfo-limit')
        found = {}
        for line in text.splitlines():
            before, separator, after = line.partition(' - ')
            fields, fs = before.split(), after.split()
            if not separator or len(fields) < 6 or len(fs) != 3 or not fields[0].isdigit():
                raise RuntimeCleanupError('mountinfo-format')
            target = self._decode(fields[4])
            if target != self.name and not target.startswith(self.name + '/'):
                continue
            leaf = target[len(self.name) + 1:]
            options = fs[2].split(',')
            expected = self.TYPES.get(leaf)
            if (expected is None or tuple(fs[:2]) != expected or fields[3] != '/' or
                    not {'nosuid', 'nodev'} <= set(fields[5].split(',')) or
                    any(item in options for item in ('allow_other', 'allow_root')) or
                    [p for p in options if p.startswith('user_id=')] != ['user_id=%d' % self.uid] or
                    [p for p in options if p.startswith('group_id=')] != ['group_id=%d' % self.gid] or
                    target in found):
                raise RuntimeCleanupError('runtime-mount-policy')
            found[target] = int(fields[0])
        return found

    def abandon(self):
        """Keep the unique directory, including any possibly late helper."""
        self.failed = True
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass  # Retention, never permission to delete/reuse its path.

    def reap_abandoned(self):
        # poll() reaps an exited helper. Never resume filesystem operations.
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None

    def _remove(self):
        """FD-relative, no-follow deletion of a small, mount-free runtime.

        Bound entries/time; unexpected huge trees are retained. No automatic
        finalizer can later recurse into a retained mount during GC/shutdown.
        """
        self._verify()
        if self._mounts():
            raise RuntimeCleanupError('runtime-mount-reappeared')
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        root = os.open(self.ROOT, flags)
        budget, deadline = [256], self.clock() + 0.15

        def remove(fd):
            with os.scandir(fd) as entries:
                for entry in entries:
                    budget[0] -= 1
                    if budget[0] < 0 or self.clock() >= deadline:
                        raise RuntimeCleanupError('runtime-tree-limit')
                    info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(entry.name, flags, dir_fd=fd)
                        try:
                            current = os.fstat(child)
                            if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino) or
                                    current.st_dev != self.identity[0]):
                                raise RuntimeCleanupError('runtime-tree-identity')
                            remove(child)
                        finally:
                            os.close(child)
                        os.rmdir(entry.name, dir_fd=fd)
                    else:
                        os.unlink(entry.name, dir_fd=fd)  # Symlinks themselves only.
        try:
            if (os.fstat(root).st_dev, os.fstat(root).st_ino) != self._root_identity:
                raise RuntimeCleanupError('runtime-identity')
            name = self.name.rsplit('/', 1)[1]
            fd = os.open(name, flags, dir_fd=root)
            try:
                if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != self.identity:
                    raise RuntimeCleanupError('runtime-identity')
                remove(fd)
            finally:
                os.close(fd)
            self._verify()
            os.rmdir(name, dir_fd=root)
        finally:
            os.close(root)

    def cleanup(self):
        if self.failed:
            raise RuntimeCleanupError('runtime-retained')
        if self.proc is not None:
            result = self.proc.poll()
            if self.clock() >= self.deadline:
                self.abandon()
                raise RuntimeCleanupError('runtime-unmount-timeout')
            if result is None:
                return False
            self.proc = None
            mounts = self._mounts()
            if self.target in mounts:
                raise RuntimeCleanupError('runtime-unmount-unverified')
            # Actual mount absence, not exit status alone, proves completion.
        else:
            mounts = self._mounts()
        if mounts:
            target = sorted(mounts)[0]
            if target in self.attempted:
                raise RuntimeCleanupError('runtime-mount-reappeared')
            self.attempted.add(target)
            # Re-read the kernel snapshot and identities at the launch boundary.
            if self._mounts() != mounts:
                raise RuntimeCleanupError('runtime-mount-changed')
            self.target, self.deadline = target, self.clock() + self.UNMOUNT_SECONDS
            self.proc = self.spawn(['/usr/bin/fusermount3', '-u', '-z', '--', target],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True,
                                   env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
            return False
        self._remove()
        return True


class DisplaySupervisor:
    def __init__(self, config=None, clock=time.monotonic, spawn=None, keyboard_factory=None,
                 session_factory=None, *, entry_validator=None, touchpad_factory=None):
        self.config = config or {}
        # In-process fixture seam only, never a config/USB option. Even an
        # injected validator must receive a CatalogEntry, not a legacy AppEntry.
        # Installed demo records use the normal production validator as well.
        self._entry_validator = validate_launch_entry if entry_validator is None else entry_validator
        self.clock, self._spawn = clock, spawn or subprocess.Popen
        self.keyboard_factory, self.session_factory = keyboard_factory, session_factory or CgroupSession
        self.keyboard = self.session_group = None
        self.touchpad = None
        self.touchpad_factory = touchpad_factory or Touchpad
        self.touch_mode = 'touchpad'
        self._last_touch_toggle = None
        self._touchpad_retry_at = 0
        self.touch_retry_at = 0
        self.proc = self.app = self.probe = self.bus = self.touch_proc = self.ime = None
        self.app_launcher_exited = False
        self.runtime = None
        self.retained_runtimes = []
        self.cleanup_stage = 'none'
        self.phase, self.entry = 'idle', None
        self.deadline = self.probe_deadline = self.next_probe = self.touch_deadline = 0
        self.touch_owned = False
        self.touch_action = None
        self.touch_uncertain = False
        self.streams = {}
        self.evidence = WindowEvidence()
        self.diagnostics = b''
        self.output_verified = False
        self.keepalive = False

    def _child(self, argv, *, debug=False, grouped=True, environment=None):
        env = dict(self.env)
        if environment:
            env.update(environment)
        if debug:
            env['WAYLAND_DEBUG'] = 'client'
        if grouped:
            argv = self.session_group.wrap_argv(argv)
        proc = self._spawn(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, bufsize=0)
        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
            self.streams[proc] = bool(debug)
        return proc

    def _drain(self):
        for proc, is_app in list(self.streams.items()):
            if proc.stdout is None:
                continue
            # labwc-pi's official autostart clients inherit WAYLAND_DEBUG so
            # LayerEvidence can authenticate a real panel frame. A cold RPD
            # start can therefore produce more than one pipe buffer per tick;
            # drain aggressively or the compositor can block on its inherited
            # diagnostics pipe and appear to exit/readiness-timeout.
            for _ in range(64):
                try:
                    chunk = os.read(proc.stdout.fileno(), 4096)
                except BlockingIOError:
                    break
                if not chunk:
                    proc.stdout.close()
                    del self.streams[proc]
                    break
                if is_app:
                    self.evidence.feed(chunk)
                # Never retain key events, URLs or document metadata once the
                # display is handed over. The live pipe is still drained.
                if self.phase in ('starting', 'mapping'):
                    self.diagnostics = (self.diagnostics + chunk)[-8192:]

    def _drm_card(self):
        path = self.config.get('drm_device')
        output = self.config.get('output')
        if (not isinstance(path, str) or not re.fullmatch(r'/dev/dri/by-path/[A-Za-z0-9_.:-]+-card', path)
                or not isinstance(output, str) or not re.fullmatch(r'[A-Z][A-Za-z0-9-]{0,31}', output)):
            raise ValueError('explicit stable DRM device and output are required')
        resolved = Path(path).resolve(strict=True)
        if not re.fullmatch(r'/dev/dri/card[0-9]+', str(resolved)) or not stat.S_ISCHR(resolved.stat().st_mode):
            raise ValueError('stable DRM path does not identify a card')
        driver = self.config.get('drm_driver')
        actual = (Path('/sys/class/drm') / resolved.name / 'device/driver').resolve(strict=True).name
        if driver not in ('drm-rp1-dpi', 'vc4') or actual != driver:
            raise ValueError('DRM driver differs from reviewed hardware profile')
        connector = Path('/sys/class/drm') / (resolved.name + '-' + output)
        if (connector / 'status').read_text().strip() != 'connected':
            raise ValueError('reviewed DRM connector is not connected')
        for field in ('width', 'height'):
            if type(self.config.get(field)) is not int or not 1 <= self.config[field] <= 4096:
                raise ValueError('explicit output dimensions are required')
        return resolved.name

    def _validate_entry(self, entry):
        if not isinstance(entry, CatalogEntry) or self._entry_validator(entry) is not True:
            raise ValueError('graphical entry is not a current trusted desktop snapshot')

    def _validate(self, entry):
        if (self.config.get('backend') != 'weston-drm' or self.config.get('cgroup') is not True or
                self.config.get('touch') is not True or self.phase != 'idle'):
            raise ValueError('reviewed graphical backend, cgroup and touch are required')
        self._validate_entry(entry)
        if sys.platform != 'linux':
            raise ValueError('DRM requires Linux')
        compositor = rpd.LABWC if self._is_desktop(entry) else '/usr/bin/weston'
        executables = (compositor, '/usr/bin/dbus-daemon', entry.argv[0])
        if not all(is_safe_executable(p) for p in executables):
            raise ValueError('reviewed graphical executable not installed')
        config = self.config.get('weston_config')
        if config != '/etc/mixos/weston.ini':
            raise ValueError('fixed operator-reviewed Weston config is required')
        if self._is_desktop(entry):
            if (self.config.get('drm_device') != '/dev/dri/by-path/platform-1f00148000.dpi-card' or
                    self.config.get('drm_driver') != 'drm-rp1-dpi' or
                    self.config.get('output') != rpd.OUTPUT or
                    self.config.get('width') != rpd.WIDTH or self.config.get('height') != rpd.HEIGHT):
                raise ValueError('Raspberry Pi Desktop requires the reviewed CM5 DPI hardware profile')
            rpd.validate_config()
            config = None
        elif self._is_chromium(entry):
            config = '/etc/mixos/weston-browser.ini'
        if config is not None:
            path = Path(config)
            info = path.stat()
            if (any(p.is_symlink() for p in (path, *path.parents)) or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != 0 or info.st_mode & 0o022):
                raise ValueError('Weston config must be root owned and not writable')
        runtime = self.config.get('runtime_dir')
        if runtime != '/run/mixos':
            raise ValueError('fixed private runtime directory is required')
        root = Path(runtime)
        info = root.stat()
        if (any(p.is_symlink() for p in (root, *root.parents)) or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError('runtime directory must be owned by service user and mode 0700')
        return config, runtime, self._drm_card()

    @staticmethod
    def _audio_endpoint(uid, leaf):
        """Metadata-only verification of fixed same-UID Unix audio endpoints.

        Socket mode 0666 is normal for PipeWire: the containing user runtime
        directory must be 0700. Never follow a symlink in ANY component.
        """
        if type(uid) is not int or uid <= 0 or leaf not in ('pipewire-0', 'pulse/native'):
            raise ValueError('fixed ordinary-user audio endpoint required')
        root = Path('/run/user') / str(uid)
        directories = [(Path('/'), 0, 0o022), (Path('/run'), 0, 0o022),
                       (Path('/run/user'), 0, 0o022), (root, uid, 0o077)]
        if leaf == 'pulse/native':
            directories.append((root / 'pulse', uid, 0o022))
        for directory, owner, forbidden in directories:
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or
                    info.st_mode & forbidden):
                raise ValueError('untrusted audio runtime directory')
        path = root / leaf
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid:
            raise ValueError('audio endpoint must be a same-user Unix socket')
        return path.as_posix()

    def _audio_environment(self, wait=0.0, sleep=time.sleep):
        # Keep the private compositor/bus runtime. Absolute audio addresses
        # reach the existing user's daemon without inheriting desktop env.
        # A missing optional transport is diagnosed; unsafe metadata is fatal.
        # Sink identity/readiness is separately gated by host controls at OPENED.
        env = {}
        uid = os.getuid()
        endpoints = (('PIPEWIRE_REMOTE', 'pipewire-0', ''),
                     ('PULSE_SERVER', 'pulse/native', 'unix:'))
        deadline = (self.clock() + wait) if wait > 0 else None
        while True:
            missing = []
            for variable, leaf, prefix in endpoints:
                if variable in env:
                    continue
                try:
                    env[variable] = prefix + self._audio_endpoint(uid, leaf)
                except FileNotFoundError:
                    missing.append(variable)
            if not missing or deadline is None:
                break
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            sleep(min(AUDIO_WAIT_STEP, remaining))
        for variable in missing:
            print('mixosd: audio endpoint unavailable: ' + variable +
                  ' (missing same-user socket)', file=sys.stderr)
        return env

    def start(self, entry, cols, rows):
        config, runtime, card = self._validate(entry)
        for retained in self.retained_runtimes:
            retained.reap_abandoned()
        if len(self.retained_runtimes) >= RUNTIME_RETAIN_LIMIT:
            raise RuntimeCleanupError('runtime-retained-limit')
        self.runtime = PrivateRuntime(clock=self.clock)
        self.cleanup_stage = 'none'
        self.env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': os.environ.get('HOME', '/'),
                    'XDG_RUNTIME_DIR': self.runtime.name, 'WAYLAND_DISPLAY': 'mixos-display',
                    'LIBSEAT_BACKEND': 'seatd', 'GDK_BACKEND': 'wayland', 'QT_QPA_PLATFORM': 'wayland',
                    # Weston output scale is authoritative for GTK/Qt/Firefox.
                    # Toolkit multipliers here would double-scale native clients.
                    'QT_ENABLE_HIGHDPI_SCALING': '1',
                    'XCURSOR_SIZE': '24',
                    'MOZ_ENABLE_WAYLAND': '1', 'SDL_VIDEODRIVER': 'wayland',
                    'GTK_IM_MODULE': 'fcitx', 'QT_IM_MODULE': 'fcitx',
                    'SDL_IM_MODULE': 'fcitx', 'XMODIFIERS': '@im=fcitx',
                    'XDG_SESSION_TYPE': 'wayland', 'XDG_CURRENT_DESKTOP': 'Weston',
                    'DBUS_SESSION_BUS_ADDRESS': 'unix:path=' + self.runtime.name + '/bus'}
        if self._is_desktop(entry):
            # The official Raspberry Pi session uses labwc-pi and its package
            # autostart for pcmanfm-pi, wf-panel-pi and lxsession.
            self.env.update(WAYLAND_DISPLAY=rpd.SOCKET, XDG_CURRENT_DESKTOP='rpd-labwc',
                            DESKTOP_SESSION='rpd-labwc', WLR_BACKENDS='drm,libinput',
                            WLR_DRM_DEVICES='/dev/dri/' + card, GSETTINGS_BACKEND='keyfile')
        if self._is_managed_game(entry):
            # SDL game modifiers/Space are gameplay, not text-entry shortcuts.
            # Other graphical sessions retain the Fcitx environment unchanged.
            self.env['SDL_IM_MODULE'] = 'none'
        # Local GUI preferences are separate from the user's ordinary desktop.
        # Retain them between launches, but never reuse that desktop's bus.
        home = Path(self.env['HOME'])
        if not home.is_absolute() or home == Path('/'):
            self.runtime.cleanup()
            self.runtime = None
            raise ValueError('ordinary service home required for graphical applications')
        self.state_root = home / '.local/share/mixos/desktop' / entry.id
        self.entry, self.phase = entry, 'starting'
        self.deadline, self.next_probe = self.clock() + RPD_START_TIMEOUT, 0
        self.output_verified = False
        self.app_launcher_exited = False
        self.touch_mode = 'touchpad'
        self._last_touch_toggle = None
        self._touchpad_retry_at = 0
        self.evidence = rpd.LayerEvidence() if self._is_desktop(entry) else WindowEvidence()
        self.diagnostics = b''
        try:
            self.env.update(self._audio_environment(wait=AUDIO_WAIT_SECONDS))
            for variable, leaf in (('XDG_CONFIG_HOME', 'config'), ('XDG_CACHE_HOME', 'cache'),
                                   ('XDG_DATA_HOME', 'data'), ('XDG_STATE_HOME', 'state')):
                self.env[variable] = str(self._private_directory(self.state_root / leaf))
            if self._is_desktop(entry):
                self._prepare_rpd_scale()
            self._prepare_gui_ime()
            self.session_group = self.session_factory(enabled=True, timeout=0.6)
            self.session_group.start()
            from hybrid_input import UInputKeyboard
            self.keyboard = (self.keyboard_factory or UInputKeyboard)()
            self.keyboard.open()
            self.bus = self._child(['/usr/bin/dbus-daemon', '--session', '--nofork',
                                    '--address=' + self.env['DBUS_SESSION_BUS_ADDRESS']])
            if self._is_desktop(entry):
                # labwc-pi is the compositor and starts the official Raspberry
                # Pi panel/desktop through its packaged autostart.
                self.proc = self._child([rpd.LAUNCHER], debug=True)
            else:
                shell = self._compositor_shell(entry)
                self.proc = self._child(['/usr/bin/weston', '--backend=drm', '--drm-device=' + card,
                                        '--renderer=pixman', '--shell=' + shell,
                                        '--socket=mixos-display', '--idle-time=0', '--config=' + config])
        except BaseException:
            self.stop()
            raise

    @staticmethod
    def _is_managed_game(entry):
        return (isinstance(entry, CatalogEntry) and entry.mode == 1 and
                tuple(entry.argv) == MANAGED_GAME_ARGV.get(entry.id))

    @staticmethod
    def _is_desktop(entry):
        return (entry.id == 'mixos-desktop' and
                tuple(entry.argv) == ('/usr/bin/labwc-pi',))

    @staticmethod
    def _is_chromium(entry):
        return (entry.id == 'chromium' and
                tuple(entry.argv) == ('/usr/bin/chromium',))

    @staticmethod
    def _compositor_shell(entry):
        # Galculator's GTK layout commits 512x389 logical pixels when the
        # 2x-scaled output configures fullscreen 512x384. Weston correctly
        # disconnects that protocol violation. Keep the app's native size in
        # a windowed shell instead; do not reduce global scale or weaken READY.
        # This is a presentation override for the already validated snapshot,
        # not a new executable authorization or arbitrary shell option.
        if DisplaySupervisor._is_desktop(entry):
            raise ValueError('Raspberry Pi Desktop does not use a Weston shell')
        if entry.id == 'galculator' and tuple(entry.argv) == ('/usr/bin/galculator',):
            return 'desktop-shell.so'
        # The exact managed Chromium entry uses its own scale=1 output config.
        # Its minimum width fits the full 1024px output, so kiosk-shell can
        # fill the LCD without a title bar or fractional-scale black margins.
        return 'kiosk-shell.so'

    @staticmethod
    def _private_directory(path):
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError('graphical state directory must not be a symlink')
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('graphical state directory must be private to service user')
        return path

    def _prepare_rpd_scale(self):
        """Give the private Raspberry Pi desktop a modest zoom and direct-touch map."""
        path = Path(self.env['XDG_CONFIG_HOME']) / 'kanshi/config'
        self._private_directory(path.parent)
        flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC |
                 getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(RPD_KANSHI_CONFIG)
            fd = None
        finally:
            if fd is not None:
                os.close(fd)
        rc_path = Path(self.env['XDG_CONFIG_HOME']) / 'labwc/rc.xml'
        self._private_directory(rc_path.parent)
        excl = (os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
        try:
            rc_fd = os.open(rc_path, excl, 0o600)
        except FileExistsError:
            # Upgrade unmodified v1 default so touchpad mode uses libinput's flat
            # profile instead of double-accelerating hybrid_touchpad deltas, while
            # preserving any user-customized rc.xml.
            try:
                if rc_path.is_symlink() or rc_path.read_text(encoding='utf-8') != _RPD_LABWC_TOUCH_CONFIG_V1:
                    return
                rc_fd = os.open(rc_path, flags, 0o600)
            except (OSError, UnicodeError):
                return
        try:
            os.fchmod(rc_fd, 0o600)
            with os.fdopen(rc_fd, 'w', encoding='utf-8') as stream:
                stream.write(RPD_LABWC_TOUCH_CONFIG)
            rc_fd = None
        finally:
            if rc_fd is not None:
                os.close(rc_fd)

    def _prepare_gui_ime(self):
        """First-run Fcitx/Rime settings, isolated from the ESP notes dictionary.

        Weston starts /usr/bin/fcitx5 via its root-owned input-method setting.
        It inherits this session's private bus/runtime and is stopped/frozen
        with the compositor cgroup. Never connect to another desktop's daemon.
        """
        if not is_safe_executable('/usr/bin/fcitx5'):
            return
        settings = {
            self.state_root / 'config/fcitx5/profile':
                '[Groups/0]\nName=Default\nDefault Layout=us\nDefaultIM=rime\n'
                '[Groups/0/Items/0]\nName=keyboard-us\nLayout=\n'
                '[Groups/0/Items/1]\nName=rime\nLayout=\n[GroupOrder]\n0=Default\n',
            self.state_root / 'config/fcitx5/config':
                '[Hotkey]\nEnumerateWithTriggerKeys=True\n'
                '[Hotkey/TriggerKeys]\n0=Control+space\n1=Shift+space\n',
            self.state_root / 'data/fcitx5/rime/default.custom.yaml':
                'patch:\n  schema_list:\n    - schema: luna_pinyin_simp\n',
        }
        for path, text in settings.items():
            self._private_directory(path.parent)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             getattr(os, 'O_NOFOLLOW', 0), 0o600)
            except FileExistsError:
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                        info.st_mode & 0o022):
                    # Fcitx may rewrite its own files as 0644. Their enclosing
                    # directories remain 0700; reject writes by other users,
                    # not Fcitx's normal persisted preference mode.
                    raise ValueError('IME settings must be private regular files')
                continue  # Keep changes made by the user inside this GUI session.
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(text)

    def _rpd_identity(self):
        return (self.proc is not None and
                rpd.process_identity(self.proc.pid, rpd.LABWC, self.session_group.path))

    def _application_argv(self):
        # Weston startup is asynchronous: recheck the complete trusted snapshot
        # at the actual application launch, not just before creating the session.
        self._validate_entry(self.entry)
        argv = list(self.entry.argv)
        # Reviewed app-specific isolation is not a catalog authorization rule.
        # Generic trusted entries retain exactly their scanned argv, including
        # Terminal=true entries already wrapped in Foot by DesktopCatalog.
        # Firefox must never forward OPEN to another display/profile process.
        # This is a reviewed exact executable/argv, still snapshot-validated above.
        if self.entry.id in ('firefox', 'firefox-esr') and tuple(argv) in (
                ('/usr/bin/firefox',), ('/usr/bin/firefox-esr',)):
            profile = self._private_directory(self.state_root / 'browser-profile')
            return argv + ['--no-remote', '--profile', str(profile)]
        if tuple(argv) != APPROVED_GRAPHICAL.get(self.entry.id):
            return argv
        if self.entry.id == 'foot':
            argv += ['--font=monospace:size=%d' % FOOT_FONT_SIZE, '--', '/bin/sh']
        elif self.entry.id == 'lxterminal':
            argv += ['--no-remote', '--command=/bin/sh']
        elif self.entry.id == 'pcmanfm':
            argv += ['--profile=mixos-managed']
        elif self.entry.id == 'chromium':
            # Separate ordinary-user profile prevents forwarding to another
            # display. Chromium's sandbox remains enabled.
            profile = self._private_directory(self.state_root / 'browser-profile')
            argv += ['--ozone-platform=wayland', '--enable-wayland-ime',
                     '--start-maximized',
                     '--user-data-dir=' + str(profile),
                     '--no-first-run', '--no-default-browser-check']
        return argv

    def _start_probe(self):
        helper = str(Path(__file__).resolve().with_name('hybrid_probe.py'))
        args = ['/usr/bin/python3', '-I', '-B', helper, '--socket',
                str(Path(self.runtime.name) / (rpd.SOCKET if self._is_desktop(self.entry) else 'mixos-display')),
                '--pid', str(self.proc.pid),
                '--output', self.config['output'], '--width', str(self.config['width']),
                '--height', str(self.config['height'])]
        if self.phase == 'claiming':
            args += ['--input', '--pointer']
        self.probe = self._child(args)
        self.probe_deadline = self.clock() + 1.3

    @staticmethod
    def _touch_argv(action):
        if action not in ('bind', 'unbind'):
            raise ValueError('invalid touch operation')
        # sudoers permits ONLY these exact two root-bounded commands. The
        # timeout runs as root too, so it can terminate the privileged helper.
        return ['/usr/bin/sudo', '-n', '/usr/bin/timeout', '-s', 'TERM', '-k', '0.2s', '2s',
                '/usr/bin/python3', '-I', '/opt/mixos/linux/hybrid_touch.py', action]

    def claim(self):
        if self.phase == 'claimed':
            return True
        if self.phase not in ('ready', 'yielded'):
            raise ValueError('display is not ready for claim')
        self.phase, self.deadline, self.next_probe = 'claiming', self.clock() + 4, 0
        # Set this BEFORE spawning: even partial bind failure needs detach
        # before the ESP is permitted to reclaim the I2C bus.
        self.touch_owned = True
        self.touch_action = 'bind'
        self.touch_proc = self._child(self._touch_argv('bind'), grouped=False)
        self.touch_deadline = self.clock() + 2.4
        return False

    def _reap(self, proc):
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=0.3)
        if proc in self.streams:
            proc.stdout.close()
            del self.streams[proc]

    def _finish_touch(self, result):
        self._reap(self.touch_proc)
        self.touch_proc = None
        # Fixed operation/status only: never expose application debug output,
        # URLs, document contents or input events in the service journal.
        print('mixosd: Goodix %s helper exited: status=%d' % (self.touch_action, result),
              file=sys.stderr)

    def poll(self):
        if self.phase == 'idle':
            return None
        if self.phase == 'stopping':
            return None  # Link retries exactly one nonblocking stop step per tick.
        self._drain()
        # A successful launcher may leave the actual Wayland client in the
        # session cgroup. Reap ONLY the launcher, retaining its inherited pipe
        # until EOF: _reap() would close that pipe, lose the child's first-frame
        # evidence and potentially terminate it with SIGPIPE. This can race any
        # preparation/claim phase, not only mapping.
        if self.app is not None:
            status = self.app.poll()
            if status is not None:
                # A managed desktop compositor exiting before handoff is fatal.
                if self._is_desktop(self.entry):
                    if self.phase == 'claimed':
                        return 'exited'
                    raise RuntimeError('Raspberry Pi desktop compositor exited before display handoff')
                if self.phase == 'claimed' and status != 0:
                    return 'exited'
                if status != 0:
                    raise RuntimeError('application exited (status=%d, phase=%s)' %
                                       (status, self.phase))
                self.app.wait(timeout=0.3)
                self.app = None
                self.app_launcher_exited = True
        if (self.phase == 'claimed' and self.app_launcher_exited and
                not any(self.streams.values())):
            # EOF means no client retains the inherited debug writer. All
            # descendants must still be killed/verified by stop() before ACK.
            return 'exited'
        for label, child in (('compositor', self.proc), ('application', self.app),
                             ('session bus', self.bus)):
            if child is not None:
                status = child.poll()
                if status is not None:
                    raise RuntimeError('%s exited (status=%d, phase=%s)' % (label, status, self.phase))
        if self.phase == 'claimed':
            self.poll_touch()
        if self.phase not in ('starting', 'mapping', 'claiming'):
            return None
        now = self.clock()
        if now >= self.deadline:
            raise TimeoutError('display readiness timeout: ' + self.phase)
        if self.phase == 'mapping':
            if self.evidence.mapped:
                if self._is_desktop(self.entry) and not self._rpd_identity():
                    raise RuntimeError('Raspberry Pi desktop executable/cgroup identity not verified')
                self.phase = 'ready'
                self.diagnostics = b''
                print('mixosd: Linux window prepared: ' + self.entry.id, file=sys.stderr)
                return 'ready'
            return None
        if self.touch_proc is not None:
            result = self.touch_proc.poll()
            if result is None:
                if now >= self.touch_deadline:
                    self.touch_uncertain = True
                    raise TimeoutError('bounded Goodix helper has not exited')
                return None
            self._finish_touch(result)
            if result == 124 or result < 0 or result >= 128:
                self.touch_uncertain = True
            if result != 0:
                raise RuntimeError('Goodix bind failed; touchscreen not claimed')
        if self.phase == 'claiming' and self.touch_mode == 'touchpad' and self.touchpad is None:
            # The evdev node can precede the udev owner/mode update by a tick.
            # Retry only transient readiness failures inside the CLAIM budget.
            self.touchpad = self.touchpad_factory(self.keyboard, clock=self.clock)
            try:
                self.touchpad.open()
            except OSError as exc:
                self.touchpad.close()
                self.touchpad = None
                if exc.errno in (errno.EACCES, errno.ENOENT, errno.ENODEV):
                    return None
                raise
        if self.phase == 'starting' and not (Path(self.runtime.name) / 'bus').is_socket():
            return None
        if self.probe is None and now >= self.next_probe:
            self._start_probe()
        if self.probe is None:
            return None
        result = self.probe.poll()
        if result is None and now < self.probe_deadline:
            return None
        self._reap(self.probe)
        self.probe = None
        if result != 0:
            self.next_probe = now + 0.1
            return None
        if self.phase == 'starting':
            self.output_verified = True
            # Weston 14 on the device advertises only keyboard capability until
            # the first relative event. Seed one no-button count after output
            # readiness, before freezing for OPENED; otherwise CLAIM waits for
            # a pointer while touch input is gated until CLAIMED (deadlock).
            self.keyboard.move(1, 0)
            if self._is_desktop(self.entry):
                if is_safe_executable('/usr/bin/fcitx5'):
                    self.ime = self._child(['/usr/bin/fcitx5'])
            else:
                self.app = self._child(self._application_argv(), debug=True)
            self.phase = 'mapping'
            # Give the actual window its own cold-start budget. The old shared
            # 8s deadline included compositor startup and Firefox initialization.
            # Keep the mapping budget separate from compositor/DRM startup;
            # the latter has already been authenticated by the native probe.
            self.deadline = self.clock() + RPD_MAPPING_TIMEOUT
            return None
        if self._is_desktop(self.entry) and not self._rpd_identity():
            raise RuntimeError('Raspberry Pi desktop identity changed during display claim')
        self.phase = 'claimed'
        print('mixosd: Linux display and keyboard/touch claimed: ' + self.entry.id, file=sys.stderr)
        return 'claimed'

    def touch_fd(self):
        if (self.phase == 'claimed' and self.touch_mode == 'touchpad' and
                self.touchpad is not None):
            fd = getattr(self.touchpad, 'fd', None)
            if isinstance(fd, int) and fd >= 0:
                return fd
        return None

    def next_touch_deadline(self):
        if (self.phase == 'claimed' and self.touch_mode == 'touchpad' and
                self.touchpad is not None and hasattr(self.touchpad, 'next_deadline')):
            return self.touchpad.next_deadline()
        return None

    def poll_touch(self):
        if self.phase != 'claimed' or self.touch_mode != 'touchpad':
            return
        if self.touchpad is None:
            now = self.clock()
            if now < self._touchpad_retry_at:
                return
            pad = self.touchpad_factory(self.keyboard, clock=self.clock)
            try:
                pad.open()
            except OSError:
                pad.close()
                self._touchpad_retry_at = now + 1.0
                return
            self.touchpad = pad
            print('mixosd: touchpad reader recovered', file=sys.stderr)
        try:
            self.touchpad.poll(enabled=True)
        except OSError:
            print('mixosd: touchpad read error; scheduling recovery', file=sys.stderr)
            self.touchpad.close()
            self.touchpad = None
            if self.keyboard is not None and hasattr(self.keyboard, 'release_buttons'):
                try:
                    self.keyboard.release_buttons()
                except OSError:
                    pass
            self._touchpad_retry_at = self.clock() + 0.5

    def toggle_touch_mode(self):
        """Switch between touchpad pointer emulation and native direct touch."""
        now = self.clock()
        if (self._last_touch_toggle is not None and
                now - self._last_touch_toggle < TOUCH_TOGGLE_DEBOUNCE):
            return self.touch_mode
        self._last_touch_toggle = now
        if self.touch_mode == 'touchpad':
            if self.touchpad is not None:
                self.touchpad.close()
                self.touchpad = None
            if self.keyboard is not None and hasattr(self.keyboard, 'release_buttons'):
                self.keyboard.release_buttons()
            self.touch_mode = 'direct'
            print('mixosd: touch mode -> direct', file=sys.stderr)
            return self.touch_mode
        pad = self.touchpad_factory(self.keyboard, clock=self.clock)
        try:
            pad.open()
        except OSError:
            pad.close()
            print('mixosd: touchpad re-grab failed; staying in direct mode', file=sys.stderr)
            return self.touch_mode
        self.touchpad = pad
        self.touch_mode = 'touchpad'
        if self.keyboard is not None:
            # Reveal the Wayland cursor after direct-touch mode hid it.
            self.keyboard.move(1, 0)
            self.keyboard.move(-1, 0)
        print('mixosd: touch mode -> touchpad', file=sys.stderr)
        return self.touch_mode

    def input(self, data):
        if self.phase != 'claimed' or self.keyboard is None:
            if self.keyboard is not None:
                self.keyboard.release_game()
            raise ValueError('graphical input has no claimed active display')
        if isinstance(data, bytes) and data.startswith(GAME_PREFIX):
            if not self._is_managed_game(self.entry):
                self.keyboard.release_game()
                raise ValueError('physical edges require an exact managed game')
            if data == GAME_PREFIX + b'\xff\x00\x01':
                # Recheck the root-trusted snapshot only at the all-up arm
                # boundary, never rescan the catalog on every real-time edge.
                self.keyboard.release_game()
                self._validate_entry(self.entry)
            self.keyboard.send_game(data)
            return
        if data == TOUCH_MODE_TOGGLE_KEY:
            self.toggle_touch_mode()
            return
        self.keyboard.send(data)  # Old firmware's logical packets stay valid.

    def yield_display(self):
        """Revoke input immediately; acknowledge only after verified Goodix detach."""
        if self.phase == 'idle':
            return True
        self.phase = 'yielding'
        if self.keyboard is not None:
            self.keyboard.release_game()
            if hasattr(self.keyboard, 'release_buttons'):
                self.keyboard.release_buttons()
        if self.touchpad is not None:
            self.touchpad.cancel()
        if not self._detach_touch():
            return False
        if self.probe is not None:
            self._reap(self.probe)
            self.probe = None
        self.phase = 'yielded'
        return True

    def _detach_touch(self):
        self.cleanup_stage = 'touch'
        if self.touchpad is not None:
            self.touchpad.close()
            self.touchpad = None
        if self.keyboard is not None and hasattr(self.keyboard, 'release_buttons'):
            try:
                self.keyboard.release_buttons()
            except OSError:
                pass
        self._drain()
        if self.touch_uncertain:
            raise RuntimeError('privileged touch operation has no proven terminal state; release withheld')
        if self.touch_proc is not None:
            result = self.touch_proc.poll()
            if result is None:
                if self.clock() >= self.touch_deadline:
                    self.touch_uncertain = True
                    raise TimeoutError('privileged touch operation did not finish; release withheld')
                return False
            self._finish_touch(result)
            if result == 124 or result < 0 or result >= 128:
                self.touch_uncertain = True
                raise RuntimeError('privileged touch timeout; release withheld')
            if self.touch_action == 'unbind':
                if result != 0:
                    self.touch_retry_at = self.clock() + 2.0
                    raise RuntimeError('Goodix detach not verified; release withheld')
                self.touch_owned = False
        if self.touch_owned:
            if self.clock() < self.touch_retry_at:
                return False
            self.touch_action = 'unbind'
            self.touch_proc = self._child(self._touch_argv('unbind'), grouped=False)
            self.touch_deadline = self.clock() + 2.4
            return False
        return True

    def stop(self):
        """One bounded cleanup step; legacy RELEASE still terminates the session."""
        for retained in self.retained_runtimes:
            retained.reap_abandoned()
        if self.phase != 'idle':
            self.phase = 'stopping'
        if self.keyboard is not None and self.entry is not None and self._is_managed_game(self.entry):
            self.keyboard.close()
            self.keyboard = None
        if not self._detach_touch():
            return False
        self.cleanup_stage = 'cgroup'
        if self.session_group is not None:
            if not self.session_group.stop():
                raise RuntimeError('graphical cgroup cleanup not verified: ' + str(self.session_group.last_error))
            self.session_group = None
        self.cleanup_stage = 'processes'
        self._drain()
        for name in ('probe', 'app', 'ime', 'proc', 'bus'):
            self._reap(getattr(self, name))
            setattr(self, name, None)
        # Successfully exited launchers can still own retained pipe readers.
        # Cgroup cleanup above proves every descendant writer has terminated;
        # close any remaining readers even if bounded _drain() has not hit EOF.
        for child in list(self.streams):
            self._reap(child)
        if self.keyboard is not None:
            self.keyboard.close()
            self.keyboard = None
        self.cleanup_stage = 'runtime'
        if self.runtime is not None:
            try:
                if self.runtime.cleanup() is False:
                    return False
            except (OSError, RuntimeCleanupError, subprocess.SubprocessError) as exc:
                # Hardware/process release is already proven. Keep this exact
                # fresh path; never let failed filesystem housekeeping wedge
                # TUI OPEN. PrivateRuntime refuses further GUI allocation once
                # the on-disk retained limit is reached, including after restart.
                self.runtime.abandon()
                self.retained_runtimes.append(self.runtime)
                number = getattr(exc, 'errno', None)
                outcome = ('unmount-timeout' if isinstance(exc, RuntimeCleanupError) and
                           exc.args == ('runtime-unmount-timeout',) else
                           'policy' if isinstance(exc, RuntimeCleanupError) else 'io')
                try:
                    print('mixosd: cleanup stage=runtime outcome=retained error=%s errno=%d count=%d' %
                          (outcome, number if isinstance(number, int) else 0, len(self.retained_runtimes)),
                          file=sys.stderr)
                except OSError:
                    pass
            self.runtime = None
        self.phase, self.entry = 'idle', None
        self.cleanup_stage = 'none'
        self.touch_action = None
        return True
