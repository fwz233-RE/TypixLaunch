"""Real ESP link APP/session tests under ASan/UBSan, no hardware."""
import unittest
from _support import ROOT, host_run, posix_path, require_host_cc
from test_link_update import HEADERS


class HybridLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = require_host_cc()
        out = ROOT / 'build/host-hybrid-link'
        for name, content in HEADERS.items():
            p = out / 'stubs' / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding='utf-8')
        cls.exe = out / 'hybrid-link'
        host_run([cc, '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-misleading-indentation',
                  '-g', '-O1', '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                  '-fno-omit-frame-pointer', '-no-pie',
                  '-I' + posix_path(out / 'stubs'), posix_path(ROOT / 'tests/test_hybrid_link_host.c'),
                  posix_path(ROOT / 'firmware/esp32s3/main/mix_protocol.c'),
                  posix_path(ROOT / 'firmware/esp32s3/main/mix_terminal.c'), '-lm', '-o', posix_path(cls.exe)])

    def test_manifest_atomicity_utf8_and_stale_frames(self):
        self.assertIn('PASS hybrid manifest', host_run([posix_path(self.exe), 'manifest']))

    def test_retained_snapshot_is_display_only_until_new_epoch_list_is_ready(self):
        self.assertIn('PASS hybrid snapshot', host_run([posix_path(self.exe), 'snapshot']))

    def test_close_ack_retry_identity_and_epoch_fence(self):
        self.assertIn('PASS hybrid terminal', host_run([posix_path(self.exe), 'terminal']))

    def test_display_claim_release_and_failure(self):
        self.assertIn('PASS hybrid display', host_run([posix_path(self.exe), 'display']))

