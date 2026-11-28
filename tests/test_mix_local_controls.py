"""Host fault injection for the real local-control functions in main.c.

Run: py -3.12 -m unittest discover -s tests -p test_mix_local_controls.py -v
Only a temporary host executable is built; no firmware build, USB, or flash.
The keyboard API supplies a device-reported REQUESTED level, not a physical
PWM measurement. Peripheral stubs validate main's policy and call ordering;
they do not validate the keyboard driver's queue implementation or hardware.
"""
from pathlib import Path
import re
import shutil
import subprocess
import unittest

from test_mix_health import HEADERS, HarnessDirectory, function

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "firmware/esp32s3/main"


def extract_controls(text):
    """Preserve production bodies and control-state initializers verbatim."""
    declarations = re.search(r"static int brightness\s*=.*?;", text)
    if declarations is None:
        raise AssertionError("main brightness/volume declaration was not found")
    state_start = text.index("static bool light_feedback_pending;")
    state_end = text.index("static void adjust_brightness(", state_start)
    bodies = [function(text, name) for name in (
        "static uint32_t clock_ms(",
        "static esp_err_t apply_brightness(",
        "static void adjust_brightness(",
        "static void adjust_volume(",
        "static void adjust_keyboard_light(",
        "static void keyboard_light_feedback_tick(void){",
        "static void key_event(",
    )]
    backlight_hold = re.search(r"static bool s_backlight_held;", text)
    if backlight_hold is None:
        raise AssertionError("main backlight hold declaration was not found")
    return "\n".join([declarations.group(), backlight_hold.group(), text[state_start:state_end], *bodies])


def extract_touch_sampling(text):
    start = text.index('/* Touch sampling state:')
    end = text.index('/* End touch sampling state. */', start)
    return text[start:end]


def extract_touch_poll(text):
    """Use the actual queue drain/recovery/sample sequence from the owner loop."""
    app = function(text, 'void app_main(')
    start = app.index('        dispatch_touch();', app.index('/* Drain previous display-wait input'))
    # The physical owner now wraps this same local poll sequence in an
    # ESP-only gate. Extract the complete sequence, not the enclosing else
    # branch which services the keyboard while Linux owns the display.
    end = app.index('dispatch_touch();', app.index('sample_touch(clock_ms(),true);', start)) + len('dispatch_touch();')
    return app[start:end]


class LocalControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        clang = shutil.which("clang")
        if not clang:
            raise unittest.SkipTest("clang unavailable")
        directory = HarnessDirectory(prefix="mix-local-controls-")
        cls.addClassCleanup(directory.cleanup)
        tmp = Path(directory.name)
        text = (MAIN / "main.c").read_text(encoding="utf-8")
        headers = {
            **HEADERS,
            "esp_err.h": HEADERS["esp_err.h"] + "\n#define ESP_ERR_NOT_FOUND 5\n",
            "driver/i2c_master.h": "#pragma once\ntypedef void *i2c_master_dev_handle_t;\ntypedef void *i2c_master_bus_handle_t;\n",
            "main_local_controls.h": extract_controls(text),
            "main_touch_poll.h": extract_touch_poll(text),
            "main_touch_sampling.h": extract_touch_sampling(text),
            "main_touch_recovery.h": function(text, "static esp_err_t recover_touch("),
        }
        for name, contents in headers.items():
            path = tmp / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")
        cls.exe = tmp / "local_controls.exe"
        build = subprocess.run(
            [clang, "-std=c11", "-Wall", "-Wextra", "-Werror",
             "-I", str(tmp), "-I", str(MAIN),
             str(ROOT / "tests/test_mix_local_controls_host.c"), "-o", str(cls.exe)],
            capture_output=True, text=True, timeout=60,
        )
        if build.returncode:
            raise AssertionError(build.stdout + build.stderr)

    def run_case(self, name):
        # A fresh process resets main's private state for each fault scenario.
        run = subprocess.run([str(self.exe), name], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, f"{name}:\n{run.stdout}{run.stderr}")
        self.assertIn(f"PASS {name}", run.stdout)

    def test_brightness_clamps_and_preserves_darkness(self):
        self.run_case("brightness_bounds")

    def test_ledc_set_failure_does_not_commit_or_update(self):
        self.run_case("brightness_set_failure")

    def test_ledc_update_failure_does_not_commit(self):
        self.run_case("brightness_update_failure")

    def test_audio_failure_does_not_commit_or_publish_volume(self):
        self.run_case("volume_failure")

    def test_volume_clamps_and_key_steps(self):
        self.run_case("volume_bounds")

    def test_rapid_keyboard_steps_accumulate_target_and_wait_for_report(self):
        self.run_case("keyboard_rapid")

    def test_keyboard_steps_survive_writes_before_device_report_catches_up(self):
        self.run_case("keyboard_stale_report")

    def test_keyboard_target_wraps_modulo_nine(self):
        self.run_case("keyboard_wrap")

    def test_keyboard_write_success_alone_is_not_feedback(self):
        self.run_case("keyboard_report")

    def test_keyboard_unavailable_feedback(self):
        self.run_case("keyboard_offline")

    def test_keyboard_feedback_timeout_and_no_late_success(self):
        self.run_case("keyboard_timeout")

    def test_keyboard_timeout_is_relative_to_latest_step(self):
        self.run_case("keyboard_timeout_restart")

    def test_keyboard_timeout_handles_millisecond_wraparound(self):
        self.run_case("keyboard_timeout_wrap")

    def test_text_routes_to_ui_or_terminal_and_reports_send_failure(self):
        self.run_case("text_routing")

    def test_wait_sampling_retains_swipe_and_tap_edges_without_ui_reentry(self):
        self.run_case('touch_wait_edges')

    def test_wait_sampling_defers_errors_and_hardware_recovery(self):
        self.run_case('touch_wait_fault')

    def test_wait_queue_overflow_cancels_without_fabricating_release(self):
        self.run_case('touch_wait_overflow')

    def test_dispatch_feedback_can_sample_without_replaying_current_event(self):
        self.run_case('touch_wait_reentrant')

    def test_gt911_normal_release_preserves_latest_contact(self):
        self.run_case("touch_release")

    def test_gt911_errors_cancel_without_synthesizing_release(self):
        self.run_case("touch_error")

    def test_gt911_no_frame_grace_and_poll_interval(self):
        self.run_case("touch_no_frame")

    def test_gt911_recovers_after_three_errors_but_not_idle(self):
        self.run_case("touch_recovery")

    def test_gt911_recovery_retains_handle_and_retries_failures(self):
        self.run_case("touch_recovery_failures")

    def test_gt911_retry_and_clock_wraparound(self):
        self.run_case("touch_retry_wrap")


if __name__ == "__main__":
    unittest.main()
