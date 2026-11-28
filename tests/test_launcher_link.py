"""Native launcher transport against the real C link, under sanitizers."""
import unittest
from _support import ROOT, host_run, posix_path, require_host_cc
from test_link_update import HEADERS


class LauncherLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = require_host_cc()
        out = ROOT / 'build/host-launcher-link'
        for name, content in HEADERS.items():
            path = out / 'stubs' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        cls.exe = out / 'launcher-link'
        host_run([cc, '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-misleading-indentation',
                  '-g', '-O1', '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                  '-fno-omit-frame-pointer', '-no-pie',
                  '-I' + posix_path(out / 'stubs'), posix_path(ROOT / 'tests/test_launcher_link_host.c'),
                  posix_path(ROOT / 'firmware/esp32s3/main/mix_protocol.c'),
                  posix_path(ROOT / 'firmware/esp32s3/main/mix_terminal.c'), '-lm', '-o', posix_path(cls.exe)])

    def test_native_icons_atomic_chunks_stale_page_missing_timeout_and_queue_limits(self):
        self.assertIn('PASS launcher icons', host_run([posix_path(self.exe), 'icons']))

    def test_completed_icons_survive_pages_views_and_unchanged_catalog_refresh(self):
        self.assertIn('PASS launcher iconscache', host_run([posix_path(self.exe), 'iconscache']))

    def test_all_128_icons_cached_and_bounds_checked(self):
        self.assertIn('PASS launcher iconslimit', host_run([posix_path(self.exe), 'iconslimit']))

    def test_allocation_failure_retains_hits_and_retries_on_next_visit(self):
        self.assertIn('PASS launcher iconsmemory', host_run([posix_path(self.exe), 'iconsmemory']))

    def test_snapshot_and_completed_icons_survive_disconnect_and_new_epoch(self):
        self.assertIn('PASS launcher iconsreconnect', host_run([posix_path(self.exe), 'iconsreconnect']))

    def test_full_metadata_identity_remaps_and_frees_only_changed_or_deleted_entries(self):
        self.assertIn('PASS launcher iconsmetadata', host_run([posix_path(self.exe), 'iconsmetadata']))

    def test_partial_failed_refreshes_preserve_snapshot_and_fence_old_frames(self):
        self.assertIn('PASS launcher iconsrefresh', host_run([posix_path(self.exe), 'iconsrefresh']))

    def test_missing_icons_retry_after_catalog_refresh_or_host_restart(self):
        self.assertIn('PASS launcher iconsfailures', host_run([posix_path(self.exe), 'iconsfailures']))

    def test_shared_controls_identity_percentages_reconnect_and_host_changes(self):
        self.assertIn('PASS launcher controls', host_run([posix_path(self.exe), 'controls']))
