"""Offline tests for CM5 multi-mode fan controller and protocol wiring."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'linux'))
import hybrid_fan as fan
from protocol import Frame, Decoder, Channel as C, Type as T
import mixosd


class FakeFanIO:
    def __init__(self, temp_c=52.0, allow_write=True):
        self.temp_c = temp_c
        self.allow_write = allow_write
        self.thermal_enabled = True
        self.pwm = 130
        self.writes = []

    def read_temp_c(self):
        return self.temp_c

    def read_thermal_mode(self):
        return 'enabled' if self.thermal_enabled else 'disabled'

    def set_thermal_mode(self, enabled):
        if not self.allow_write:
            return False
        self.thermal_enabled = enabled
        self.writes.append(('thermal', enabled))
        return True

    def set_pwm(self, value):
        if not self.allow_write:
            return False
        self.pwm = value
        self.writes.append(('pwm', value))
        return True


class FanCurveTests(unittest.TestCase):
    def test_silent_balanced_turbo_max_curves_and_hysteresis(self):
        # Silent: passive until 58 C, low-noise ramp, 5 C hysteresis, 80 C safety.
        self.assertEqual(fan.curve_pwm(fan.FAN_SILENT, 55.0, 0), (0, 0))
        self.assertEqual(fan.curve_pwm(fan.FAN_SILENT, 58.0, 0), (70, 1))
        self.assertEqual(fan.curve_pwm(fan.FAN_SILENT, 54.0, 1), (70, 1))
        self.assertEqual(fan.curve_pwm(fan.FAN_SILENT, 53.0, 1), (0, 0))
        self.assertEqual(fan.curve_pwm(fan.FAN_SILENT, 80.0, 0), (255, 4))
        # Balanced: official 50/60/67.5/75 C -> 130/180/220/255.
        self.assertEqual(fan.curve_pwm(fan.FAN_BALANCED, 49.0, 0), (0, 0))
        self.assertEqual(fan.curve_pwm(fan.FAN_BALANCED, 50.0, 0), (130, 1))
        self.assertEqual(fan.curve_pwm(fan.FAN_BALANCED, 67.5, 1), (220, 3))
        self.assertEqual(fan.curve_pwm(fan.FAN_BALANCED, 75.0, 3), (255, 4))
        # Turbo: always-on cool baseline, aggressive ramp, full speed at 68 C.
        self.assertEqual(fan.curve_pwm(fan.FAN_TURBO, 35.0, 0), (105, 0))
        self.assertEqual(fan.curve_pwm(fan.FAN_TURBO, 52.0, 0), (200, 2))
        self.assertEqual(fan.curve_pwm(fan.FAN_TURBO, 68.0, 2), (255, 4))
        # Max: locked 255 at any temperature.
        self.assertEqual(fan.curve_pwm(fan.FAN_MAX, 30.0, 0), (255, 0))
        # Missing temperature fails safe to 255 in non-max curves.
        self.assertEqual(fan.curve_pwm(fan.FAN_SILENT, None, 0)[0], 255)

    def test_controller_persists_switches_and_restores_safe_on_exit(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / 'fan-mode.json'
            io = FakeFanIO(temp_c=52.0)
            now = [0.0]
            ctrl = fan.FanController(io=io, state_path=state, clock=lambda: now[0])
            self.assertEqual(ctrl.mode, fan.FAN_BALANCED)
            # Switch to Max -> disables kernel zone, locks PWM=255, saves state.
            self.assertEqual(ctrl.set_mode(fan.FAN_MAX), (fan.FAN_MAX, True))
            self.assertFalse(io.thermal_enabled)
            self.assertEqual(io.pwm, 255)
            # Reload from disk preserves Max.
            ctrl2 = fan.FanController(io=io, state_path=state, clock=lambda: now[0])
            self.assertEqual(ctrl2.mode, fan.FAN_MAX)
            # Switch to Silent at 52 C -> passive 0 PWM.
            self.assertEqual(ctrl2.set_mode(fan.FAN_SILENT), (fan.FAN_SILENT, True))
            self.assertEqual(io.pwm, 0)
            # Temperature spikes to 67 C -> next tick after interval ramps to 105.
            io.temp_c = 67.0
            now[0] = 3.0
            ctrl2.tick()
            self.assertEqual(io.pwm, 105)
            # Switch back to Balanced -> snaps PWM then re-enables kernel thermal zone.
            self.assertEqual(ctrl2.set_mode(fan.FAN_BALANCED), (fan.FAN_BALANCED, True))
            self.assertTrue(io.thermal_enabled)
            # Switch to Turbo then restore_safe re-enables kernel thermal governance.
            ctrl2.set_mode(fan.FAN_TURBO)
            self.assertFalse(io.thermal_enabled)
            ctrl2.restore_safe()
            self.assertTrue(io.thermal_enabled)

    def test_link_fan_mode_wire_and_status_reporting(self):
        import struct
        with tempfile.TemporaryDirectory() as td:
            io = FakeFanIO(temp_c=50.0)
            ctrl = fan.FanController(io=io, state_path=Path(td) / 'fan.json', clock=lambda: 10.0)
            link = mixosd.Link(lambda *a: None, clock=lambda: 10.0, fan=ctrl)
            link.feed(Frame(C.CONTROL, T.HELLO, 42, 0, 1, struct.pack('<HH', 512, 4096)).encode())
            link.tx.parts.clear()
            link.tx.size = 0
            link.feed(Frame(C.APP, T.FAN_MODE_SET, 42, 77, 2, bytes((fan.FAN_TURBO,))).encode())
            raw = b''.join(link.tx.parts)
            frames = list(Decoder().feed(raw))
            self.assertEqual(len(frames), 1)
            self.assertEqual((frames[0].type, frames[0].session, frames[0].payload),
                             (T.FAN_MODE_STATE, 77, bytes((fan.FAN_TURBO, 0))))
            sample = link.metrics.sample()
            self.assertEqual(sample['fan_mode'], fan.FAN_TURBO)
            # Invalid mode rejected with ERROR.
            link.tx.parts.clear()
            link.tx.size = 0
            link.feed(Frame(C.APP, T.FAN_MODE_SET, 42, 78, 3, bytes((9,))).encode())
            err = list(Decoder().feed(b''.join(link.tx.parts)))
            self.assertEqual(err[0].type, T.ERROR)


if __name__ == '__main__':
    unittest.main()
