"""Bounded ordinary-user control of the actual LCD and TypixDeck audio sink.

The hardware paths are fixed; no path, command or sink ID comes from USB. Work
runs outside the serial loop so a slow audio service cannot starve heartbeats.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import stat
import subprocess
import time

PENDING = object()
SINK_NAME = 'alsa_output.usb-TypixDeck_TypixDeck_UAC_CDC_TD0720-00.analog-stereo'
BACKLIGHT = Path('/sys/devices/platform/backlight_pwm/backlight/backlight_pwm')
SINK_RETRIES = 5
SINK_RETRY_DELAY = 0.25


def percentages(brightness, volume):
    if type(brightness) is not int or not 10 <= brightness <= 100 or brightness % 10:
        raise ValueError('brightness must be a 10-percent step in 10..100')
    if type(volume) is not int or not 0 <= volume <= 100:
        raise ValueError('volume must be in 0..100')
    return brightness, volume


class SystemControls:
    def __init__(self, run=subprocess.run, backlight=BACKLIGHT, sleep=time.sleep):
        self.run, self.backlight, self.sleep = run, Path(backlight), sleep

    def _command(self, *args):
        env = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C',
               'XDG_RUNTIME_DIR': '/run/user/%d' % os.getuid(),
               'PIPEWIRE_REMOTE': 'pipewire-0'}
        result = self.run(['/usr/bin/wpctl', *args], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1.0,
                          check=False, text=True)
        if result.returncode or len(result.stdout) > 16384:
            raise OSError('TypixDeck audio control failed')
        return result.stdout

    def _sink(self):
        # At boot, WirePlumber can still be bringing up the USB audio node
        # shortly after user@1000.service starts. Retry only transient wpctl
        # failures or the placeholder auto_null sink; fail immediately if
        # another real sink (such as HDMI) is default.
        for attempt in range(SINK_RETRIES):
            try:
                text = self._command('inspect', '@DEFAULT_AUDIO_SINK@')
            except OSError:
                if attempt + 1 >= SINK_RETRIES:
                    raise
                self.sleep(SINK_RETRY_DELAY)
                continue
            identifier = re.match(r'id (\d+), type PipeWire:Interface:Node', text)
            name = re.search(r'^\s*\*?\s*node\.name = "([^"\n]+)"$', text, re.M)
            if identifier is not None and name is not None and name[1] == SINK_NAME:
                return identifier[1]
            if name is not None and name[1] == 'auto_null' and attempt + 1 < SINK_RETRIES:
                self.sleep(SINK_RETRY_DELAY)
                continue
            raise OSError('default sink is not the verified TypixDeck USB audio device')
        raise OSError('TypixDeck audio control failed')

    def _level(self, name, write=None):
        if name not in ('brightness', 'max_brightness'):
            raise ValueError('fixed backlight attribute required')
        path = self.backlight / name
        if path.is_symlink() or self.backlight.resolve(strict=True) != self.backlight:
            raise OSError('unexpected backlight path')
        flags = (os.O_WRONLY if write is not None else os.O_RDONLY) | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
                raise OSError('backlight attribute must be kernel/root owned')
            if write is not None:
                data = str(write).encode('ascii')
                if os.write(fd, data) != len(data):
                    raise OSError('short backlight write')
                return write
            return int(os.read(fd, 32).decode('ascii').strip())
        finally:
            os.close(fd)

    def snapshot(self):
        maximum, raw = self._level('max_brightness'), self._level('brightness')
        if not 1 <= maximum <= 65535 or not 0 <= raw <= maximum:
            raise OSError('invalid backlight range')
        brightness = max(1, min(10, (raw * 10 + maximum // 2) // maximum)) * 10
        text = self._command('get-volume', self._sink()).strip()
        match = re.fullmatch(r'Volume: ([0-9]+(?:\.[0-9]+)?)( \[MUTED\])?', text)
        if not match:
            raise OSError('invalid audio volume response')
        volume = 0 if match[2] else min(100, max(0, round(float(match[1]) * 100)))
        return brightness, volume

    def apply(self, brightness, volume):
        percentages(brightness, volume)
        maximum = self._level('max_brightness')
        if not 1 <= maximum <= 65535:
            raise OSError('invalid backlight range')
        node = self._sink()
        self._level('brightness', max(1, (brightness * maximum + 50) // 100))
        self._command('set-volume', node, '%.2f' % (volume / 100))
        self._command('set-mute', node, '0' if volume else '1')
        return self.snapshot()


class ControlWorker:
    def __init__(self, backend=None):
        self.backend = backend or SystemControls()
        self.pool = self.future = self.token = None

    def start(self, token, values=None):
        if self.future is not None:
            return False
        if values is not None:
            percentages(*values)
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='mixos-controls')
        self.token = token
        self.future = (self.pool.submit(self.backend.snapshot) if values is None else
                       self.pool.submit(self.backend.apply, *values))
        return True

    def poll(self):
        if self.future is None or not self.future.done():
            return PENDING
        token, future = self.token, self.future
        self.token = self.future = None
        try:
            return token, percentages(*future.result()), None
        except Exception as exc:
            return token, None, type(exc).__name__ + ': ' + str(exc)
