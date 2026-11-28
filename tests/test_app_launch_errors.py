"""Real link launch failure outcomes, including close ACK and stale sessions."""
import unittest
from _support import ROOT, host_run, posix_path, require_host_cc
from test_link_update import HEADERS


class AppLaunchErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = require_host_cc()
        out = ROOT / 'build/host-app-launch-errors'
        for name, content in HEADERS.items():
            path = out / 'stubs' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        cls.exe = out / 'launch-errors'
        host_run([cc, '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-misleading-indentation',
                  '-g', '-O1', '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-no-pie',
                  '-I' + posix_path(out / 'stubs'), posix_path(ROOT / 'tests/test_app_launch_errors_host.c'),
                  posix_path(ROOT / 'firmware/esp32s3/main/mix_protocol.c'),
                  posix_path(ROOT / 'firmware/esp32s3/main/mix_terminal.c'), '-lm', '-o', posix_path(cls.exe)])

    def test_error_retained_after_close_ack_new_launch_clears_and_stale_error_ignored(self):
        self.assertIn('PASS launch error refusal', host_run([posix_path(self.exe), 'refusal']))

    def test_timed_out_launch_has_terminal_outcome(self):
        self.assertIn('PASS launch error timeout', host_run([posix_path(self.exe), 'timeout']))

    def test_unsuccessful_exit_is_not_an_infinite_wait(self):
        self.assertIn('PASS launch error exit', host_run([posix_path(self.exe), 'exit']))

    def test_graphical_failure_and_handoff_error_survive_stop(self):
        self.assertIn('PASS launch error dynamic', host_run([posix_path(self.exe), 'dynamic']))
