"""Session-scoped GT911 touchpad: accelerated motion, taps, drag, and scroll.

Only the configured hardware identity is opened, after Linux CLAIM has bound it.
In touchpad mode, EVIOCGRAB prevents duplicate direct-touch delivery to the
compositor; releasing/closing the reader hands raw multi-touch back to the
compositor for direct-touch mode. Release closes the reader before the Goodix
unbind barrier. No root input daemon or global hook.
Multi-finger taps require distinct Type-B tracking IDs reported together;
legacy ABS_X/Y or BTN_TOUCH alone cannot establish a right/middle-click gesture.
"""
import math
import os
from pathlib import Path
import stat
import sys
import time

from hybrid_input import BTN_LEFT, EVENT
from hybrid_touch import HardwareFS, resolve_touch_device

EV_SYN, EV_ABS = 0, 3
SYN_REPORT, SYN_DROPPED = 0, 3
ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID = 47, 53, 54, 57
EVIOCGRAB = 0x40044590
EVIOCSCLOCKID = 0x400445A0


class Gestures:
    TAP_SECONDS = 0.35
    DRAG_TAP_WINDOW = 0.22
    SLOP = 18
    SINGLE_MOVE_SLOP = 9
    # Libinput-style 3-zone pointer acceleration calibrated to the 3.2" 65x49 mm
    # panel (1024x768 raw -> 15.75 raw px/mm) driving the 819x614 logical desktop
    # under labwc flat. Note gain=0.80 (819.2/1024) is exact 1:1 physical glass
    # tracking (1 cm finger move == 1 cm cursor move):
    # - Precision decel (0..12 mm/s):  0.45 -> 0.80 (steady micro-aiming)
    # - Natural 1:1 zone (12..35 mm/s): 0.80 -> 0.95 (predictable everyday glide)
    # - Ballistic incline (35..115 mm/s): 0.95 -> 1.85 cap (one flick crosses screen)
    RAW_PX_PER_MM = 15.75
    MIN_GAIN = 0.45
    BASE_GAIN = 0.80
    PLATEAU_GAIN = 0.95
    MAX_GAIN = 1.85
    DECEL_END_MM_S = 12.0
    ACCEL_START_MM_S = 35.0
    ACCEL_END_MM_S = 115.0
    VELOCITY_WINDOW = 0.048
    VELOCITY_MAX_SAMPLES = 6
    VELOCITY_TIMEOUT = 0.075
    VELOCITY_EMA_TAU = 0.016
    # Hi-res wheel units per raw Goodix pixel (~40px = 120 units = 1 notch).
    SCROLL_GAIN = 3.0
    SCROLL_AXIS_LOCK = 2.0
    # Outer bezel zone on the 1024x768 panel for palm/grip brush rejection.
    SCREEN_WIDTH = 1024
    SCREEN_HEIGHT = 768
    EDGE_MARGIN = 24

    def __init__(self, pointer, clock=time.monotonic):
        self.pointer, self.clock = pointer, clock
        self.dragging = False
        self.cancel()

    def _set_drag(self, active):
        if active == self.dragging:
            return
        self.dragging = active
        if hasattr(self.pointer, 'set_button'):
            self.pointer.set_button(BTN_LEFT, active)

    def _reset_velocity(self):
        self.motion_history = []
        self.smooth_speed = None

    def cancel(self):
        self._set_drag(False)
        self.previous = {}
        self.origins = {}
        self.ignored = set()
        self.started = 0.0
        self.last_time = None
        self.fingers = 0
        self.moved = False
        self.scrolling = False
        self.two_finger_origin = None
        self.drag_armed = False
        self.pending_tap_at = None
        self.tap_cancelled = False
        self.lifting = False
        self.fraction = (0.0, 0.0)
        self.scroll_fraction = (0.0, 0.0)
        self._reset_velocity()
        # A contact already held at CLAIM/resume/resync must be released first.
        self.blocked = True

    def next_deadline(self):
        if self.pending_tap_at is not None:
            return self.pending_tap_at
        if self.drag_armed and not self.dragging and len(self.previous) == 1:
            return self.started + self.TAP_SECONDS
        return None

    def flush(self, now=None):
        """Emit deferred tap or promote held tap-and-drag when its timer fires."""
        if self.blocked:
            return
        now = self.clock() if now is None else now
        if not math.isfinite(now):
            return
        if self.pending_tap_at is not None and now >= self.pending_tap_at:
            self.pending_tap_at = None
            self.pointer.click(right=False)
        if (self.drag_armed and not self.dragging and len(self.previous) == 1 and
                now > math.nextafter(self.started + self.TAP_SECONDS, math.inf)):
            self.drag_armed = False
            self.tap_cancelled = True
            self._set_drag(True)

    @classmethod
    def _is_edge(cls, point):
        x, y = point
        return (x < cls.EDGE_MARGIN or
                x >= cls.SCREEN_WIDTH - cls.EDGE_MARGIN or
                y >= cls.SCREEN_HEIGHT - cls.EDGE_MARGIN)

    def _filter_palm(self, contacts):
        """Suppress bezel grip brushes when another interior contact is active.

        A solo touch near the edge is never suppressed, so tapping or swiping
        from near the bezel still works normally.
        """
        self.ignored &= contacts.keys()
        if len(contacts) < 2:
            return {i: p for i, p in contacts.items() if i not in self.ignored}
        has_interior = any(
            ident not in self.ignored and not self._is_edge(point)
            for ident, point in contacts.items()
        )
        if has_interior:
            for ident, point in contacts.items():
                if ident in self.ignored:
                    continue
                if ident not in self.previous and self._is_edge(point):
                    self.ignored.add(ident)
                elif ident in self.origins and self._is_edge(self.origins[ident]):
                    origin = self.origins[ident]
                    if math.hypot(point[0] - origin[0], point[1] - origin[1]) <= self.SLOP:
                        self.ignored.add(ident)
        return {i: p for i, p in contacts.items() if i not in self.ignored}

    @classmethod
    def _gain_for_speed_mm_s(cls, speed_mm_s):
        if speed_mm_s <= 0.0:
            return cls.MIN_GAIN
        if speed_mm_s < cls.DECEL_END_MM_S:
            t = speed_mm_s / cls.DECEL_END_MM_S
            return cls.MIN_GAIN + t * (cls.BASE_GAIN - cls.MIN_GAIN)
        if speed_mm_s < cls.ACCEL_START_MM_S:
            t = (speed_mm_s - cls.DECEL_END_MM_S) / (cls.ACCEL_START_MM_S - cls.DECEL_END_MM_S)
            return cls.BASE_GAIN + t * (cls.PLATEAU_GAIN - cls.BASE_GAIN)
        if speed_mm_s < cls.ACCEL_END_MM_S:
            t = (speed_mm_s - cls.ACCEL_START_MM_S) / (cls.ACCEL_END_MM_S - cls.ACCEL_START_MM_S)
            return cls.PLATEAU_GAIN + t * (cls.MAX_GAIN - cls.PLATEAU_GAIN)
        return cls.MAX_GAIN

    def _update_velocity(self, raw_dx, raw_dy, now, dt):
        """Libinput-style rolling velocity tracker with reversal/pause/jump resets."""
        if dt is None or dt <= 0.0:
            self._reset_velocity()
            return 0.0
        eff_dt = max(dt, 0.004)
        if dt > self.VELOCITY_TIMEOUT:
            self._reset_velocity()
        dist = math.hypot(raw_dx, raw_dy)
        inst_speed = dist / eff_dt / self.RAW_PX_PER_MM
        # Only reset on a true reversal (>90 deg against recent trajectory),
        # never on 1-pixel orthogonal stairsteps along a diagonal.
        if self.motion_history and dist > 0.0:
            hist_dx = sum(s[1] for s in self.motion_history[-3:])
            hist_dy = sum(s[2] for s in self.motion_history[-3:])
            if (hist_dx or hist_dy) and (raw_dx * hist_dx + raw_dy * hist_dy) < 0.0:
                self._reset_velocity()
        self.motion_history.append((now, raw_dx, raw_dy, eff_dt))
        if len(self.motion_history) > self.VELOCITY_MAX_SAMPLES:
            del self.motion_history[:-self.VELOCITY_MAX_SAMPLES]
        sum_dx, sum_dy, sum_dt = raw_dx, raw_dy, eff_dt
        for st, sdx, sdy, sdt in reversed(self.motion_history[:-1]):
            if sum_dt + sdt > self.VELOCITY_WINDOW:
                break
            if dist > 0.0 and (raw_dx * sdx + raw_dy * sdy) < 0.0:
                break
            sample_speed = math.hypot(sdx, sdy) / sdt / self.RAW_PX_PER_MM
            if abs(sample_speed - inst_speed) > max(45.0, 0.80 * max(sample_speed, inst_speed)):
                break
            sum_dx += sdx
            sum_dy += sdy
            sum_dt += sdt
        win_speed = math.hypot(sum_dx, sum_dy) / sum_dt / self.RAW_PX_PER_MM
        if self.smooth_speed is None or len(self.motion_history) <= 2:
            self.smooth_speed = win_speed
        elif abs(win_speed - self.smooth_speed) > max(35.0, 0.75 * max(win_speed, self.smooth_speed)):
            self.smooth_speed = 0.75 * win_speed + 0.25 * self.smooth_speed
        else:
            alpha = 1.0 - math.exp(-eff_dt / self.VELOCITY_EMA_TAU)
            self.smooth_speed += alpha * (win_speed - self.smooth_speed)
        return self.smooth_speed

    def frame(self, contacts, *, timestamp=None, released=None):
        """Complete Type-B snapshots; released holds final pre-UP coordinates.

        A tap has one uninterrupted set of contacts: fingers may join before
        the first lift, then may only leave. Wait for ALL fingers to lift and
        retain the peak count, so a staggered two/three-finger tap never clicks
        with a lower count.
        """
        if self.blocked:
            if not contacts:
                self.blocked = False
            return
        now = self.clock() if timestamp is None else timestamp
        if not math.isfinite(now) or self.last_time is not None and now < self.last_time:
            self.cancel()
            if not contacts:
                self.blocked = False
            return
        self.flush(now)
        dt = (now - self.last_time) if self.last_time is not None else None
        raw_contacts = contacts
        previously_ignored = set(self.ignored)
        contacts = self._filter_palm(raw_contacts)
        released_filtered = {i: p for i, p in (released or {}).items()
                             if i not in previously_ignored and i not in self.ignored}
        if contacts and not self.previous:
            self.started, self.fingers, self.moved = now, 0, False
            self.scrolling = False
            self.two_finger_origin = None
            self.tap_cancelled = self.lifting = False
            self.origins = {}
            self.fraction = (0.0, 0.0)
            self.scroll_fraction = (0.0, 0.0)
            self._reset_velocity()
            if self.pending_tap_at is not None:
                if len(contacts) == 1 and now <= math.nextafter(self.pending_tap_at, math.inf):
                    self.pending_tap_at = None
                    self.drag_armed = True
                else:
                    self.pending_tap_at = None
                    self.pointer.click(right=False)
        added = contacts.keys() - self.previous.keys()
        removed = self.previous.keys() - contacts.keys()
        # Replacing/re-touching fingers without an all-up boundary is neither
        # a single tap nor a multi-finger chord.
        if added and (self.lifting or removed):
            self.tap_cancelled = True
        self.lifting |= bool(removed)
        self.fingers = max(self.fingers, len(contacts))
        if self.drag_armed and self.fingers > 1:
            # User transitioned to a multi-finger gesture instead of dragging:
            # emit the deferred first tap cleanly and proceed normally.
            self.drag_armed = False
            self.pointer.click(right=False)
        slop = (self.SINGLE_MOVE_SLOP
                if (self.fingers <= 1 and len(contacts) <= 1 and len(self.origins) <= 1)
                else self.SLOP)
        for ident, point in {**released_filtered, **contacts}.items():
            origin = self.origins.setdefault(ident, point)
            if math.hypot(point[0] - origin[0], point[1] - origin[1]) > slop:
                self.moved = True
        if len(self.origins) > 3:
            self.tap_cancelled = True

        # Two-finger smooth scrolling (vertical + horizontal with axis lock).
        if len(contacts) == 2 and not self.dragging:
            self._reset_velocity()
            ids = tuple(contacts)
            center = (sum(contacts[i][0] for i in ids) / 2.0,
                      sum(contacts[i][1] for i in ids) / 2.0)
            if self.two_finger_origin is None or contacts.keys() != self.previous.keys():
                self.two_finger_origin = center
            elif not self.scrolling:
                if math.hypot(center[0] - self.two_finger_origin[0],
                              center[1] - self.two_finger_origin[1]) > self.SLOP:
                    self.scrolling = True
                    self.tap_cancelled = True
            if self.scrolling and contacts.keys() == self.previous.keys():
                adx = sum(contacts[i][0] - self.previous[i][0] for i in ids) / 2.0
                ady = sum(contacts[i][1] - self.previous[i][1] for i in ids) / 2.0
                if abs(ady) > self.SCROLL_AXIS_LOCK * abs(adx):
                    adx = 0.0
                elif abs(adx) > self.SCROLL_AXIS_LOCK * abs(ady):
                    ady = 0.0
                # Natural scrolling: dragging fingers up scrolls view down (negative).
                dv = ady * self.SCROLL_GAIN + self.scroll_fraction[1]
                dh = -adx * self.SCROLL_GAIN + self.scroll_fraction[0]
                iv, ih = math.trunc(dv), math.trunc(dh)
                self.scroll_fraction = (dh - ih, dv - iv)
                if (iv or ih) and hasattr(self.pointer, 'scroll'):
                    self.pointer.scroll(v120=iv, h120=ih)

        # Single-finger accelerated motion (and tap-and-drag).
        # Uses live contact count (not peak fingers) so a brief accidental
        # second-finger brush never permanently locks cursor movement.
        elif (len(contacts) == 1 and not self.scrolling and
              contacts.keys() <= self.previous.keys()):
            self.two_finger_origin = None
            ident = next(iter(contacts))
            x, y = contacts[ident]
            px, py = self.previous[ident]
            raw_dx, raw_dy = x - px, y - py
            speed_mm_s = self._update_velocity(raw_dx, raw_dy, now, dt)
            if self.moved or self.dragging:
                if self.drag_armed and not self.dragging:
                    self.drag_armed = False
                    self.tap_cancelled = True
                    self._set_drag(True)
                gain = self._gain_for_speed_mm_s(speed_mm_s)
                dx = raw_dx * gain + self.fraction[0]
                dy = raw_dy * gain + self.fraction[1]
                ix, iy = math.trunc(dx), math.trunc(dy)
                self.fraction = (dx - ix, dy - iy)
                if ix or iy:
                    self.pointer.move(ix, iy)
        else:
            self.two_finger_origin = None
            self._reset_velocity()

        if not contacts and self.previous:
            if self.dragging:
                self._set_drag(False)
            else:
                # One floating-point step avoids rejecting the exact 350ms boundary
                # after converting evdev's integer seconds/microseconds to floats.
                deadline = math.nextafter(self.started + self.TAP_SECONDS, math.inf)
                valid_tap = (not self.moved and not self.tap_cancelled and
                             not self.scrolling and now <= deadline)
                if self.drag_armed:
                    self.drag_armed = False
                    if valid_tap and self.fingers == 1:
                        # Fast second tap -> immediate double-click.
                        self.pointer.click(right=False)
                        self.pointer.click(right=False)
                    else:
                        # Second touch was aborted/held -> still emit first tap.
                        self.pointer.click(right=False)
                elif valid_tap:
                    if self.fingers == 1:
                        self.pending_tap_at = now + self.DRAG_TAP_WINDOW
                    elif self.fingers == 2:
                        self.pointer.click(right=True)
                    elif self.fingers == 3:
                        self.pointer.click(middle=True)
            self.origins = {}
            self.fingers = 0
            self.scrolling = False
            self.two_finger_origin = None
            self.scroll_fraction = (0.0, 0.0)
        if not raw_contacts:
            self.ignored.clear()
        self.previous = dict(contacts)
        self.last_time = now


class Touchpad:
    def __init__(self, pointer, clock=time.monotonic):
        self.fd = None
        self.gestures = Gestures(pointer, clock)
        self.clock = clock
        self.slot = 0
        self.slots = {}
        self.released = {}
        self.buffer = b''
        self.dropped = False

    def _sync_slots(self, fd):
        import array
        import fcntl
        # Type-B coordinates persist per slot across releases. Read the
        # complete kernel snapshot, including the current slot selector.
        slot_info = array.array('i', [0] * 6)
        fcntl.ioctl(fd, 0x80184540 + ABS_MT_SLOT, slot_info, True)
        current, minimum, maximum = slot_info[:3]
        if minimum != 0 or not 0 <= current <= maximum < 16:
            raise OSError('unsupported Goodix MT slot range')
        state = {}
        for code, key in ((ABS_MT_TRACKING_ID, 'id'), (ABS_MT_POSITION_X, 'x'),
                          (ABS_MT_POSITION_Y, 'y')):
            values = array.array('i', [code] + [-1] * (maximum + 1))
            fcntl.ioctl(fd, 0x8000450a | (len(values) * values.itemsize << 16), values, True)
            for i, value in enumerate(values[1:]):
                state.setdefault(i, {})[key] = value
        self.slots, self.slot = state, current
        return all(point['id'] < 0 for point in state.values())

    def open(self):
        import array
        import fcntl
        fs = HardwareFS()
        device = resolve_touch_device(fs=fs)
        base = Path(fs._device_path(device)) / 'input'
        candidates = []
        for node in base.glob('input*/event*'):
            if not node.name.startswith('event') or not node.name[5:].isdigit():
                continue
            if (Path('/sys/class/input') / node.name).resolve(strict=True) != node:
                continue
            candidates.append(node)
        if len(candidates) != 1:
            raise OSError('configured Goodix input is not uniquely ready')
        node = candidates[0]
        expected = tuple(int(x) for x in (node / 'dev').read_text().strip().split(':'))
        path = '/dev/input/' + node.name
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISCHR(info.st_mode) or (os.major(info.st_rdev), os.minor(info.st_rdev)) != expected:
                raise OSError('Goodix input identity changed')
            fcntl.ioctl(fd, EVIOCGRAB, 1)
            # Use kernel event time, not when poll() happens to drain the queue:
            # scheduling delays must neither lose short taps nor click long holds.
            fcntl.ioctl(fd, EVIOCSCLOCKID, array.array('i', [time.CLOCK_MONOTONIC]))
            initially_idle = self._sync_slots(fd)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        self.released.clear()
        self.buffer = b''
        self.dropped = False
        self.gestures.cancel()
        if initially_idle:
            self.gestures.frame({})

    def cancel(self):
        self.gestures.cancel()

    def next_deadline(self):
        if self.fd is None:
            return None
        return self.gestures.next_deadline()

    def _resync_after_drop(self, timestamp=None):
        """Recover from kernel SYN_DROPPED without crashing the desktop session."""
        self.dropped = False
        self.released.clear()
        self.slots.clear()
        self.gestures.cancel()
        if self.fd is None:
            return
        try:
            initially_idle = self._sync_slots(self.fd)
        except OSError:
            print('mixosd: touchpad resync failed; awaiting clean release', file=sys.stderr)
            return
        if initially_idle:
            self.gestures.frame({}, timestamp=timestamp)

    def _event(self, kind, code, value, enabled, timestamp=None):
        if kind == EV_SYN and code == SYN_DROPPED:
            self.gestures.cancel()
            self.dropped = True
            self.slots.clear()
            self.released.clear()
            return
        if self.dropped:
            # Kernel state was lost. Resync from the live kernel MT snapshot at
            # the next SYN_REPORT rather than killing the graphical session.
            if kind == EV_SYN and code == SYN_REPORT:
                self._resync_after_drop(timestamp=timestamp)
            return
        if kind == EV_ABS:
            if code == ABS_MT_SLOT:
                if not 0 <= value < 16:
                    raise OSError('Goodix slot outside supported range')
                self.slot = value
            elif code == ABS_MT_TRACKING_ID:
                # Release changes only the tracking ID. Linux suppresses
                # unchanged coordinates on the next tap in the same position.
                point = self.slots.setdefault(self.slot, {})
                if point.get('id', -1) >= 0 and point['id'] != value:
                    # Keep movement just before UP, even when UP and the last
                    # coordinates share a SYN_REPORT and no active slot remains.
                    self.released[point['id']] = dict(point)
                point['id'] = value
            elif code in (ABS_MT_POSITION_X, ABS_MT_POSITION_Y):
                if not 0 <= value <= 4096:
                    raise OSError('Goodix position outside supported range')
                self.slots.setdefault(self.slot, {'id': -1})['x' if code == ABS_MT_POSITION_X else 'y'] = value
        elif kind == EV_SYN and code == SYN_REPORT:
            released, self.released = self.released, {}
            if not enabled:
                self.gestures.cancel()
                return
            active = [point for point in self.slots.values() if point.get('id', -1) >= 0]
            if (any('x' not in point or 'y' not in point
                    for point in [*active, *released.values()]) or
                    len({point['id'] for point in active}) != len(active)):
                self.gestures.cancel()
                return
            contacts = {p['id']: (p['x'], p['y']) for p in active}
            known = self.gestures.previous.keys() | self.gestures.ignored
            if (released.keys() - known or
                    released.keys() & contacts.keys()):
                # A down/up hidden inside one frame or a reused tracking ID is
                # ambiguous. Do not collapse it into an apparent single tap.
                self.gestures.cancel()
            self.gestures.frame(contacts, timestamp=timestamp,
                                released={ident: (p['x'], p['y']) for ident, p in released.items()})

    def poll(self, enabled=True):
        if self.fd is None:
            return
        if not enabled:
            self.gestures.cancel()
        for _ in range(16):
            try:
                chunk = os.read(self.fd, EVENT.size * 64)
            except BlockingIOError:
                break
            if not chunk:
                raise OSError('Goodix input disconnected')
            self.buffer += chunk
            complete = len(self.buffer) // EVENT.size * EVENT.size
            for at in range(0, complete, EVENT.size):
                seconds, micros, kind, code, value = EVENT.unpack_from(self.buffer, at)
                self._event(kind, code, value, enabled, timestamp=seconds + micros / 1_000_000)
            self.buffer = self.buffer[complete:]
        if enabled:
            self.gestures.flush(self.clock())

    def close(self):
        fd, self.fd = self.fd, None
        self.gestures.cancel()
        self.slots.clear()
        self.released.clear()
        self.buffer = b''
        self.dropped = False
        if fd is not None:
            os.close(fd)  # Releases EVIOCGRAB, even after a read/write failure.
