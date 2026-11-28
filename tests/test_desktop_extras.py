"""Fixed managed desktop/game configuration; no SSH, packages or devices."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'linux'))
import stage_desktop_extras as extras
from desktop_catalog import CatalogEntry, DesktopCatalog
from hybrid_display import DisplaySupervisor

try:
    from PIL import Image
except ImportError:
    Image = None

BASE = ('[core]\nidle-time=0\nrequire-input=false\nxwayland=false\n'
        '[output]\nname=DPI-1\nmode=current\nscale=2\n'
        '[shell]\npanel-position=none\nlocking=false\n')


class DesktopExtrasTests(unittest.TestCase):
    def test_configs_preserve_output_and_scope_panel_to_desktop(self):
        normal, desktop = extras.weston_configs(BASE)
        for text in (normal, desktop):
            self.assertIn('name=DPI-1\nmode=current', text)
            self.assertIn('[input-method]\npath=/usr/bin/fcitx5', text)
            self.assertIn('locking=false', text)
            self.assertIn('xwayland=false', text)
        self.assertIn('scale=2', normal)
        self.assertIn('scale=2', desktop)
        self.assertNotIn('background-type=solid', desktop)
        self.assertNotIn('panel-length=', desktop)
        self.assertIn('background-color=0xffe8edf3', desktop)
        self.assertIn('panel-color=0xff334155', desktop)
        self.assertIn('--start-maximized', desktop)
        self.assertIn('--profile=mixos-desktop-v3', desktop)
        self.assertNotIn('--force-device-scale-factor', desktop)
        self.assertNotIn('--window-size=512,340', desktop)
        self.assertIn('panel-position=none', normal)
        self.assertNotIn('[launcher]', normal)
        self.assertIn('panel-position=top', desktop)
        self.assertEqual(desktop.count('[launcher]'), 5)
        self.assertNotIn('--no-sandbox', desktop)
        # Weston must never see the unbounded package artwork again.
        self.assertNotIn('/usr/share/icons/', desktop)
        self.assertNotIn('/usr/share/libretro/assets/', desktop)
        self.assertNotIn('/usr/share/weston/terminal.png', desktop)
        for name, _, command in extras.LAUNCHERS:
            self.assertIn('[launcher]\nicon=' + extras.panel_icon_path(name) +
                          '\npath=' + command + '\n', desktop)
        for key in ('panel-length=', 'panel-height=', 'icon-size='):
            self.assertNotIn(key, desktop)  # These are not Weston shell options.

    def test_browser_profile_fills_native_output_without_affecting_normal_apps(self):
        normal, _ = extras.weston_configs(BASE)
        browser = extras.browser_config(normal)
        self.assertIn('name=DPI-1\nmode=current\nscale=1', browser)
        self.assertIn('shell=kiosk-shell.so', browser)
        self.assertIn('panel-position=none', browser)
        self.assertIn('path=/usr/bin/fcitx5', browser)
        self.assertIn('scale=2', normal)
        self.assertNotIn('[launcher]', browser)
        for source in (normal.replace('DPI-1', 'HDMI-A-1'), normal.replace('scale=2', 'scale=1')):
            with self.assertRaises(ValueError):
                extras.browser_config(source)

    def test_uninspected_display_is_rejected(self):
        for source in (BASE.replace('DPI-1', 'HDMI-A-1'), BASE.replace('scale=2', 'scale=1')):
            with self.assertRaises(ValueError):
                extras.weston_configs(source)

    def test_stage_has_fixed_files_hashes_and_preserves_existing_session(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'stage'
            extras.stage(dest)
            manifest = json.loads((dest / 'manifest.json').read_text())
            self.assertEqual(set(manifest), set(extras.FILES))
            for name, expected in manifest.items():
                self.assertEqual(hashlib.sha256((dest / name).read_bytes()).hexdigest(), expected)
            for name in extras.FILES:
                self.assertNotIn(b'\r', (dest / name).read_bytes())
            self.assertIn('freedoom1.wad', (dest / 'mixos-doom.desktop').read_text())
            with self.assertRaises(FileExistsError):
                extras.stage(dest)

    def test_windows_text_sources_are_normalized_before_hashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in extras.FILES:
                source = root / 'linux' / ('applications/' + name if name.endswith('.desktop') else name)
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(b'#!/usr/bin/python3 -I\r\n# fixed text\r\n')
            with patch.object(extras, 'ROOT', root):
                extras.stage(root / 'payload')
            for name in extras.FILES:
                self.assertEqual((root / 'payload' / name).read_bytes(),
                                 b'#!/usr/bin/python3 -I\n# fixed text\n')

    def test_raspberry_pi_desktop_contract_is_used_instead_of_private_session_settings(self):
        import hybrid_rpd as rpd
        with patch.object(rpd, '_trusted_file', side_effect=lambda path, executable=False: Path(path)), \
                patch.object(Path, 'read_text', return_value=rpd.AUTOSTART):
            rpd.validate_config()
        self.assertTrue(hasattr(DisplaySupervisor(), '_prepare_gui_ime'))

    def test_staged_entries_parse_to_exact_reviewed_launch_vectors(self):
        from hybrid_display import MANAGED_GAME_ARGV
        catalog = DesktopCatalog(executable_check=lambda path: path.startswith('/usr/'), locale='zh_CN')
        for name, expected in {**MANAGED_GAME_ARGV,
                               'mixos-desktop': ('/usr/bin/labwc-pi',)}.items():
            path = ROOT / 'linux/applications' / (name + '.desktop')
            entry = catalog._entry(name, path.read_bytes(), path, path.name)
            self.assertEqual(entry.argv, expected)
            self.assertEqual(entry.mode, 1)

    def test_desktop_identity_is_exact_and_never_uses_a_weston_shell(self):
        valid = CatalogEntry('mixos-desktop', 'Desktop', 0, ('/usr/bin/labwc-pi',))
        self.assertTrue(DisplaySupervisor._is_desktop(valid))
        with self.assertRaisesRegex(ValueError, 'Raspberry Pi Desktop'):
            DisplaySupervisor._compositor_shell(valid)
        for entry in (CatalogEntry('other', 'Other', 0, valid.argv),
                      CatalogEntry('mixos-desktop', 'Desktop', 0, ('/usr/bin/foot',)),
                      CatalogEntry('mixos-desktop', 'Desktop', 0, valid.argv + ('--other',))):
            self.assertFalse(DisplaySupervisor._is_desktop(entry))

    def test_chromium_preserves_sandbox_and_uses_weston_ime(self):
        d = DisplaySupervisor(entry_validator=lambda entry: True)
        d.entry = CatalogEntry('chromium', 'Chromium', 0, ('/usr/bin/chromium',))
        d.state_root = Path('/home/pi/.local/share/mixos/desktop/chromium')
        with patch.object(d, '_private_directory', side_effect=lambda p: p):
            argv = d._application_argv()
        self.assertIn('--enable-wayland-ime', argv)
        self.assertIn('--ozone-platform=wayland', argv)
        self.assertIn('--start-maximized', argv)
        self.assertFalse(any(a.startswith('--force-device-scale-factor') for a in argv))
        self.assertFalse(any(a.startswith('--window-size') for a in argv))
        self.assertTrue(DisplaySupervisor._is_chromium(d.entry))
        self.assertEqual(DisplaySupervisor._compositor_shell(d.entry), 'kiosk-shell.so')
        for entry in (CatalogEntry('other', 'Other', 0, d.entry.argv),
                      CatalogEntry('chromium', 'Chromium', 0, d.entry.argv + ('--other',))):
            self.assertFalse(DisplaySupervisor._is_chromium(entry))
        self.assertNotIn('--no-sandbox', argv)
        self.assertNotIn('--gtk-version=4', argv)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux private IME directory permissions')
    def test_gui_ime_is_seeded_once_separately_from_native_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = DisplaySupervisor()
            d.state_root = Path(tmp) / 'desktop'
            with patch('hybrid_display.is_safe_executable', return_value=True):
                d._prepare_gui_ime()
                profile = d.state_root / 'config/fcitx5/profile'
                config = d.state_root / 'config/fcitx5/config'
                self.assertIn('DefaultIM=rime', profile.read_text())
                self.assertIn('1=Shift+space', config.read_text())
                self.assertTrue((d.state_root / 'data/fcitx5/rime/default.custom.yaml').is_file())
                config.write_text('[Hotkey]\n')
                config.chmod(0o644)  # Fcitx's own normal rewrite, inside 0700.
                d._prepare_gui_ime()
                self.assertEqual(config.read_text(), '[Hotkey]\n')
                config.chmod(0o666)
                with self.assertRaises(ValueError):
                    d._prepare_gui_ime()
                config.chmod(0o600)
                config.unlink()
                config.symlink_to(profile)
                with self.assertRaises(ValueError):
                    d._prepare_gui_ime()


@unittest.skipIf(Image is None, 'Pillow required to prepare installed panel icons')
class PanelIconTests(unittest.TestCase):
    @staticmethod
    def png(size, mode='RGBA', color=(30, 100, 220, 128)):
        output = io.BytesIO()
        Image.new(mode, size, color).save(output, format='PNG')
        return output.getvalue()

    def test_native_icons_become_bounded_rgba_without_double_alpha(self):
        for size in ((48, 48), (128, 128), (256, 256), (48, 24), (20, 20)):
            with self.subTest(size=size):
                source = self.png(size)
                normalized, actual_size = extras.normalize_panel_icon(source)
                self.assertEqual(actual_size, size)
                self.assertEqual(extras.normalize_panel_icon(source)[0], normalized)
                with Image.open(io.BytesIO(normalized)) as image:
                    self.assertEqual(image.format, 'PNG')
                    self.assertEqual(image.mode, 'RGBA')
                    self.assertEqual(image.size, (24, 24))
                    self.assertEqual(image.getpixel((12, 12))[3], 128)
                    if size == (48, 24):
                        self.assertEqual(image.getbbox(), (0, 6, 24, 18))
                    elif size == (20, 20):
                        self.assertEqual(image.getbbox(), (2, 2, 22, 22))

    def test_palette_and_rgb_package_icons_are_supported(self):
        for mode, color in (('P', 1), ('RGB', (20, 50, 80))):
            normalized, _ = extras.normalize_panel_icon(self.png((48, 48), mode, color))
            with Image.open(io.BytesIO(normalized)) as image:
                self.assertEqual(image.mode, 'RGBA')
                self.assertEqual(image.getpixel((12, 12))[3], 255)

    def test_bad_oversized_and_non_png_icons_fail_preflight(self):
        jpeg = io.BytesIO()
        Image.new('RGB', (24, 24)).save(jpeg, format='JPEG')
        for data in (b'not an image', jpeg.getvalue(), b'x' * (8 * 1024 * 1024 + 1),
                     self.png((2049, 2048))):
            with self.assertRaises((OSError, ValueError)):
                extras.normalize_panel_icon(data)

    def test_source_alpha_and_transparent_padding_are_preserved(self):
        source = Image.new('RGBA', (48, 48), (0, 0, 0, 0))
        source.paste((20, 100, 220, 180), (12, 12, 36, 36))
        output = io.BytesIO()
        source.save(output, format='PNG')
        normalized, _ = extras.normalize_panel_icon(output.getvalue())
        with Image.open(io.BytesIO(normalized)) as image:
            self.assertEqual(image.getpixel((0, 0))[3], 0)
            self.assertEqual(image.getpixel((12, 12))[3], 180)

    def test_weston_native_paint_fits_slots_and_keeps_clock_separate(self):
        # Model Weston 14 panel_configure, panel_resize_handler and the
        # integer centering in panel_launcher_redraw_handler, NOT an invented
        # grid. The first slot adds DEFAULT_SPACING/2, every allocation adds 1.
        def bounds(sizes, pressed=0):
            x, result = 0, []
            for index, (iw, ih) in enumerate(sizes):
                first_pad = 5 if index == 0 else 0
                aw, ah = 32 + first_pad + 1, 33
                left = x + aw // 2 - iw // 2
                if aw > ah:
                    left += aw // 2 - ah // 2
                top = ah // 2 - ih // 2
                result.append((left + pressed, top + pressed,
                               left + iw + pressed, top + ih + pressed, x, x + aw))
                x += 32 + first_pad
            return result

        # Witness the old defect: 48px sources paint outside the 32px strip,
        # and source rectangles overlap even before scale=2 doubles everything.
        old = bounds([(48, 48)] * 5)
        self.assertLess(old[0][1], 0)
        self.assertGreater(old[0][2], old[1][0])
        sizes = []
        # Actual package dimensions from the read-only Weston 14.0.2 target.
        for size in ((24, 24), (48, 48), (48, 48), (48, 48), (256, 256)):
            data, _ = extras.normalize_panel_icon(self.png(size))
            with Image.open(io.BytesIO(data)) as icon:
                sizes.append(icon.size)
        for pressed in (0, 1):
            rects = bounds(sizes, pressed)
            for left, top, right, bottom, slot_left, slot_right in rects:
                self.assertGreaterEqual(left, slot_left)
                self.assertLessEqual(right, slot_right)
                self.assertGreaterEqual(top, 0)
                self.assertLessEqual(bottom, 32)
            for previous, current in zip(rects, rects[1:]):
                self.assertGreaterEqual((current[0] - previous[2]) * 2, 14)
            # scale=2 gives 512 logical pixels; Weston reserves 150 for clock.
            self.assertLess(rects[-1][2], 1024 // 2 - 150)

    def install_fixture(self, root):
        """Map fixed Linux paths into a private local tree; never run SSH/root."""
        def mapped(value):
            text = str(value)
            if text.startswith(('/usr/', '/etc/', '/var/', '/proc/')):
                return root / 'target' / text.lstrip('/')
            return Path(value)

        source = root / 'payload'
        extras.stage(source)
        originals = {}
        for index, (_, source_name, _) in enumerate(extras.LAUNCHERS):
            path = mapped(source_name)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = self.png((48 + index * 16, 48 + index * 16))
            path.write_bytes(data)
            originals[path] = data
        for name, data in (('/proc/device-tree/model', b'Raspberry Pi Compute Module 5'),
                           ('/usr/share/games/doom/freedoom1.wad', b'test fixture'),
                           ('/etc/mixos/weston.ini', BASE.encode())):
            path = mapped(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        backup = mapped('/var/lib/mixos-hybrid-repair/extras-test')
        backup.parent.mkdir(parents=True, exist_ok=True)
        return source, backup, mapped, originals

    def test_install_records_icon_provenance_and_never_rewrites_package_artwork(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, backup, mapped, originals = self.install_fixture(Path(tmp))
            def put(path, data, mode, owner=(0, 0)):
                self.assertIn(mode, (0o644, 0o755))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            with patch.object(extras, 'Path', side_effect=mapped), \
                    patch.object(extras.sys, 'platform', 'linux'), \
                    patch.object(extras.os, 'geteuid', return_value=0, create=True), \
                    patch.object(extras.os, 'access', return_value=True), \
                    patch.object(extras, 'put', side_effect=put):
                receipt = extras.install(source, backup)
            self.assertEqual(receipt['state'], 'installed')
            self.assertFalse(receipt['physical_screen_verified'])
            self.assertEqual(len(receipt['launcher_icons']), 5)
            desktop = mapped('/etc/mixos/weston-desktop.ini').read_text()
            for target, info in receipt['launcher_icons'].items():
                icon = mapped(target)
                self.assertIn('icon=' + target + '\n', desktop)
                self.assertIn(str(icon), receipt['originals'])
                self.assertIsNone(receipt['originals'][str(icon)])
                self.assertEqual(receipt['hashes'][str(icon)], info['sha256'])
                self.assertEqual(info['size'], [24, 24])
                self.assertEqual(info['source_sha256'],
                                 hashlib.sha256(originals[mapped(info['source'])]).hexdigest())
                with Image.open(icon) as image:
                    self.assertEqual(image.size, (24, 24))
            for path, data in originals.items():
                self.assertEqual(path.read_bytes(), data)

    def test_failed_apply_restores_old_icon_and_removes_new_icons(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, backup, mapped, _ = self.install_fixture(Path(tmp))
            existing = mapped(extras.panel_icon_path('terminal'))
            existing.parent.mkdir(parents=True, exist_ok=True)
            existing.write_bytes(b'previous managed icon')
            writes = []
            def put(path, data, mode, owner=(0, 0)):
                writes.append(path)
                if path == mapped('/etc/mixos/weston-desktop.ini'):
                    raise OSError('simulated config write failure')
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            with patch.object(extras, 'Path', side_effect=mapped), \
                    patch.object(extras.sys, 'platform', 'linux'), \
                    patch.object(extras.os, 'geteuid', return_value=0, create=True), \
                    patch.object(extras.os, 'access', return_value=True), \
                    patch.object(extras, 'put', side_effect=put), \
                    self.assertRaisesRegex(OSError, 'simulated'):
                extras.install(source, backup)
            self.assertIn(mapped(extras.panel_icon_path('retroarch')), writes)
            self.assertEqual(existing.read_bytes(), b'previous managed icon')
            for name, _, _ in extras.LAUNCHERS[1:]:
                self.assertFalse(mapped(extras.panel_icon_path(name)).exists())
            self.assertEqual(mapped('/etc/mixos/weston.ini').read_text(), BASE)
            self.assertEqual(json.loads((backup / 'result.json').read_text())['state'], 'rolled-back')

    def test_missing_icon_aborts_before_backup_or_any_install_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, backup, mapped, _ = self.install_fixture(Path(tmp))
            mapped(extras.LAUNCHERS[-1][1]).unlink()
            with patch.object(extras, 'Path', side_effect=mapped), \
                    patch.object(extras.sys, 'platform', 'linux'), \
                    patch.object(extras.os, 'geteuid', return_value=0, create=True), \
                    patch.object(extras.os, 'access', return_value=True), \
                    patch.object(extras, 'put') as put, \
                    self.assertRaisesRegex(ValueError, 'missing or oversized package panel icon'):
                extras.install(source, backup)
            put.assert_not_called()
            self.assertFalse(backup.exists())
            self.assertEqual(mapped('/etc/mixos/weston.ini').read_text(), BASE)


if __name__ == '__main__':
    unittest.main()
