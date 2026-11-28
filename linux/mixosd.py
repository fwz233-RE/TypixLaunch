#!/usr/bin/env python3
"""Unprivileged, single-threaded MixOS host. No third-party runtime dependency."""
import argparse
from collections import deque
from dataclasses import dataclass
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import signal
import struct
import subprocess
import sys
import time
import stat

import netctl
from desktop_catalog import DesktopCatalog, CatalogEntry, APPROVED_GRAPHICAL
from hybrid_controls import ControlWorker, PENDING as CONTROLS_PENDING, percentages
from hybrid_fan import FanController, FAN_MODE_COUNT
from hybrid_icons import IconWorker, PENDING as ICON_PENDING
from protocol import (Channel as C, Type as T, Frame, Decoder, ReceiveEpoch, Credit,
                      APP_ICON_BYTES, APP_ICON_CHUNK, APP_ICON_HEADER,
                      app_list, app_identity, unpack_app_identity,
                      unpack_app_open, newer)

TX_LIMIT = 16384
INPUT_LIMIT = 4096
DATA_HIGH_WATER = 8192
# One credit window per loop iteration. A single 512-byte read per pass made a
# full-screen redraw arrive in visible bands; draining the window keeps a TUI
# repaint inside one frame.
PTY_READS_PER_PASS = 8
SERIAL_WRITE_BUDGET = 8192
# Legacy terminal OPEN exposes only the generic interactive shell.
APP_NAMES = ('shell',)
NETCTL_HELPER = str(Path(__file__).resolve().parent / 'netctl.py')
NET_TIMEOUTS = {
    # Scan's 16-second budget plus helper overhead/kill grace must fit within
    # the device's 20-second NET request deadline, even on helper failure.
    T.NET_SCAN: 17.0,
    T.NET_CONNECT: 50.0,
    T.NET_FORGET: 10.0,
    'state': 12.0,
}
STATE_REFRESH = 10.0
WIFI_STATE_MAX_AGE = 15.0
WIFI_SAMPLE_MAX_GAP = 6.0
CONTROLS_POLL_ACTIVE = 1.0
CONTROLS_POLL_IDLE = 5.0
IDLE_SELECT_MAX = 1.0
ACTIVE_POLL_INTERVAL = 0.02
NET_POLL_INTERVAL = 0.05



# Hybrid application policy. The registry is deliberately independent of a desktop
# environment: only fixed launch vectors below may be exposed to the ESP.
APP_MAX = 128
APP_ROOTS = ('/usr/local/share/mixos/applications', '/usr/share/applications')
# Adding a graphical program requires code review, never a desktop-file command.
_GRAPHICAL_LAUNCHERS = APPROVED_GRAPHICAL


def safe_regular(path, executable=False):
    path = Path(path)
    try:
        if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
            return False
        info = path.stat()
        return (stat.S_ISREG(info.st_mode) and
                (not executable or (os.access(path, os.X_OK) and
                 (os.name == 'nt' or info.st_mode & 0o111))))
    except OSError:
        return False


def bounded_file(path, limit):
    if not safe_regular(path):
        raise ValueError('file must be regular and not a symlink')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                 getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('file is oversized or not regular')
        data = stream.read(limit + 1)
    if len(data) > limit or b'\0' in data:
        raise ValueError('file is oversized or contains NUL')
    return data.decode('utf-8')


@dataclass(frozen=True)
class AppEntry:
    id: str
    title: str
    icon: int = 0
    cols: int = 80
    rows: int = 28
    mode: int = 0
    argv: tuple = ()


class DesktopRegistry:
    """Production Linux menu: installed GUI apps, never homepage terminal apps."""
    def __init__(self, roots=APP_ROOTS, *, catalog=None, graphical_enabled=True):
        self.catalog = catalog if catalog is not None else DesktopCatalog(roots)
        self.graphical_enabled = bool(graphical_enabled)
        self.generation, self.entries = 1, ()

    def refresh(self):
        if not self.graphical_enabled:
            # A CM4/default profile has no reviewed DRM handoff. Do not publish
            # GUI entries that can only remain on the ESP “Loading” surface and
            # then fail at OPEN; the launcher must describe what this profile can
            # actually start.
            self.generation, self.entries = 1, ()
            return self.entries
        ordered = tuple(self.catalog.refresh())[:APP_MAX]
        if any(not isinstance(e, CatalogEntry) or e.mode != 1 for e in ordered):
            raise ValueError('catalog contains an invalid system desktop record')
        # Bind executable/desktop metadata and icon identity, not just captions.
        signature = b''.join(app_list(1, ordered)) + repr(ordered).encode('utf-8')
        self.generation = int.from_bytes(hashlib.sha256(signature).digest()[:4], 'little') or 1
        self.entries = ordered
        return self.entries

    def entry(self, identifier, generation):
        if generation != self.generation:
            return None
        entry = next((e for e in self.entries if e.id == identifier and e.mode == 1), None)
        return entry if entry is not None and self.catalog.validate_launch_entry(entry) else None


def signal_group(proc, sig):
    if proc is not None:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass


def stop_group(proc):
    """Reap the leader AND kill remaining group members, even after leader exit."""
    if proc is None:
        return
    signal_group(proc, signal.SIGTERM)
    signal_group(proc, signal.SIGCONT)
    try:
        proc.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        pass
    signal_group(proc, signal.SIGKILL)
    proc.wait(timeout=1)


from hybrid_display import DisplaySupervisor


class QueueFull(Exception):
    pass


class WriteQueue:
    def __init__(self, limit=TX_LIMIT):
        self.parts = deque()
        self.size = 0
        self.limit = limit

    def put(self, data):
        if self.size + len(data) > self.limit:
            raise QueueFull('bounded queue exhausted')
        if data:
            self.parts.append(bytes(data))
            self.size += len(data)

    def flush(self, writer, budget=4096):
        while self.parts and budget > 0:
            part = self.parts[0]
            try:
                count = writer(part[:budget])
            except (BlockingIOError, InterruptedError):
                return
            if count <= 0:
                raise OSError('zero-length write/disconnected')
            if count > min(len(part), budget):
                raise OSError('invalid write result')
            budget -= count
            self.size -= count
            if count == len(part):
                self.parts.popleft()
            else:
                self.parts[0] = part[count:]


class HostMetrics:
    def __init__(self, clock=time.monotonic, fan=None):
        self.clock = clock
        self.fan = fan
        self.previous = None
        self.wifi = None
        self.address = ''
        self.wifi_interface = None
        self.wifi_state_at = None
        self.wifi_counter = None
        self.wifi_counter_at = None
        self.wifi_link = None
        self.last_sample_at = None

    def _reset_wifi_counter(self):
        self.wifi_counter = None
        self.wifi_counter_at = None
        self.wifi_link = None

    @staticmethod
    def _bounded_ssid(value):
        """Limit the SSID by UTF-8 bytes before JSON escaping it."""
        return str(value).encode('utf-8', 'replace')[:netctl.SSID_MAX].decode('utf-8', 'ignore')

    def report_network(self, state, address, observed_at=None):
        """Publish asynchronous NetworkManager identity, never rate samples.

        The helper records its observation time before the separate IP query.
        Both processes use Linux's system-wide monotonic clock.
        """
        now = self.clock()
        at = now if observed_at is None else observed_at
        if (type(at) not in (int, float) or not math.isfinite(at) or
                not math.isfinite(now) or not 0 <= now - at <= WIFI_STATE_MAX_AGE):
            state, address = None, ''
        if not isinstance(state, dict):
            self.wifi = None
            self.wifi_interface = None
            self.wifi_state_at = None
            self._reset_wifi_counter()
        else:
            state = dict(state)
            if self.wifi_state_at is not None and at < self.wifi_state_at:
                self.wifi_state_at = None
                self._reset_wifi_counter()
                return
            connected = bool(state.get('connected'))
            interface = state.get('interface')
            if not netctl._valid_interface(interface):
                interface = None
            changed = (self.wifi is None or
                       connected != bool(self.wifi.get('connected')) or
                       interface != self.wifi_interface or
                       state.get('ssid', '') != self.wifi.get('ssid', ''))
            fresh = (self.wifi_state_at is not None and
                     0 <= now - self.wifi_state_at <= WIFI_STATE_MAX_AGE)
            clock_regressed = (self.last_sample_at is not None and
                               (not math.isfinite(self.last_sample_at) or now < self.last_sample_at))
            self.wifi = state
            self.wifi_interface = interface
            self.wifi_state_at = at
            if not connected or interface is None or changed or not fresh or clock_regressed:
                self._reset_wifi_counter()
        self.address = address or ''

    @staticmethod
    def _timezone_offset_min(timestamp):
        # Linux caches timezone rules in this long-lived process. Reload them
        # after an operator changes /etc/localtime (or the process's TZ), then
        # use the offset for the SAME instant as time_s, including DST changes.
        if hasattr(time, 'tzset'):
            time.tzset()
        local = time.localtime(timestamp)
        seconds = getattr(local, 'tm_gmtoff', None)
        if seconds is None:  # Portable host tests on platforms without tm_gmtoff.
            seconds = -(time.altzone if (time.daylight and local.tm_isdst > 0) else time.timezone)
        # Current civil zones span UTC-12 through UTC+14, with minute precision.
        # Unsupported configuration stays unknown, never clamped to a fake zone.
        if seconds % 60 or not -720 * 60 <= seconds <= 840 * 60:
            return None
        return int(seconds // 60)

    def _sample_wifi_rate(self, now, wifi):
        """Add a rate only after two valid, recent kernel samples."""
        if (not wifi['connected'] or self.wifi_interface is None or
                self.wifi_state_at is None or not math.isfinite(now) or
                not 0 <= now - self.wifi_state_at <= WIFI_STATE_MAX_AGE):
            self._reset_wifi_counter()
            return
        identity = netctl._interface_link(self.wifi_interface)
        if identity is None:
            self._reset_wifi_counter()
            return
        rx = netctl._interface_bytes(self.wifi_interface, 'rx')
        # Recheck carrier/index/change count to reject link replacement or a
        # reconnect during the read. No NetworkManager process runs here.
        if (type(rx) is not int or not 0 <= rx <= 0xffffffffffffffff or
                netctl._interface_link(self.wifi_interface) != identity):
            self._reset_wifi_counter()
            return
        previous, previous_at, previous_link = (self.wifi_counter,
                                               self.wifi_counter_at, self.wifi_link)
        self.wifi_counter, self.wifi_counter_at, self.wifi_link = rx, now, identity
        if (previous is None or previous_at is None or previous_link != identity or
                rx < previous or not 0 < now - previous_at <= WIFI_SAMPLE_MAX_GAP):
            return
        rate = (rx - previous) / (now - previous_at)
        if math.isfinite(rate) and rate <= 3.4028234663852886e38:
            wifi['rx_bps'] = round(rate, 1)

    @staticmethod
    def _read_temp_c():
        try:
            raw = int(Path('/sys/class/thermal/thermal_zone0/temp').read_text().strip())
            if -40000 <= raw <= 150000:
                return round(raw / 1000.0, 1)
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def _read_cpu_mhz():
        try:
            khz = int(Path('/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq').read_text().strip())
            if 0 < khz <= 20000000:
                return int(round(khz / 1000.0))
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def _read_fan():
        hwmon = Path('/sys/class/hwmon')
        try:
            if not hwmon.is_dir():
                return None, None
            entries = sorted(hwmon.iterdir())
        except OSError:
            return None, None
        preferred = []
        fallback = []
        for entry in entries:
            try:
                name = (entry / 'name').read_text().strip().lower()
            except OSError:
                continue
            if name in ('pwmfan', 'emc2301'):
                preferred.append(entry)
            else:
                fallback.append(entry)
        for entry in preferred + fallback:
            rpm = pwm = None
            try:
                val = int((entry / 'fan1_input').read_text().strip())
                if 0 <= val <= 50000:
                    rpm = val
            except (OSError, ValueError):
                pass
            try:
                val = int((entry / 'pwm1').read_text().strip())
                if 0 <= val <= 255:
                    pwm = val
            except (OSError, ValueError):
                pass
            if rpm is not None or pwm is not None:
                return rpm, pwm
        return None, None

    def sample(self):
        now = self.clock()
        if (not math.isfinite(now) or (self.last_sample_at is not None and
                (not math.isfinite(self.last_sample_at) or now <= self.last_sample_at))):
            self._reset_wifi_counter()
            # A backwards clock invalidates the cached observation age too.
            self.wifi_state_at = None
        self.last_sample_at = now
        result = dict(uptime_s=None, cpu_pct=None, mem_used_kib=None,
                      mem_total_kib=None, temp_c=None)
        try:
            result['uptime_s'] = float(Path('/proc/uptime').read_text().split()[0])
            ticks = list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
            total, idle = sum(ticks), ticks[3] + ticks[4]
            if self.previous:
                dt, di = total - self.previous[0], idle - self.previous[1]
                if dt > 0:
                    result['cpu_pct'] = round(max(0, min(100, 100 * (dt - di) / dt)), 2)
            self.previous = total, idle
            mem = {line.split(':')[0]: int(line.split()[1])
                   for line in Path('/proc/meminfo').read_text().splitlines()}
            result['mem_total_kib'] = mem['MemTotal']
            result['mem_used_kib'] = mem['MemTotal'] - mem['MemAvailable']
        except (OSError, ValueError, IndexError, KeyError):
            pass
        result['temp_c'] = self._read_temp_c()
        cpu_mhz = self._read_cpu_mhz()
        if cpu_mhz is not None:
            result['cpu_mhz'] = cpu_mhz
        fan_rpm, fan_pwm = self._read_fan()
        if fan_rpm is not None:
            result['fan_rpm'] = fan_rpm
        if fan_pwm is not None:
            result['fan_pwm'] = fan_pwm
        if self.fan is not None:
            result['fan_mode'] = self.fan.mode
        # An absent report stays unknown rather than inventing a disconnected radio.
        if self.wifi is not None:
            wifi = dict(connected=bool(self.wifi.get('connected')),
                        ssid=self._bounded_ssid(self.wifi.get('ssid', '')),
                        signal=self.wifi.get('signal'))
            self._sample_wifi_rate(now, wifi)
            result['wifi'] = wifi
        if self.address:
            result['ip'] = self.address
        result['time_s'] = int(time.time())
        result['tz_offset_min'] = self._timezone_offset_min(result['time_s'])
        return result


class NetWorker:
    """Runs one bounded netctl helper at a time as a non-blocking child.

    nmcli can take tens of seconds. Doing that inline would stop the heartbeat
    and drop the link, so the helper is a separate process and the event loop
    keeps running. The request travels on stdin rather than argv, so a Wi-Fi
    passphrase never appears in the process table.
    """

    def __init__(self, clock=time.monotonic, spawn=None):
        self.clock = clock
        self._spawn = spawn or self._default_spawn
        self.proc = None
        self.kind = None
        self.session = 0
        self.deadline = 0.0

    @staticmethod
    def _default_spawn():
        return subprocess.Popen(
            [sys.executable, NETCTL_HELPER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)

    def busy(self):
        return self.proc is not None

    def start(self, kind, session, request, timeout):
        if self.busy():
            return False
        try:
            self.proc = self._spawn()
            self.proc.stdin.write(json.dumps(request).encode('utf-8'))
            self.proc.stdin.close()
        except (OSError, ValueError):
            self._discard()
            return False
        self.kind, self.session, self.deadline = kind, session, self.clock() + timeout
        return True

    def _discard(self):
        if self.proc is not None:
            for closer in (self.proc.stdin, self.proc.stdout):
                try:
                    if closer:
                        closer.close()
                except OSError:
                    pass
            try:
                stop_group(self.proc)
            except (OSError, subprocess.SubprocessError):
                pass
        self.proc = None
        self.kind = None
        self.session = 0

    def poll(self):
        """Returns (kind, session, answer) exactly once per finished request."""
        if not self.busy():
            return None
        finished = self.proc.poll() is not None
        if not finished and self.clock() < self.deadline:
            return None
        kind, session = self.kind, self.session
        if not finished:
            answer = {'ok': False, 'error': 'network request timed out'}
        else:
            try:
                raw = self.proc.stdout.read() or b''
                answer = json.loads(raw.decode('utf-8'))
                if not isinstance(answer, dict):
                    raise ValueError('helper answer is not an object')
            except (OSError, ValueError, UnicodeDecodeError):
                answer = {'ok': False, 'error': 'network helper returned nothing usable'}
        self._discard()
        return kind, session, answer

    def close(self):
        self._discard()


class HashJob:
    """Fixed 64 MiB example, incremental 64 KiB chunks; never accepts a path."""
    BLOCK = (b'MixOS fixed sha256 example\n' * 2521)[:65536]
    STEPS = 1024

    def __init__(self, session):
        self.session = session
        self.hash = hashlib.sha256()
        self.step = 0
        self.reported = -1

    def advance(self):
        self.hash.update(self.BLOCK)
        self.step += 1
        return self.step * 100 // self.STEPS


class Link:
    """Protocol state independent of the OS; all queues are bounded."""
    def __init__(self, shell_factory, metrics=None, clock=time.monotonic, net=None,
                 registry=None, display=None, icons=None, controls=None, fan=None):
        self.shell_factory = shell_factory
        self.fan = fan
        self.metrics = metrics or HostMetrics(clock=clock, fan=fan)
        if metrics is not None and fan is not None:
            self.metrics.fan = fan
        self.clock = clock
        self.net = net if net is not None else NetWorker(clock=clock)
        self.registry = registry or DesktopRegistry()
        self.icons = icons if icons is not None else IconWorker()
        self.icon_pending = None
        self.controls = controls if controls is not None else ControlWorker()
        self.controls_request = 0
        self.controls_values = self.controls_work = self.controls_payload = None
        self.controls_status = 0
        self.controls_dirty = False
        self.controls_next_poll = 0.0
        self.display_prepared = False
        self.display = display or DisplaySupervisor(clock=clock)
        self.list_pending = deque()
        self.list_request = 0
        self.list_last_request = 0
        self.close_barrier = False
        self.pending_open = None
        self.pending_claim = None
        self.pending_yield = None
        self.handoff_id = 0
        self.handoff_resumed = False
        self.display_caps = False
        self.retained_desktop = None
        self.detaching_desktop = False
        self.pending_stop = None
        self.orphan_cleanup = False
        self.display_failure_reported = False
        self.claimed = False
        self.last_stopped = None
        self.last_closed_session = 0
        self.app_session = 0
        self.app_identity = None
        self.app_entry = None
        self.registry.refresh()
        self.decoder = Decoder()
        self.rx = ReceiveEpoch()
        self.sequence = 0
        self.tx = WriteQueue()
        self.input = WriteQueue(INPUT_LIMIT)
        self.credit = Credit()
        self.session = 0
        self.shell = None
        self.job = None
        self.last_rx = self.last_ping = clock()
        self.last_status = -10.0
        self.next_state_refresh = 0.0

    def close_session(self):
        if self.shell is not None:
            self.shell.close()
        self.shell = None
        self.session = 0
        self.input = WriteQueue(INPUT_LIMIT)
        self.credit = Credit()

    def _stop_app(self, kind, identity, frame_session):
        if (frame_session, identity) != (self.app_session, self.app_identity):
            raise ValueError('application session or identity mismatch')
        graphical = self.app_entry.mode == 1
        if graphical:
            self.pending_stop = (kind, identity, frame_session)
            if self.display.stop() is False:
                return
            try:
                print('mixosd: release verified session=%d runtime_retained=%d' %
                      (frame_session, len(getattr(self.display, 'retained_runtimes', ()))),
                      file=sys.stderr)
            except OSError:
                pass  # Optional journal output cannot invalidate verified release.
        self.pending_stop = None
        self.close_session()
        self.last_stopped = (frame_session, identity, graphical)
        if not graphical:
            self.last_closed_session = frame_session
        self.app_session, self.app_identity, self.app_entry = 0, None, None
        self.pending_open = self.pending_claim = self.pending_yield = None
        self.handoff_id, self.handoff_resumed = 0, False
        self.claimed = False
        self.close_barrier = True
        response = T.DISPLAY_RELEASED if kind == T.DISPLAY_RELEASE else T.APP_STOPPED
        self.send(C.APP, response, frame_session, app_identity(*identity))

    def _app_error(self, frame, reason):
        self.error(frame, reason)

    def _pump_list(self):
        # Reserve room for heartbeat and stop replies. The app list itself is
        # at most 32 payloads; a slow UART does not enqueue an unbounded list.
        for _ in range(2):
            if not self.list_pending or self.tx.size + 540 > min(DATA_HIGH_WATER, self.tx.limit):
                break
            self.send(C.APP, T.APP_LIST, self.list_request, self.list_pending.popleft())

    def _set_controls(self, frame):
        if len(frame.payload) != 2:
            raise ValueError('invalid shared controls')
        values = percentages(*frame.payload)
        if frame.session == self.controls_request:
            if frame.payload != self.controls_payload:
                raise ValueError('controls request changed identity')
            return
        self.controls_request, self.controls_values = frame.session, values
        self.controls_payload = frame.payload
        self.controls_dirty, self.controls_status = True, 0

    def _poll_controls(self, now):
        result = self.controls.poll()
        if result is not CONTROLS_PENDING:
            token, values, error = result
            current = (self.rx.epoch, self.controls_request)
            if token == current and self.controls_request:
                self.controls_work = None
                self.controls_status = int(error is not None)
                if values is not None:
                    self.controls_values = values
                if error:
                    print('mixosd: shared controls failed: ' + error, file=sys.stderr)
                self.send(C.APP, T.CONTROLS_STATE, self.controls_request,
                          bytes((*self.controls_values, self.controls_status)))
                interval = (CONTROLS_POLL_IDLE
                            if not self.controls_status and getattr(self.display, 'phase', None) == 'idle'
                            else CONTROLS_POLL_ACTIVE)
                self.controls_next_poll = now + interval
        if self.controls_request and self.controls_values is not None:
            token = (self.rx.epoch, self.controls_request)
            if self.controls_dirty:
                if self.controls.start(token, self.controls_values):
                    self.controls_work = token
                    self.controls_dirty = False
            elif self.controls_work is None and now >= self.controls_next_poll:
                if self.controls.start(token):
                    self.controls_work = token

    def _handle_icon(self, frame):
        if len(frame.payload) != APP_ICON_HEADER.size:
            raise ValueError('invalid icon request')
        generation, index, offset = APP_ICON_HEADER.unpack(frame.payload)
        if (generation != self.registry.generation or index >= len(self.registry.entries) or
                offset >= APP_ICON_BYTES or offset % APP_ICON_CHUNK):
            raise ValueError('stale or invalid icon request')
        if self.app_session or self.pending_open:
            raise ValueError('icons are available only in the launcher')
        self.icon_pending = frame  # Exactly one pending chunk; no growing queue.

    def _pump_icon(self):
        frame = self.icon_pending
        if frame is None or self.tx.size + 540 > min(DATA_HIGH_WATER, self.tx.limit):
            return
        generation, index, offset = APP_ICON_HEADER.unpack(frame.payload)
        if (generation != self.registry.generation or index >= len(self.registry.entries) or
                self.app_session):
            self.icon_pending = None
            return
        try:
            data = self.icons.request(generation, self.registry.entries[index])
        except (OSError, ValueError, RuntimeError, ImportError):
            data = None
        if data is ICON_PENDING:
            return
        valid = isinstance(data, bytes) and len(data) == APP_ICON_BYTES
        payload = frame.payload + bytes((0 if valid else 1,))
        if valid:
            payload += data[offset:offset + APP_ICON_CHUNK]
        self.send(C.APP, T.APP_ICON_DATA, frame.session, payload)
        self.icon_pending = None

    def _can_open(self, session):
        if self.close_barrier and not self.tx.size:
            self.close_barrier = False
        return (not self.orphan_cleanup and not self.session and not self.app_session and not self.close_barrier and
                getattr(self.display, 'phase', 'idle') == 'idle' and
                session != self.last_closed_session and
                (not self.last_stopped or session != self.last_stopped[0]))

    def _handle_app(self, f):
        try:
            if f.type == T.DISPLAY_CAPS_QUERY:
                if f.session or f.payload != b'\x01':
                    raise ValueError('invalid display capability query')
                self.send(C.APP, T.DISPLAY_CAPS, payload=b'\x01')
                self.display_caps = True
                return True
            if not f.session:
                raise ValueError('nonzero application/request session required')
            if f.type == T.APP_LIST_REQUEST:
                if f.payload or self.list_pending or f.session == self.list_last_request:
                    raise ValueError('invalid, duplicate or busy list request')
                self.registry.refresh()
                self.icon_pending = None
                self.icons.invalidate()
                self.list_pending = deque(app_list(self.registry.generation, self.registry.entries))
                self.list_last_request = self.list_request = f.session
                self._pump_list()
            elif f.type == T.CONTROLS_SET:
                self._set_controls(f)
            elif f.type == T.FAN_MODE_SET:
                if len(f.payload) != 1 or not 0 <= f.payload[0] < FAN_MODE_COUNT:
                    raise ValueError('invalid fan mode')
                if self.fan is None:
                    self.send(C.APP, T.FAN_MODE_STATE, f.session, bytes((f.payload[0], 1)))
                else:
                    mode, ok = self.fan.set_mode(f.payload[0])
                    self.send(C.APP, T.FAN_MODE_STATE, f.session, bytes((mode, 0 if ok else 1)))
            elif f.type == T.APP_ICON_REQUEST:
                self._handle_icon(f)
            elif f.type == T.APP_OPEN:
                self.icon_pending = None
                generation, cols, rows, identifier = unpack_app_open(f.payload)
                if self.retained_desktop is not None:
                    entry = self.retained_desktop
                    if (self.detaching_desktop or
                            identifier != entry.id or generation != self.registry.generation or
                            self.registry.entry(identifier, generation) != entry):
                        raise ValueError('retained desktop is not ready or identity changed')
                    self.retained_desktop = None
                    self.app_entry, self.app_identity = entry, (generation, identifier)
                    self.app_session = self.session = f.session
                    self.display.keepalive = True
                    self.display_prepared = True
                    self.controls_next_poll = min(self.controls_next_poll, self.clock() + CONTROLS_POLL_ACTIVE)
                    self.send(C.APP, T.APP_OPENED, f.session, f.payload)
                    return True
                if not self._can_open(f.session):
                    raise ValueError('application already open or close acknowledgement pending')
                entry = self.registry.entry(identifier, generation)
                if entry is None or entry.mode not in (0, 1):
                    raise ValueError('application is not in current generation or mode unsupported')
                if entry.mode == 1:
                    self.handoff_id, self.handoff_resumed = 0, False
                    self.display.start(entry, cols, rows)
                    self.controls_next_poll = min(self.controls_next_poll, self.clock() + CONTROLS_POLL_ACTIVE)
                else:
                    self.shell = self.shell_factory(cols, rows, entry.id)
                self.app_session = self.session = f.session
                self.display_prepared = False
                self.display_failure_reported = False
                self.app_entry, self.app_identity = entry, (generation, identifier)
                self.credit = Credit()
                if entry.mode == 1:
                    self.pending_open = f
                else:
                    self.send(C.APP, T.APP_OPENED, f.session, f.payload)
            elif f.type in (T.APP_STOP, T.DISPLAY_RELEASE):
                identity = unpack_app_identity(f.payload)
                if (f.session, identity) == (self.app_session, self.app_identity):
                    if f.type == T.DISPLAY_RELEASE and self.app_entry.mode != 1:
                        raise ValueError('display release requires graphical mode')
                    self._stop_app(f.type, identity, f.session)
                elif self.last_stopped and (f.session, identity) == self.last_stopped[:2]:
                    if f.type == T.DISPLAY_RELEASE and not self.last_stopped[2]:
                        raise ValueError('display release requires graphical mode')
                    response = T.DISPLAY_RELEASED if f.type == T.DISPLAY_RELEASE else T.APP_STOPPED
                    self.send(C.APP, response, f.session, f.payload)
                elif (not self.app_session and not self.session and not self.orphan_cleanup and
                      not self.pending_stop and not self.pending_open and not self.pending_claim and
                      getattr(self.display, 'phase', 'idle') == 'idle'):
                    # STOP/RELEASE is idempotent after a completed cleanup.
                    # ACK only while the host is completely idle; a live or
                    # uncertain session must never be affected by an old retry.
                    response = T.DISPLAY_RELEASED if f.type == T.DISPLAY_RELEASE else T.APP_STOPPED
                    self.send(C.APP, response, f.session, f.payload)
                else:
                    raise ValueError('no matching application session and identity')
            elif f.type == T.DISPLAY_YIELD:
                if not self.display_caps or len(f.payload) < 10:
                    raise ValueError('display yield requires capabilities and handoff id')
                identity = unpack_app_identity(f.payload[:-4])
                handoff = struct.unpack('<I', f.payload[-4:])[0]
                if (not handoff or (f.session, identity) != (self.app_session, self.app_identity) or
                        not self.app_entry or self.app_entry.mode != 1 or self.pending_stop or self.pending_open):
                    raise ValueError('display yield has no matching application')
                if handoff == self.handoff_id:
                    if self.handoff_resumed:
                        return True  # A delayed YIELD cannot revoke the resumed display.
                    if self.pending_yield is None:
                        self.send(C.APP, T.DISPLAY_YIELDED, f.session, f.payload)
                    return True
                if self.handoff_id and not newer(handoff, self.handoff_id):
                    return True
                if self.pending_yield:
                    raise ValueError('display handoff still pending')
                self.handoff_id, self.handoff_resumed = handoff, False
                self.claimed = False
                self.pending_claim = None
                self.input = WriteQueue(INPUT_LIMIT)
                self.display.keepalive = True
                self.pending_yield = f
                self._poll_yield()
            elif f.type == T.DISPLAY_CLAIM:
                if self.handoff_id:
                    if len(f.payload) < 10:
                        raise ValueError('resume claim requires handoff id')
                    identity = unpack_app_identity(f.payload[:-4])
                    handoff = struct.unpack('<I', f.payload[-4:])[0]
                    if handoff != self.handoff_id or self.pending_yield:
                        return True
                else:
                    identity = unpack_app_identity(f.payload)
                if (not self.app_entry or self.app_entry.mode != 1 or
                        self.pending_open or (f.session, identity) != (self.app_session, self.app_identity)):
                    raise ValueError('display claim has no ready matching application')
                if self.pending_claim or self.pending_stop:
                    return True  # Same identity retry cannot re-claim while stopping.
                if self.display.claim():
                    self.send(C.APP, T.DISPLAY_CLAIMED, f.session, f.payload)
                    self.claimed = True
                    self.handoff_resumed = bool(self.handoff_id)
                else:
                    self.pending_claim = f
            else:
                raise ValueError('unsupported application request')
        except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as exc:
            self._app_error(f, str(exc))
        return True

    def _cleanup_orphans(self):
        pending = False
        for operation in (self.close_session, self.display.stop):
            try:
                if operation() is False:
                    pending = True
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                pending = True
        self.orphan_cleanup = pending

    def _detach_desktop(self):
        try:
            self.detaching_desktop = self.display.yield_display() is False
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.detaching_desktop = True

    def _revoke(self):
        # USB loss relinquishes input, while an established desktop keeps running.
        entry = self.app_entry or self.retained_desktop
        retain = (entry is not None and entry.mode == 1 and self.pending_stop is None and
                  getattr(self.display, 'phase', 'idle') in
                  ('ready', 'claimed', 'claiming', 'yielding', 'yielded'))
        if retain:
            self.retained_desktop = entry
            self.display.keepalive = True
            self.claimed = False
            self.close_session()
            self._detach_desktop()
        else:
            self.retained_desktop = None
            self._cleanup_orphans()
        self.pending_yield = None
        self.handoff_id, self.handoff_resumed = 0, False
        self.display_caps = False
        self.app_session, self.app_identity, self.app_entry = 0, None, None
        self.pending_open = self.pending_claim = self.pending_stop = None
        self.last_stopped, self.last_closed_session = None, 0
        self.close_barrier = self.claimed = False
        self.list_pending.clear()
        self.icon_pending = None
        self.icons.invalidate()
        self.controls_request = 0
        self.controls_values = self.controls_payload = self.controls_work = None
        self.controls_dirty = False
        self.controls_status = 0
        self.display_prepared = False
        self.list_request = self.list_last_request = 0
        self.job = None

    def reset(self):
        self._revoke()
        self.net.close()
        self.metrics.report_network(None, '')
        self.next_state_refresh = 0.0
        self.rx = ReceiveEpoch()
        self.decoder = Decoder()
        self.tx = WriteQueue()
        self.sequence = 0

    def send(self, channel, kind, session=0, payload=b''):
        packet = Frame(channel, kind, self.rx.epoch, session,
                       self.sequence, payload).encode()
        self.tx.put(packet)
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF

    def error(self, frame, reason):
        if frame.type in (T.OPEN, T.APP_OPEN, T.APP_STOP, T.DISPLAY_CLAIM, T.DISPLAY_RELEASE):
            phase = getattr(self.display, 'phase', 'unknown')
            stage = getattr(self.display, 'cleanup_stage', 'none')
            if phase not in ('idle', 'starting', 'mapping', 'ready', 'claiming', 'claimed', 'stopping'):
                phase = 'unknown'
            if stage not in ('none', 'touch', 'cgroup', 'processes', 'runtime'):
                stage = 'unknown'
            # Do not log reason: it may contain a desktop/app-supplied path,
            # arbitrary terminal identifier or exception text with user data.
            try:
                print('mixosd: request failed type=%d session=%d active_session=%d phase=%s stage=%s' %
                      (int(frame.type), frame.session, self.session, phase, stage), file=sys.stderr)
            except OSError:
                pass
        message = str(reason).encode('utf-8', 'replace')[:256].decode('utf-8', 'ignore').encode('utf-8')
        self.send(C.APP if frame.channel == C.APP else C.CONTROL, T.ERROR, frame.session, message)

    def send_json(self, channel, kind, session, value):
        payload = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
        if len(payload) > 512 and channel == C.STATUS and kind == T.STATUS:
            # A status SSID is optional, but the status frame itself is not
            # allowed to grow beyond the protocol payload limit. Trim only the
            # optional display name; its UTF-8 value is re-encoded as JSON each
            # time, so escaped characters are included in the bound.
            bounded = dict(value)
            wifi = bounded.get('wifi')
            if isinstance(wifi, dict):
                wifi = dict(wifi)
                ssid = str(wifi.get('ssid', ''))
                while len(payload) > 512 and ssid:
                    ssid = ssid[:-1]
                    wifi['ssid'] = ssid
                    bounded['wifi'] = wifi
                    payload = json.dumps(bounded, separators=(',', ':'),
                                         allow_nan=False).encode()
        if len(payload) > 512:
            raise ValueError('JSON payload exceeds protocol limit')
        self.send(channel, kind, session, payload)

    def feed(self, data):
        for frame in self.decoder.feed(data):
            self.handle(frame)

    def handle(self, f):
        accepted = self.rx.accept(f)
        if accepted is None:
            return
        now = self.clock()
        if accepted in ('new', 'hello'):
            if accepted == 'new':
                self._revoke()
                if self.net.busy():
                    self.net.close()
                self.metrics.report_network(None, '')
                self.next_state_refresh = 0.0
                self.last_status = now - 1.0
                self.tx = WriteQueue()
                # Terminate any partially transmitted old-epoch frame before ACK.
                self.tx.put(b'\0')
                self.sequence = 0
            self.last_rx = self.last_ping = now
            self.send(C.CONTROL, T.HELLO_ACK, payload=struct.pack('<HH', 512, 4096))
            return
        self.last_rx = now
        if f.channel == C.CONTROL and f.session == 0 and not f.payload:
            if f.type == T.PING:
                self.send(C.CONTROL, T.PONG)
                return
            if f.type == T.PONG:
                return
        if f.channel == C.APP and self._handle_app(f):
            return
        if f.channel == C.TERMINAL:
            if f.type == T.CLOSE and not f.payload and f.session:
                if f.session == self.last_closed_session and f.session != self.session:
                    self.send(C.TERMINAL, T.CLOSED, f.session)
                    return
                if f.session != self.session or self.shell is None:
                    self.error(f, 'inactive terminal session')
                    return
                try:
                    identity = self.app_identity
                    self.close_session()
                except (OSError, subprocess.SubprocessError) as exc:
                    self.error(f, 'terminal cleanup failed: ' + str(exc))
                    return
                if identity:
                    self.last_stopped = (f.session, identity, False)
                self.app_session, self.app_identity, self.app_entry = 0, None, None
                self.last_closed_session = f.session
                self.close_barrier = True
                self.send(C.TERMINAL, T.CLOSED, f.session)
                return
            if f.type == T.OPEN and f.session and len(f.payload) >= 4:
                cols, rows = struct.unpack('<HH', f.payload[:4])
                app = self.requested_app(f)
                if app is None:
                    return
                if not (1 <= cols <= 240 and 1 <= rows <= 100):
                    self.error(f, 'invalid terminal dimensions')
                    return
                if not self._can_open(f.session):
                    self.error(f, 'terminal already open or close acknowledgement pending')
                    return
                try:
                    self.shell = self.shell_factory(cols, rows, app)
                except (OSError, ValueError) as exc:
                    self.error(f, 'session creation failed: ' + str(exc))
                    return
                self.session = f.session
                self.credit = Credit()
                self.send(C.TERMINAL, T.OPENED, f.session, f.payload[:4])
                return
            if (f.type == T.INPUT and self.app_entry and self.app_entry.mode == 1
                    and f.session == self.app_session):
                # The active session binds the reviewed generation/ID. Ordinary
                # keyboard bytes are allowed only AFTER post-MUX CLAIMED.
                try:
                    if not self.claimed or self.pending_claim or self.pending_open:
                        raise ValueError('graphical display is not claimed')
                    self.display.input(f.payload)
                except (OSError, ValueError) as exc:
                    self.error(f, 'graphical input failed: ' + str(exc))
                return
            if not self.session or f.session != self.session or self.shell is None:
                self.error(f, 'inactive terminal session')
                return
            if f.type == T.CREDIT and len(f.payload) == 4:
                if not self.credit.update(struct.unpack('<I', f.payload)[0]):
                    self.error(f, 'invalid cumulative credit')
                return
            if f.type == T.INPUT:
                try:
                    self.input.put(f.payload)
                except QueueFull:
                    self.error(f, 'input overflow; terminal closed')
                    self.close_session()
                    if self.app_entry:
                        self.last_stopped = (f.session, self.app_identity, False)
                    self.app_session, self.app_identity, self.app_entry = 0, None, None
                    self.last_closed_session = f.session
                    self.close_barrier = True
                    self.send(C.TERMINAL, T.CLOSED, f.session)
                return
            if f.type == T.RESIZE and len(f.payload) == 4:
                cols, rows = struct.unpack('<HH', f.payload)
                if 1 <= cols <= 240 and 1 <= rows <= 100:
                    self.shell.resize(cols, rows)
                else:
                    self.error(f, 'invalid terminal dimensions')
                return
        elif (f.channel == C.STATUS and f.type == T.STATUS_REQUEST
              and f.session == 0 and not f.payload):
            if now - self.last_status >= 1:
                self.send_json(C.STATUS, T.STATUS, 0, self.metrics.sample())
                self.last_status = now
            return
        elif f.channel == C.JOB and f.session:
            if f.type == T.JOB_START and f.payload == b'sha256':
                if self.job:
                    self.error(f, 'job already active')
                else:
                    self.job = HashJob(f.session)
                return
            if f.type == T.JOB_CANCEL and not f.payload:
                if self.job and f.session == self.job.session:
                    self.send_json(C.JOB, T.JOB_RESULT, f.session, {'cancelled': True})
                    self.job = None
                else:
                    self.error(f, 'inactive job')
                return
        elif f.channel == C.NET and f.session:
            self.network(f)
            return
        # Maintenance is deliberately not implemented by the shell service.
        self.error(f, 'unsupported request; maintenance requires local updater')

    def requested_app(self, f):
        """The application named by an OPEN frame, or None after reporting why.

        A four-byte payload is the original geometry-only request and still
        means the plain shell.
        """
        if len(f.payload) == 4:
            return 'shell'
        length = f.payload[4]
        if len(f.payload) != 5 + length or not length:
            self.error(f, 'malformed application identifier')
            return None
        name = f.payload[5:5 + length].decode('utf-8', 'replace')
        if name not in APP_NAMES:
            self.error(f, 'unknown application: ' + name[:32])
            return None
        return name

    def network(self, f):
        """Starts one bounded helper per request; nothing runs inline here."""
        if f.type not in (T.NET_SCAN, T.NET_CONNECT, T.NET_FORGET):
            self.error(f, 'unsupported network request')
            return
        if self.net.busy():
            self.send(C.NET, T.NET_RESULT, f.session,
                      b'\x01another network request is already running')
            return
        try:
            if f.type == T.NET_SCAN:
                request = {'verb': 'scan'}
            else:
                ssid, passphrase = netctl.unpack_request(f.payload)
                verb = 'connect' if f.type == T.NET_CONNECT else 'forget'
                request = {'verb': verb, 'ssid': ssid, 'passphrase': passphrase}
        except netctl.NetError as exc:
            self.send(C.NET, T.NET_RESULT, f.session, b'\x01' + str(exc).encode('utf-8')[:256])
            return
        if not self.net.start(f.type, f.session, request, NET_TIMEOUTS[f.type]):
            self.send(C.NET, T.NET_RESULT, f.session, b'\x01cannot start network helper')
        elif f.type in (T.NET_CONNECT, T.NET_FORGET):
            self.metrics.report_network(None, '')

    def net_answer(self, kind, session, answer):
        """Turns a finished helper result into the frame the device expects."""
        if kind == 'state':
            self.metrics.report_network(answer.get('state') if answer.get('ok') else None,
                                        answer.get('ip', ''), answer.get('observed_at'))
            return
        if not answer.get('ok'):
            if kind in (T.NET_CONNECT, T.NET_FORGET):
                self.next_state_refresh = 0.0
            message = str(answer.get('error', 'network request failed'))
            self.send(C.NET, T.NET_RESULT, session, b'\x01' + message.encode('utf-8')[:256])
            return
        if kind == T.NET_SCAN:
            entries = answer.get('networks') or []
            self.send(C.NET, T.NET_LIST, session, netctl.pack_scan(entries))
            return
        message = str(answer.get('message', 'done'))
        self.metrics.report_network(None, '')
        self.next_state_refresh = 0.0
        self.send(C.NET, T.NET_RESULT, session, b'\x00' + message.encode('utf-8')[:256])


    @property
    def read_budget(self):
        if not self.shell or getattr(self.shell, 'eof', False) or self.tx.size >= DATA_HIGH_WATER:
            return 0
        return min(512, self.credit.available)

    def output(self, data):
        if len(data) > self.read_budget:
            raise ValueError('PTY read exceeded budget')
        if data:
            self.send(C.TERMINAL, T.DATA, self.session, data)
            self.credit.consume(len(data))

    def exited(self, code):
        session, identity = self.session, self.app_identity
        self.close_session()
        self.app_session, self.app_identity, self.app_entry = 0, None, None
        self.last_closed_session = session
        self.close_barrier = True
        if identity is not None:
            self.last_stopped = (session, identity, False)
        self.send(C.TERMINAL, T.EXIT, session, struct.pack('<i', code))

    def _poll_yield(self):
        frame = self.pending_yield
        if frame is not None and self.display.yield_display() is not False:
            self.pending_yield = None
            self.send(C.APP, T.DISPLAY_YIELDED, frame.session, frame.payload)

    def _poll_display(self):
        if self.app_entry is None or self.app_entry.mode != 1:
            return
        attempted_stop = self.pending_stop is not None
        try:
            if attempted_stop:
                self._stop_app(*self.pending_stop)
                return
            if self.pending_yield:
                try:
                    self._poll_yield()
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    pass  # Failed detach retains ownership and retries without killing desktop.
                return
            event = self.display.poll()
            if event == 'ready':
                self.display_prepared = True
            if self.display_prepared and self.pending_open:
                if self.controls_request:
                    if self.controls_dirty or self.controls_work is not None:
                        return  # Keep ESP ownership until shared controls are applied.
                    if self.controls_status:
                        raise RuntimeError('shared brightness or audio controls unavailable')
                frame, self.pending_open = self.pending_open, None
                self.send(C.APP, T.APP_OPENED, frame.session, frame.payload)
            elif event == 'claimed' and self.pending_claim:
                frame, self.pending_claim = self.pending_claim, None
                self.claimed = True
                self.handoff_resumed = bool(self.handoff_id)
                self.send(C.APP, T.DISPLAY_CLAIMED, frame.session, frame.payload)
            elif event == 'exited':
                if self.pending_open or self.pending_claim:
                    self.error(self.pending_claim or self.pending_open, 'graphical process exited before ready')
                self._stop_app(T.APP_STOP, self.app_identity, self.app_session)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            frame = self.pending_claim or self.pending_open or Frame(C.APP, T.APP_STOP, self.rx.epoch, self.app_session)
            if not self.display_failure_reported:
                self.error(frame, 'display failure: ' + str(exc))
                self.display_failure_reported = True
            if attempted_stop:
                return  # One cleanup attempt per tick, never a second blocking retry.
            try:
                self._stop_app(T.APP_STOP, self.app_identity, self.app_session)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                # Retain ownership and refuse new OPEN until cleanup succeeds.
                self.pending_open = self.pending_claim = None

    def tick(self):
        now = self.clock()
        if self.fan is not None:
            self.fan.tick(now)
        if self.detaching_desktop:
            self._detach_desktop()
        if self.retained_desktop is not None and not self.detaching_desktop:
            self.display._drain()  # Keep inherited compositor pipes flowing off USB.
        if self.orphan_cleanup:
            self._cleanup_orphans()
        # Epoch loss revokes timers before they can launch any stop helper.
        if self.rx.epoch and now - self.last_rx >= 8:
            self.reset()
            return
        if not self.rx.epoch:
            return
        self._poll_controls(now)
        self._poll_display()
        self._pump_list()
        self._pump_icon()
        finished = self.net.poll()
        if finished:
            self.net_answer(*finished)
        if now - self.last_ping >= 2:
            self.send(C.CONTROL, T.PING)
            self.last_ping = now
        if now >= self.next_state_refresh and not self.net.busy():
            self.next_state_refresh = now + STATE_REFRESH
            self.net.start('state', 0, {'verb': 'state'}, NET_TIMEOUTS['state'])
        if self.job and self.tx.size < DATA_HIGH_WATER:
            percent = self.job.advance()
            if percent != self.job.reported:
                self.send_json(C.JOB, T.JOB_PROGRESS, self.job.session, {'percent': percent})
                self.job.reported = percent
            if self.job.step == self.job.STEPS:
                self.send_json(C.JOB, T.JOB_RESULT, self.job.session,
                               {'sha256': self.job.hash.hexdigest(),
                                'bytes': len(self.job.BLOCK) * self.job.STEPS})
                self.job = None

    def next_timeout(self, now=None):
        """Compute the exact select() sleep budget until the next timer/poll work.

        Waking only when an active transition, worker, gesture deadline or
        periodic heartbeat/refresh is actually due avoids a constant 50 Hz
        idle wakeup loop while keeping I/O and input event-driven.
        """
        if self.detaching_desktop or self.orphan_cleanup:
            return ACTIVE_POLL_INTERVAL
        if now is None:
            now = self.clock()
        timeout = IDLE_SELECT_MAX
        if self.rx.epoch:
            timeout = min(timeout, max(0.0, self.last_rx + 8.0 - now))
            timeout = min(timeout, max(0.0, self.last_ping + 2.0 - now))
            if self.net.busy():
                timeout = min(timeout, NET_POLL_INTERVAL)
            else:
                timeout = min(timeout, max(0.0, self.next_state_refresh - now))
            if self.controls_request and self.controls_values is not None:
                if self.controls_dirty:
                    return 0.0
                if self.controls_work is not None:
                    timeout = min(timeout, ACTIVE_POLL_INTERVAL)
                else:
                    timeout = min(timeout, max(0.0, self.controls_next_poll - now))
            if self.list_pending and self.tx.size + 540 <= min(DATA_HIGH_WATER, self.tx.limit):
                return 0.0
            if self.icon_pending is not None:
                timeout = min(timeout, ACTIVE_POLL_INTERVAL)
            if self.job and self.tx.size < DATA_HIGH_WATER:
                return 0.0
            phase = getattr(self.display, 'phase', 'idle')
            if (self.pending_stop or self.pending_yield or self.pending_open or
                    self.pending_claim or
                    phase in ('starting', 'mapping', 'claiming', 'yielding', 'stopping')):
                timeout = min(timeout, ACTIVE_POLL_INTERVAL)
            elif phase == 'claimed':
                timeout = min(timeout, 0.5)
                if (getattr(self.display, 'touch_mode', None) == 'touchpad' and
                        getattr(self.display, 'touchpad', None) is None):
                    retry_at = getattr(self.display, '_touchpad_retry_at', 0.0)
                    timeout = min(timeout, max(0.0, retry_at - now))
                if hasattr(self.display, 'next_touch_deadline'):
                    touch_deadline = self.display.next_touch_deadline()
                    if touch_deadline is not None:
                        timeout = min(timeout, max(0.0, touch_deadline - now))
            if self.shell is not None:
                timeout = min(timeout, 0.25)
        if PtyShell.children:
            timeout = min(timeout, 0.2)
        return max(0.0, timeout)


class PtyShell:
    children = set()
    # How long a program has between "you are finished" and "you are killed".
    GRACE_SECONDS = 0.6

    def __init__(self, cols, rows, argv, term='mixos'):
        """argv is a fully resolved absolute program and its fixed arguments.

        The caller has already mapped an allow-listed application name to this
        vector; nothing here parses, splits or interpolates a command string.
        """
        # The argument contract holds on every platform, so it is checked
        # before importing pty, which exists only on Unix.
        if not argv or not os.path.isabs(argv[0]):
            raise ValueError('application must be an absolute program path')
        import pty
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.environ['TERM'] = term
                os.environ['COLORTERM'] = ''
                os.environ['LANG'] = os.environ.get('LANG', 'C.UTF-8')
                os.environ['MIXOS_COLS'] = str(cols)
                os.environ['MIXOS_ROWS'] = str(rows)
                os.execv(argv[0], list(argv))
            except BaseException:
                os._exit(127)
        self.pid, self.fd = pid, fd
        self.status = None
        self.eof = False
        try:
            os.set_blocking(fd, False)
            self.disable_flow_control()
            self.resize(cols, rows)
        except BaseException:
            self.close()
            raise

    def disable_flow_control(self):
        """Stop the line discipline from eating Ctrl-S and Ctrl-Q.

        A fresh pseudo-terminal comes up with ``IXON`` set, so Ctrl-S is XOFF and
        Ctrl-Q is XON and neither reaches the program. A full-screen program that
        is the direct child does not notice, because it puts its own terminal in
        raw mode on the way up. One that runs *inside* another terminal does:
        term-ime clears only ``ICANON``, ``ECHO`` and ``ISIG``, so with flow
        control left on here, Ctrl-S and Ctrl-Q are consumed before term-ime can
        forward them, and the notes editor loses Save and Back.

        Only the three flow-control bits are cleared. ``OPOST`` in particular
        stays, because the shell application relies on newline translation to
        avoid stair-stepping every line it prints.
        """
        import termios
        attributes = termios.tcgetattr(self.fd)
        attributes[0] &= ~(termios.IXON | termios.IXOFF |
                           getattr(termios, 'IXANY', 0))
        termios.tcsetattr(self.fd, termios.TCSANOW, attributes)

    def resize(self, cols, rows):
        import fcntl
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))

    def poll(self):
        if self.status is None:
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                return self.status
            if pid:
                self.children.discard(pid)
                self.status = os.waitstatus_to_exitcode(status)
        return self.status

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        signal_group(self, signal.SIGHUP)
        signal_group(self, signal.SIGCONT)
        deadline = time.monotonic() + self.GRACE_SECONDS
        while self.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        # The leader may exit while a grandchild still owns the PTY or DRM fd.
        # Always kill the process group, then require a reaped leader before ACK.
        signal_group(self, signal.SIGKILL)
        deadline = time.monotonic() + 1
        while self.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if self.status is None:
            self.children.add(self.pid)
            raise OSError('PTY leader did not reap; close unacknowledged')

    @classmethod
    def reap(cls):
        for pid in list(cls.children):
            try:
                exited, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                exited = pid
            if exited:
                cls.children.discard(pid)


def open_serial(device):
    """Exclusive raw CDC ownership; never toggles DTR/RTS for reset."""
    import fcntl
    import termios
    import tty
    fd = os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.ioctl(fd, termios.TIOCEXCL)
        tty.setraw(fd, termios.TCSANOW)
        attrs = termios.tcgetattr(fd)
        attrs[2] |= termios.CLOCAL | termios.CREAD
        attrs[2] &= ~(termios.HUPCL | getattr(termios, 'CRTSCTS', 0))
        attrs[4] = attrs[5] = termios.B115200
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        return fd
    except BaseException:
        os.close(fd)
        raise


def resolve_app(name, shell, app_dir):
    """Maps an allow-listed application name to an absolute argument vector."""
    if name not in APP_NAMES:
        raise ValueError('unknown application')
    if name == 'shell':
        return [shell, '-i']
    program = os.path.join(app_dir, name)
    if not os.path.isfile(program) or not os.access(program, os.X_OK):
        raise ValueError('%s is not installed on this host' % name)
    return [program]


def load_profile(path=None):
    if path is None:
        return {'version': 1, 'profile': 'cm4', 'serial_device': None,
                'display': {'backend': None}}
    config = json.loads(bounded_file(path, 8192))
    if (not isinstance(config, dict) or config.get('version') != 1 or
            config.get('profile') not in ('cm4', 'cm5') or
            not isinstance(config.get('display'), dict) or
            config['display'].get('backend') not in (None, 'weston-drm')):
        raise ValueError('invalid or unsafe hardware profile')
    device = config.get('serial_device')
    if device is not None and (not isinstance(device, str) or not stable_device(device)):
        raise ValueError('profile requires explicit stable serial identity')
    return config


def stable_device(device):
    if not isinstance(device, str):
        return False
    for prefix in ('/dev/serial/by-id/', '/dev/serial/by-path/'):
        if device.startswith(prefix):
            name = device[len(prefix):]
            return bool(name) and name not in ('.', '..') and '/' not in name and '\\' not in name
    return False


def serve(device, shell, app_dir, profile=None):
    running = True

    def stop(_sig, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    configured = profile or load_profile()
    display_enabled = configured.get('display', {}).get('backend') == 'weston-drm'
    registry = DesktopRegistry(graphical_enabled=display_enabled)
    fan = FanController()
    link = Link(lambda cols, rows, app: PtyShell(
        cols, rows, resolve_app(app, shell, app_dir)),
        registry=registry, display=DisplaySupervisor(configured['display']), fan=fan)
    # Keep this supervisor across USB reconnects: pending cleanup and poisoned
    # privileged operations may never be forgotten by constructing a new Link.
    try:
        while running:
            fd = None
            try:
                fd = open_serial(device)
                while running:
                    link.tick()
                    PtyShell.reap()
                    # Rebuild the small interest set so credit changes apply immediately.
                    with selectors.DefaultSelector() as sel:
                        sel.register(fd, selectors.EVENT_READ |
                                     (selectors.EVENT_WRITE if link.tx.size else 0), 'serial')
                        pty = link.shell
                        if pty:
                            events = (selectors.EVENT_READ if link.read_budget else 0)
                            if link.input.size:
                                events |= selectors.EVENT_WRITE
                            if events:
                                sel.register(pty.fd, events, 'pty')
                        touch_fd = link.display.touch_fd()
                        if touch_fd is not None:
                            sel.register(touch_fd, selectors.EVENT_READ, 'touch')
                        for proc in list(link.display.streams):
                            stream = proc.stdout
                            if stream is not None and not stream.closed:
                                try:
                                    sel.register(stream.fileno(), selectors.EVENT_READ, 'display_stream')
                                except (OSError, ValueError, KeyError):
                                    pass
                        # Sleep until the next scheduled deadline; serial, PTY,
                        # touchpad and display pipes wake select() immediately.
                        timeout = link.next_timeout()
                        ready = sel.select(timeout)
                    for key, events in ready:
                        if key.data == 'touch':
                            link.display.poll_touch()
                        elif key.data == 'display_stream':
                            link.display._drain()
                        elif key.data == 'serial':
                            if events & selectors.EVENT_READ:
                                data = os.read(fd, 4096)
                                if not data:
                                    raise OSError('USB disconnected')
                                link.feed(data)
                            if events & selectors.EVENT_WRITE:
                                link.tx.flush(lambda data: os.write(fd, data),
                                              budget=SERIAL_WRITE_BUDGET)
                        elif link.shell is pty:
                            if events & selectors.EVENT_WRITE:
                                link.input.flush(lambda data: os.write(pty.fd, data))
                            # Drain a whole credit window per pass. One 512-byte read
                            # per loop made a full-screen TUI repaint arrive in
                            # visible bands instead of as one frame.
                            for _ in range(PTY_READS_PER_PASS):
                                if not (events & selectors.EVENT_READ) or not link.read_budget:
                                    break
                                try:
                                    data = os.read(pty.fd, link.read_budget)
                                except BlockingIOError:
                                    break
                                except OSError as exc:
                                    if exc.errno != errno.EIO:
                                        raise
                                    data = b''
                                if data:
                                    link.output(data)
                                else:
                                    pty.eof = True
                                    link.input = WriteQueue(INPUT_LIMIT)
                                    code = pty.poll()
                                    if code is not None:
                                        link.exited(code)
                                    break
                    if link.shell and link.shell.poll() is not None:
                        # Credit-starved trailing output is deliberately discarded on exit.
                        link.exited(link.shell.status)
            except (OSError, QueueFull) as exc:
                print('mixosd: link closed:', exc, file=sys.stderr)
            finally:
                try:
                    link.reset()
                    if not running:
                        link.retained_desktop = None
                        link.detaching_desktop = False
                        link._cleanup_orphans()
                        while link.orphan_cleanup:
                            time.sleep(0.02)
                            link._cleanup_orphans()
                finally:
                    if fd is not None:
                        os.close(fd)
                    PtyShell.reap()
            if running:
                for _ in range(50):
                    if not running:
                        break
                    link.tick()  # Retry detach and drain desktop pipes while USB is absent.
                    time.sleep(0.02)
    finally:
        # Always restore kernel thermal governance when mixosd stops or exits.
        fan.restore_safe()
        link.retained_desktop = None
        link.detaching_desktop = False
        link._cleanup_orphans()
        while link.orphan_cleanup:
            time.sleep(0.02)
            link._cleanup_orphans()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device', help='operator-verified /dev/serial/by-id/ or by-path identity')
    parser.add_argument('--profile', type=Path, help='reviewed CM4/CM5 JSON; default CM4, graphics disabled')
    parser.add_argument('--shell', default='/bin/sh', help='absolute ordinary interactive shell')
    parser.add_argument('--app-dir', default='/usr/local/lib/mixos/apps',
                        help='directory holding the allow-listed application launchers')
    args = parser.parse_args(argv)
    if sys.platform != 'linux':
        parser.error('mixosd requires Linux; protocol tests are portable')
    if os.geteuid() == 0:
        parser.error('refusing root shell; configure an ordinary service user')
    if not os.path.isabs(args.shell) or not os.access(args.shell, os.X_OK):
        parser.error('shell must be an absolute executable path')
    if not os.path.isabs(args.app_dir):
        parser.error('application directory must be an absolute path')
    try:
        profile = load_profile(args.profile)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    device = args.device or profile.get('serial_device')
    if not stable_device(device):
        parser.error('configure an explicit stable /dev/serial/by-id/ or by-path identity')
    serve(device, args.shell, args.app_dir, profile)


if __name__ == '__main__':
    main()
