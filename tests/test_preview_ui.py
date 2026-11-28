"""Host checks for the preview-owned firmware UI; no ESP-IDF or hardware needed.
Run: python -m unittest discover -s tests -p test_preview_ui.py -v
These stubs validate the C/API contract, not the actual ESP-IDF driver ABI.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from _support import host_command, posix_path, require_host_cc

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / 'firmware/esp32s3/main'
HEADERS = {
    'esp_err.h': '#pragma once\ntypedef int esp_err_t;\n#define ESP_OK 0\n#define ESP_ERR_INVALID_ARG 1\n#define ESP_ERR_INVALID_STATE 2\n#define ESP_ERR_NO_MEM 3\n',
    'esp_lcd_panel_ops.h': '#pragma once\n#include "esp_err.h"\ntypedef void *esp_lcd_panel_handle_t;\nesp_err_t esp_lcd_panel_draw_bitmap(esp_lcd_panel_handle_t,int,int,int,int,const void*);\n',
    'esp_timer.h': '#pragma once\n#include <stdint.h>\nint64_t esp_timer_get_time(void);\n',
    'esp_heap_caps.h': '#pragma once\n#include <stddef.h>\n#define MALLOC_CAP_SPIRAM 1\n#define MALLOC_CAP_8BIT 2\nvoid *heap_caps_malloc(size_t,unsigned);\n',
    # mix_ui.c shows the build date in the status bar so the running firmware
    # can be identified from the device itself; the real header is ESP-IDF's.
    'esp_app_desc.h': '#pragma once\ntypedef struct {\n unsigned magic_word;\n unsigned secure_version;\n unsigned reserv1[2];\n char version[32];\n char project_name[32];\n char time[16];\n char date[16];\n char idf_ver[32];\n unsigned char app_elf_sha256[32];\n unsigned short min_efuse_blk_rev_full;\n unsigned short max_efuse_blk_rev_full;\n unsigned char mmu_page_size;\n unsigned char reserv3[3];\n unsigned reserv2[18];\n} esp_app_desc_t;\nconst esp_app_desc_t *esp_app_get_description(void);\n',
    'nvs.h': '#pragma once\n#include <stdint.h>\n#include "esp_err.h"\ntypedef unsigned nvs_handle_t;\n#define NVS_READWRITE 1\n#define NVS_READONLY 0\n#define ESP_ERR_NVS_NOT_FOUND 4359\nesp_err_t nvs_open(const char*,int,nvs_handle_t*);\nesp_err_t nvs_get_u8(nvs_handle_t,const char*,uint8_t*);\nesp_err_t nvs_set_u8(nvs_handle_t,const char*,uint8_t);\nesp_err_t nvs_commit(nvs_handle_t);\nvoid nvs_close(nvs_handle_t);\n',
    'driver/i2c_master.h': '#pragma once\ntypedef void *i2c_master_dev_handle_t;\n',
}

class PreviewFirmwareTests(unittest.TestCase):
    def test_product_identity_and_embedded_version(self):
        header = (MAIN / 'mix_view.h').read_text(encoding='utf-8')
        self.assertIn('#define MIX_PRODUCT_NAME "TypixOS"', header)
        self.assertIn('#define MIX_VERSION "1.0.0"', header)
        defaults = (MAIN.parent / 'sdkconfig.defaults').read_text(encoding='utf-8')
        self.assertIn('CONFIG_APP_PROJECT_VER_FROM_CONFIG=y', defaults)
        self.assertIn('CONFIG_APP_PROJECT_VER="1.0.0"', defaults)
        for filename in ('main.c', 'mix_ui.c'):
            source = (MAIN / filename).read_text(encoding='utf-8')
            self.assertIn('MIX_PRODUCT_NAME', source)
            self.assertNotIn('"MixOS', source)
    def test_c_syntax_with_public_interfaces(self):
        clang = require_host_cc()
        with tempfile.TemporaryDirectory(prefix='mixui-test-') as tmp:
            for name, contents in HEADERS.items():
                p = Path(tmp) / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(contents, encoding='utf-8')
            result = subprocess.run(host_command([clang, '-std=c11', '-fsyntax-only', '-Wall', '-Wextra', '-Werror', '-I', posix_path(tmp), '-I', posix_path(MAIN), posix_path(MAIN / 'mix_ui.c')]), capture_output=True, text=True, encoding='utf-8', timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_theme_palette_roles_match_presets(self):
        ui = (MAIN / 'mix_ui.c').read_text(encoding='utf-8')
        md3 = (MAIN / 'mix_md3.c').read_text(encoding='utf-8')
        palette = ui.split('static const palette_t palettes[MIX_THEME_COUNT] = {', 1)[1].split('};', 1)[0]
        rgb = [tuple(map(int, match)) for match in re.findall(r'RGB\((\d+),(\d+),(\d+)\)', palette)]
        roles = [int(value, 16) for value in re.findall(r'0x([0-9A-Fa-f]{6})', md3)]
        self.assertEqual(len(rgb), 12 * 7)
        self.assertEqual(len(roles), 12 * 12)
        for theme in range(12):
            for local, role in enumerate((0, 1, 2, 4, 5, 7, 11)):
                r, g, b = rgb[theme * 7 + local]
                self.assertEqual((r << 16) | (g << 8) | b, roles[theme * 12 + role],
                                 f'theme={theme}, role={role}')
        self.assertIn('NOT generated', md3)


    def test_settings_maintenance_runtime(self):
        cc = require_host_cc()
        with tempfile.TemporaryDirectory(prefix='mixui-settings-') as tmp:
            for name, contents in HEADERS.items():
                p = Path(tmp) / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(contents, encoding='utf-8')
            exe = Path(tmp) / 'settings-ui'
            args = [cc, '-std=c11', '-O2', '-I', posix_path(tmp), '-I', posix_path(MAIN),
                    posix_path(ROOT / 'tests/test_preview_ui_host.c'), posix_path(MAIN / 'mix_terminal.c'), '-lm', '-o', posix_path(exe)]
            result = subprocess.run(host_command(args), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result = subprocess.run(host_command([posix_path(exe)]), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('settings maintenance UI passed:', result.stdout)

    def test_removed_business_surfaces_and_policy(self):
        ui = (MAIN / 'mix_ui.c').read_text(encoding='utf-8')
        header = (MAIN / 'mix_ui.h').read_text(encoding='utf-8')
        for symbol in ('PAGE_HOME', 'PAGE_APP', 'mix_link_native_', 'launch_motion', 'content_motion',
                       'boot_target', 'lock_delay', 'MODAL_DESKTOP', 'MIX_ACTION_APP_STOP',
                       'mix_link_icon_', 'mix_game_icon', 'mix_linux_icon'):
            self.assertNotIn(symbol, ui)
        for symbol in ('mix_ui_lock_key', 'mix_ui_boot_', 'mix_ui_app_center', 'mix_ui_wake_',
                       'mix_ui_home_toggle', 'mix_ui_return_home', 'mix_ui_motion_active'):
            self.assertNotIn(symbol, header)
        self.assertIn('void mix_ui_show_settings(void)', header)
        self.assertEqual(ui.count('heap_caps_malloc('), 1)
        self.assertNotIn('nvs_flash_erase', ui)
        for forbidden in ('select_mux(', 'esp_restart(', 'gpio_set_level(', 'mix_terminal_feed('):
            self.assertNotIn(forbidden, ui)

if __name__ == '__main__':
    unittest.main()
