#!/usr/bin/env python3
"""Root-only fixed Goodix GT911 bind/unbind helper; no general sysfs API.

Version 1 config pins a kernel device name (e.g. 13-005d). Version 2 pins an
absolute /sys/firmware/devicetree/base/... touch_node and a four-digit
touch_address (005d or 0014), independent of Linux I2C bus numbering.
resolve_touch_device() is the shared read-only Python API for readers/helpers;
it inspects existing kernel metadata only, never probes the I2C bus.

The only CLI is `hybrid_touch.py bind` or `hybrid_touch.py unbind`. The parent
calls bind AFTER CLAIM has handed the I2C MUX to Linux, and calls unbind BEFORE
returning ownership to ESP. This helper cannot itself verify protocol CLAIM.
It never toggles GPIO/reset/MUX, scans I2C, runs commands, or opens input devices.

Deployment must install this file root-owned and non-writable by other users;
sudoers must permit ONLY the two exact /usr/bin/python3 -I <installed-file>
bind|unbind commands. No config/path/env override is exposed on the CLI.
The parent must ALSO impose a subprocess deadline: a blocked kernel sysfs write
cannot be interrupted by this module's polling deadline (nor necessarily by
SIGKILL if a kernel task is in uninterruptible sleep).
"""
import json
import math
import os
import posixpath
import re
import stat
import sys
import time

CONFIG_PATH = '/etc/mixos/display-hardware.json'
DEVICE_ROOT = '/sys/bus/i2c/devices'
DRIVER_PATH = '/sys/bus/i2c/drivers/Goodix-TS'
DT_ROOT = '/sys/firmware/devicetree/base'
INPUT_NAME = b'Goodix Capacitive TouchScreen'
DEVICE_RE = re.compile(r'[0-9]+-(?:005d|0014)\Z')
POLL_INTERVAL = 0.05
# The fixed sudo command kills the entire helper at 2s. Finish ordinary
# readiness failures earlier so the parent can verify detach, not mistake a
# harmless missing input for an interrupted, possibly blocked kernel write.
VERIFY_TIMEOUT = 1.5


class TouchError(RuntimeError):
    pass


def _trusted(info, directory=False):
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind_ok or info.st_uid != 0 or info.st_mode & 0o022:
        raise TouchError('hardware configuration must be root-owned and not writable by others')


class HardwareFS:
    """Injectable read/control boundary; its default implementation uses Linux."""
    def __init__(self, os_api=None):
        self.os = os if os_api is None else os_api

    def _read_fd(self, fd, limit):
        data = bytearray()
        while len(data) <= limit:
            part = self.os.read(fd, min(4096, limit + 1 - len(data)))
            if not part:
                break
            data.extend(part)
        if len(data) > limit:
            raise TouchError('oversized hardware metadata')
        return bytes(data)

    def read_config(self):
        o = self.os
        flags = o.O_RDONLY | o.O_DIRECTORY | o.O_NOFOLLOW | o.O_CLOEXEC
        fd = o.open('/', flags)
        try:
            _trusted(o.fstat(fd), directory=True)
            # Pin and verify EVERY directory, not just the final JSON file.
            for name in ('etc', 'mixos'):
                child = o.open(name, flags, dir_fd=fd)
                o.close(fd)
                fd = child
                _trusted(o.fstat(fd), directory=True)
            handle = o.open('display-hardware.json', o.O_RDONLY | o.O_NOFOLLOW |
                            o.O_CLOEXEC | o.O_NONBLOCK, dir_fd=fd)
            try:
                _trusted(o.fstat(handle))
                return self._read_fd(handle, 4096)
            finally:
                o.close(handle)
        finally:
            o.close(fd)

    def _read_node(self, path, limit=4096):
        handle = self.os.open(path, self.os.O_RDONLY | self.os.O_NOFOLLOW |
                              self.os.O_CLOEXEC | self.os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(self.os.fstat(handle).st_mode):
                raise TouchError('expected a regular sysfs attribute')
            return self._read_fd(handle, limit)
        finally:
            self.os.close(handle)

    def _device_path(self, device):
        if not DEVICE_RE.fullmatch(device):
            raise TouchError('unreviewed I2C device address')
        # Bus device symlinks are kernel-created and intentionally allowed.
        path = self.os.path.realpath(DEVICE_ROOT + '/' + device)
        if (not path.startswith('/sys/devices/') or posixpath.basename(path) != device or
                not self.os.path.isdir(path)):
            raise TouchError('I2C device does not resolve inside kernel devices')
        return path

    def device_names(self):
        """List instantiated kernel devices, without opening any I2C bus."""
        names = self.os.listdir(DEVICE_ROOT)
        if len(names) > 4096:
            raise TouchError('too many I2C device entries')
        return [name for name in names if DEVICE_RE.fullmatch(name)]

    def touch_node(self, device):
        """Return the canonical device-tree identity of an existing I2C device."""
        link = self._device_path(device) + '/of_node'
        if not stat.S_ISLNK(self.os.lstat(link).st_mode):
            raise TouchError('unexpected non-symlink device-tree identity')
        path = self.os.path.realpath(link)
        if not path.startswith(DT_ROOT + '/') or not self.os.path.isdir(path):
            raise TouchError('device-tree identity is outside kernel device tree or missing')
        return path

    def compatible(self, device):
        path = self.os.path.realpath(self._device_path(device) + '/of_node/compatible')
        if not path.startswith(DT_ROOT + '/'):
            raise TouchError('device-tree compatible is outside kernel device tree')
        return self._read_node(path)

    def driver(self, device):
        path = self._device_path(device) + '/driver'
        try:
            info = self.os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISLNK(info.st_mode):
            raise TouchError('unexpected non-symlink I2C driver attribute')
        return self.os.path.realpath(path)

    def input_present(self, device):
        # Never accept an unrelated Goodix input from another I2C device.
        root = self._device_path(device) + '/input'
        try:
            inputs = self.os.listdir(root)
        except FileNotFoundError:
            return False
        if len(inputs) > 256:
            raise TouchError('too many input children')
        for name in inputs:
            if not re.fullmatch(r'input[0-9]+', name):
                continue
            path = root + '/' + name
            if self.os.path.realpath(path) != path:
                raise TouchError('redirected device input directory')
            try:
                input_name = self._read_node(path + '/name').rstrip(b'\n')
                # Older Goodix drivers use the bare label; the deployed 6.18
                # driver prefixes it with dev_name(). Accept only this exact
                # configured device, never an arbitrary prefix or substring.
                if input_name not in (INPUT_NAME, device.encode('ascii') + b' ' + INPUT_NAME):
                    continue
                events = self.os.listdir(path)
                if len(events) > 256:
                    raise TouchError('too many input event children')
                for event in events:
                    if not re.fullmatch(r'event[0-9]+', event):
                        continue
                    event_path = path + '/' + event
                    if self.os.path.realpath(event_path) != event_path:
                        raise TouchError('redirected input event directory')
                    if self.os.path.realpath('/sys/class/input/' + event) != event_path:
                        continue
                    dev = self._read_node(event_path + '/dev').strip()
                    if not re.fullmatch(rb'13:[0-9]+', dev):
                        continue
                    # A sysfs input without its actual evdev node is not ready.
                    # lstat only: never open/read/inject events or follow /dev links.
                    info = self.os.lstat('/dev/input/' + event)
                    major, minor = (int(part) for part in dev.split(b':'))
                    if (stat.S_ISCHR(info.st_mode) and self.os.major(info.st_rdev) == major and
                            self.os.minor(info.st_rdev) == minor):
                        return True
            except FileNotFoundError:
                # Normal while a probe/udev creation or unbind is in progress.
                continue
        return False

    def write_control(self, action, device):
        if action not in ('bind', 'unbind') or not DEVICE_RE.fullmatch(device):
            raise TouchError('invalid fixed touch operation')
        handle = self.os.open(DRIVER_PATH + '/' + action,
                              self.os.O_WRONLY | self.os.O_NOFOLLOW | self.os.O_CLOEXEC)
        try:
            data = device.encode('ascii')
            if self.os.write(handle, data) != len(data):
                raise TouchError('short Goodix control write')
        finally:
            self.os.close(handle)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TouchError('duplicate hardware configuration key')
        result[key] = value
    return result


def _resolve_node(fs, node, address):
    matches = []
    # This enumerates already-instantiated sysfs entries, not electrical I2C
    # addresses. Never infer identity from compatible/name or a unique Goodix.
    for device in fs.device_names():
        if not DEVICE_RE.fullmatch(device) or device.split('-')[1] != address:
            continue
        try:
            actual_node = fs.touch_node(device)
        except FileNotFoundError:
            # Non-DT devices have no of_node; disappearance is also harmless
            # here, since a missing identity can never authorize a control write.
            continue
        if actual_node == node:
            matches.append(device)
    if not matches:
        raise TouchError('configured touch device-tree identity has no matching I2C device')
    if len(matches) != 1:
        raise TouchError('configured touch device-tree identity is ambiguous')
    return matches[0]


def load_config(fs):
    """Read trusted v1/v2 config and return its exact current I2C device name.

    V1 stays pinned to touch_device and never falls back to another bus. V2
    requires both touch_node (canonical absolute path below DT_ROOT) and
    touch_address (exactly "005d" or "0014"). Use resolve_touch_device() for
    the public reader API, which additionally verifies GT911 compatibility.
    """
    try:
        config = json.loads(fs.read_config().decode('utf-8'), object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError) as exc:
        raise TouchError('invalid hardware configuration JSON') from exc
    if not isinstance(config, dict) or type(config.get('version')) is not int:
        raise TouchError('expected hardware configuration version 1 or 2')
    if config['version'] == 1:
        if (set(config) != {'version', 'touch_device'} or
                not isinstance(config['touch_device'], str) or
                not DEVICE_RE.fullmatch(config['touch_device'])):
            raise TouchError('expected version 1 and one reviewed GT911 I2C address')
        return config['touch_device']
    if config['version'] != 2 or set(config) != {'version', 'touch_node', 'touch_address'}:
        raise TouchError('expected version 2 with touch_node and touch_address')
    node, address = config['touch_node'], config['touch_address']
    if not isinstance(address, str) or address not in ('005d', '0014'):
        raise TouchError('touch_address must be exactly 005d or 0014')
    if (not isinstance(node, str) or not node.startswith(DT_ROOT + '/') or
            len(node) > 2048 or posixpath.normpath(node) != node or
            not re.fullmatch(r'[A-Za-z0-9,._+@/-]+', node[len(DT_ROOT) + 1:])):
        raise TouchError('touch_node must be a canonical absolute kernel device-tree path')
    return _resolve_node(fs, node, address)


def resolve_touch_device(*, fs=None):
    """Return the configured, verified GT911 name, e.g. ``15-005d``.

    Read-only and usable without root: only root-owned configuration and
    existing sysfs/device-tree metadata are read. No driver/input readiness is
    required, so it also works while the device is unbound. Re-resolve rather
    than cache the name across reboots or device removal. Missing, ambiguous,
    untrusted or incompatible identities raise TouchError/OSError; there is no
    discovery fallback, I2C probe, MUX/reset change or input-device access.
    ``fs`` is a Python-only injectable HardwareFS boundary, not a CLI option.
    """
    fs = HardwareFS() if fs is None else fs
    device = load_config(fs)
    if b'goodix,gt911' not in fs.compatible(device).split(b'\x00'):
        raise TouchError('configured I2C device is not compatible with goodix,gt911')
    return device


def ensure_touch(action, *, fs=None, clock=time.monotonic, sleep=time.sleep,
                 timeout=VERIFY_TIMEOUT, euid=None):
    """Return True only for verified state; otherwise raise TouchError/OSError.

    fs, clock, sleep and euid are Python-only test seams, never CLI options.
    bind is idempotent only when this device has the fixed driver AND its input.
    unbind is idempotent when no driver is bound; after a write it also checks
    that the expected input disappears.
    """
    if action not in ('bind', 'unbind'):
        raise TouchError('only bind or unbind is permitted')
    uid = os.geteuid() if euid is None else euid
    if uid != 0:
        raise TouchError('touch helper requires root')
    if not math.isfinite(timeout) or not 0 < timeout <= 10:
        raise TouchError('touch deadline must be in (0, 10] seconds')
    deadline = clock() + timeout

    def require_time():
        if clock() >= deadline:
            raise TouchError('Goodix %s state was not verified before deadline' % action)

    fs = HardwareFS() if fs is None else fs
    device = resolve_touch_device(fs=fs)

    def driver():
        current = fs.driver(device)
        if current not in (None, DRIVER_PATH):
            raise TouchError('configured touch device is bound to another driver')
        return current

    current = driver()
    require_time()
    if action == 'unbind' and current is None:
        # No kernel driver means Linux is no longer polling this device. A
        # stale udev/input view is not a reason to write an unrelated control.
        return True
    if (action == 'bind' and current is None) or (action == 'unbind' and current is not None):
        fs.write_control(action, device)
    for _ in range(math.ceil(timeout / POLL_INTERVAL) + 1):
        require_time()
        current = driver()
        if action == 'bind':
            verified = current == DRIVER_PATH and fs.input_present(device)
        else:
            verified = current is None and not fs.input_present(device)
        require_time()  # A slow read/write completing after the deadline is not READY.
        if verified:
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(POLL_INTERVAL, remaining))
    raise TouchError('Goodix %s state was not verified before deadline' % action)


def main(argv=None, **test_options):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ('bind', 'unbind'):
        print('hybrid_touch: expected exactly bind or unbind', file=sys.stderr)
        return 2
    try:
        ensure_touch(args[0], **test_options)
        return 0
    except (OSError, TouchError, ValueError) as exc:
        print('hybrid_touch: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
