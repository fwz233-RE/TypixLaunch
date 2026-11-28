"""Bounded ordinary-user CM5 cooling fan controller with gaming-laptop curves.

Controls only the verified platform cooling_fan hwmon PWM node and cpu-thermal
zone mode (granted via narrow udev rule 72-mixos-fan.rules; zero root daemon).
Mode selection persists privately under ~/.local/share/mixos/fan-mode.json.

Modes:
  0 = Silent   : passive below 58 C, low-noise ramp, 80 C safety ceiling
  1 = Balanced : kernel default closed-case curve (50/60/67.5/75 C)
  2 = Turbo    : proactive early cooling for sustained load / gaming
  3 = Max      : continuous 100% PWM full speed
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import time

FAN_SILENT = 0
FAN_BALANCED = 1
FAN_TURBO = 2
FAN_MAX = 3
FAN_MODE_COUNT = 4
DEFAULT_MODE = FAN_BALANCED

# Hard thermal protection in software-managed modes.
SAFETY_TEMP_C = 80.0
UPDATE_INTERVAL = 2.0

# Empirical curves for the 30x30mm Delta AFB0305HA on TypixDeck CM5
# (verified PWM 50 -> 2590 RPM, 70 -> 3860 RPM, 105 -> 5500 RPM,
# 130 -> 6600 RPM, 155 -> 7500 RPM, 200 -> 8900 RPM, 255 -> 10585 RPM).
# Format: (base_pwm, hysteresis_c, ((trip_temp_c, pwm), ...))
CURVES = {
    FAN_SILENT: (0, 5.0, ((58.0, 70), (66.0, 105), (73.0, 155), (80.0, 255))),
    FAN_BALANCED: (0, 5.0, ((50.0, 130), (60.0, 180), (67.5, 220), (75.0, 255))),
    FAN_TURBO: (105, 4.0, ((42.0, 155), (52.0, 200), (60.0, 235), (68.0, 255))),
    FAN_MAX: (255, 0.0, ()),
}


def valid_mode(mode) -> int:
    if type(mode) is not int or not 0 <= mode < FAN_MODE_COUNT:
        raise ValueError('fan mode must be in 0..3')
    return mode


def curve_pwm(mode: int, temp_c: float | None, prev_tier: int = 0) -> tuple[int, int]:
    """Compute (pwm, new_tier) with upward trip and downward hysteresis."""
    mode = valid_mode(mode)
    if mode == FAN_MAX:
        return 255, 0
    if temp_c is None or not math.isfinite(temp_c) or temp_c >= SAFETY_TEMP_C:
        return 255, len(CURVES[mode][2])
    base_pwm, hyst, steps = CURVES[mode]
    tier = max(0, min(len(steps), int(prev_tier)))
    while tier < len(steps) and temp_c >= steps[tier][0]:
        tier += 1
    while tier > 0 and temp_c <= steps[tier - 1][0] - hyst:
        tier -= 1
    pwm = base_pwm if tier == 0 else steps[tier - 1][1]
    return pwm, tier


class SysfsFanIO:
    """Strict sysfs reader/writer pinned to cooling_fan hwmon and cpu-thermal."""

    HWMON_ROOT = Path('/sys/class/hwmon')
    THERMAL_ZONE = Path('/sys/class/thermal/thermal_zone0')

    def __init__(self, hwmon_root=None, thermal_zone=None):
        self.hwmon_root = Path(hwmon_root) if hwmon_root is not None else self.HWMON_ROOT
        self.thermal_zone = Path(thermal_zone) if thermal_zone is not None else self.THERMAL_ZONE

    def _pwm_path(self) -> Path | None:
        try:
            if not self.hwmon_root.is_dir():
                return None
            entries = sorted(self.hwmon_root.iterdir())
        except OSError:
            return None
        for entry in entries:
            try:
                name = (entry / 'name').read_text(encoding='ascii').strip().lower()
            except (OSError, UnicodeError):
                continue
            if name in ('pwmfan', 'emc2301'):
                candidate = entry / 'pwm1'
                if candidate.exists() and not candidate.is_symlink():
                    return candidate
        return None

    def _write_attr(self, path: Path, text: str) -> bool:
        if path.is_symlink():
            return False
        flags = os.O_WRONLY | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(path, flags)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return False
                data = text.encode('ascii')
                return os.write(fd, data) == len(data)
            finally:
                os.close(fd)
        except OSError:
            return False

    def read_temp_c(self) -> float | None:
        try:
            raw = int((self.thermal_zone / 'temp').read_text(encoding='ascii').strip())
            if -40000 <= raw <= 150000:
                return round(raw / 1000.0, 1)
        except (OSError, ValueError):
            pass
        return None

    def read_thermal_mode(self) -> str | None:
        try:
            return (self.thermal_zone / 'mode').read_text(encoding='ascii').strip()
        except OSError:
            return None

    def set_thermal_mode(self, enabled: bool) -> bool:
        target = 'enabled' if enabled else 'disabled'
        current = self.read_thermal_mode()
        if current == target:
            return True
        return self._write_attr(self.thermal_zone / 'mode', target + '\n')

    def set_pwm(self, value: int) -> bool:
        if type(value) is not int or not 0 <= value <= 255:
            raise ValueError('pwm must be in 0..255')
        path = self._pwm_path()
        if path is None:
            return False
        return self._write_attr(path, f'{value}\n')


class FanController:
    """Manages fan mode persistence and closed-loop thermal PWM regulation."""

    def __init__(self, *, io=None, state_path=None, clock=time.monotonic):
        self.io = io or SysfsFanIO()
        self.clock = clock
        self.state_path = Path(state_path) if state_path is not None else self._default_state_path()
        self._mode = self._load_mode()
        self._tier = 0
        self._last_pwm = None
        self._last_tick = -UPDATE_INTERVAL
        self._applied_once = False

    @staticmethod
    def _default_state_path() -> Path | None:
        home = os.environ.get('HOME', '')
        if not home or home == '/':
            return None
        return Path(home) / '.local/share/mixos/fan-mode.json'

    @property
    def mode(self) -> int:
        return self._mode

    def _load_mode(self) -> int:
        if self.state_path is None:
            return DEFAULT_MODE
        try:
            if self.state_path.is_symlink() or not self.state_path.is_file():
                return DEFAULT_MODE
            data = json.loads(self.state_path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and type(data.get('mode')) is int:
                return valid_mode(data['mode'])
        except (OSError, ValueError):
            pass
        return DEFAULT_MODE

    def _save_mode(self) -> None:
        if self.state_path is None:
            return
        try:
            parent = self.state_path.parent
            if any(p.is_symlink() for p in (parent, *parent.parents)):
                return
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = parent / (self.state_path.name + '.tmp')
            flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC |
                     getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
            fd = os.open(tmp, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump({'mode': self._mode}, stream)
                    stream.write('\n')
                    stream.flush()
                fd = None
            finally:
                if fd is not None:
                    os.close(fd)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def set_mode(self, mode: int) -> tuple[int, bool]:
        mode = valid_mode(mode)
        self._mode = mode
        self._tier = 0
        self._last_pwm = None
        self._save_mode()
        ok = self.apply(force=True)
        self._last_tick = self.clock()
        return self._mode, ok

    def apply(self, *, force: bool = False) -> bool:
        temp_c = self.io.read_temp_c()
        if self._mode == FAN_BALANCED:
            pwm, self._tier = curve_pwm(FAN_BALANCED, temp_c, self._tier)
            # Snap PWM immediately before handing control back to kernel step_wise
            # so stepping down from Max/Turbo is responsive rather than multi-second.
            if force or not self._applied_once:
                self.io.set_pwm(pwm)
            ok = self.io.set_thermal_mode(True)
            self._last_pwm = pwm if ok else None
            self._applied_once = self._applied_once or ok
            return ok
        pwm, self._tier = curve_pwm(self._mode, temp_c, self._tier)
        if not self.io.set_thermal_mode(False):
            return False
        if force or pwm != self._last_pwm or not self._applied_once:
            if not self.io.set_pwm(pwm):
                # Never leave kernel thermal zone disabled if PWM write fails.
                self.io.set_thermal_mode(True)
                return False
            self._last_pwm = pwm
        self._applied_once = True
        return True

    def tick(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        if not math.isfinite(now):
            return
        if self._applied_once and now >= self._last_tick and now - self._last_tick < UPDATE_INTERVAL:
            return
        self._last_tick = now
        try:
            self.apply(force=not self._applied_once)
        except OSError:
            pass

    def restore_safe(self) -> None:
        """Restore kernel thermal governance on service exit so SoC stays protected."""
        try:
            self.io.set_thermal_mode(True)
        except OSError:
            pass
        self._last_pwm = None
        self._applied_once = False
