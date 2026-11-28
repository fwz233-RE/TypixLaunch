"""Inspected CM5 display installation policy; never contacts hardware."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import stage_linux_desktop as stage


class DesktopPolicyTests(unittest.TestCase):
    def test_touch_is_pinned_to_device_tree_not_bus_number(self):
        self.assertEqual(stage.TOUCH_CONFIG, {
            'version': 2, 'touch_node': '/sys/firmware/devicetree/base/i2c@0/ft6236@5d',
            'touch_address': '005d'})
        text = stage.CONFIGS['/etc/mixos/display-hardware.json'][0]
        self.assertNotIn('13-005d', text)
        self.assertNotIn('15-005d', text)

    def test_real_output_scaling_and_narrow_touchpad_rule_are_installed(self):
        config = stage.CONFIGS['/etc/mixos/weston.ini'][0]
        self.assertIn('[output]\nname=DPI-1\nmode=current\nscale=2\n', config)
        rule = stage.CONFIGS['/etc/udev/rules.d/71-mixos-touchpad.rules'][0]
        self.assertNotIn('LIBINPUT_IGNORE_DEVICE', rule)
        self.assertIn('/devices/platform/i2c@0/i2c-*/*-005d/input/input*/event*', rule)
        self.assertIn('OWNER="pi", GROUP="input", MODE="0660"', rule)

    def test_calculator_windowed_shell_has_no_extra_panel_or_lock_screen(self):
        config = stage.CONFIGS['/etc/mixos/weston.ini'][0]
        self.assertIn('[shell]\npanel-position=none\nlocking=false\n', config)
        self.assertIn('scale=2\n', config)
        self.assertNotIn('xwayland=true', config)

    def test_staging_includes_new_imported_touchpad_module(self):
        self.assertIn('hybrid_touchpad.py', stage.host.FILES)

    def test_profiles_do_not_reintroduce_retired_services(self):
        import json
        self.assertNotIn('ai_units', stage.PROFILE)
        self.assertNotIn('default_litert', stage.PROFILE)
        root = Path(__file__).resolve().parents[1]
        for board in ('cm4', 'cm5'):
            profile = json.loads((root / 'linux/profiles' / (board + '.json')).read_text())
            self.assertNotIn('ai_units', profile)
            self.assertNotIn('default_litert', profile)
            self.assertIn('display', profile)

    def test_mixosd_dropin_orders_after_user_audio_manager_with_lf_only(self):
        dropin = stage.CONFIGS['/etc/systemd/system/mixosd.service.d/60-linux-desktop.conf'][0]
        self.assertIn('[Unit]\nAfter=user@1000.service\nWants=user@1000.service\n', dropin)
        self.assertNotIn('\r', dropin)


if __name__ == '__main__':
    unittest.main()
