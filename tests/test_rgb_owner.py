"""Exercise the real 0720 RGB pad gate; this is not an electrical board test."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "firmware/esp32s3/main"


class RGBPadGateTests(unittest.TestCase):
    def test_exact_pads_matrix_order_and_failures(self):
        compiler = shutil.which("clang")
        if not compiler:
            self.skipTest("clang unavailable")
        headers = {
            "esp_lcd_panel_rgb.h": """#pragma once
#include <stdbool.h>
typedef int esp_err_t;
typedef void *esp_lcd_panel_handle_t;
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 1
#define ESP_FAIL 2
esp_err_t esp_lcd_rgb_panel_restart(esp_lcd_panel_handle_t panel);
""",
            "driver/gpio.h": """#pragma once
#define GPIO_MODE_INPUT 1
#define GPIO_MODE_OUTPUT 2
int gpio_set_direction(int pin,int mode);
""",
            "esp_rom_gpio.h": """#pragma once
#include <stdbool.h>
void esp_rom_gpio_connect_out_signal(int pin,int signal,bool inv,bool oen_inv);
""",
            "soc/gpio_sig_map.h": "\n".join(
                f"#define {name} {i}" for i, name in enumerate(
                    ["LCD_PCLK_IDX", "LCD_H_ENABLE_IDX", "LCD_H_SYNC_IDX", "LCD_V_SYNC_IDX"] +
                    [f"LCD_DATA_OUT{i}_IDX" for i in range(16)])),
        }
        source = r'''
#include <assert.h>
#include <stdio.h>
#include "mix_rgb_owner.c"
static int dirs[49], signals[49], operations, fail_at, restart_error;
static int direction_calls, routes, restarts, last_pin;
static const int expected_pins[]={2,1,3,4,38,39,40,41,42,13,14,15,16,17,18,8,9,10,11,12};
static int is_rgb(int pin){for(unsigned i=0;i<20;i++)if(expected_pins[i]==pin)return 1;return 0;}
int gpio_set_direction(int pin,int mode){
    assert(is_rgb(pin));assert(pin!=47&&pin!=48&&pin!=21&&pin!=5);
    ++direction_calls;last_pin=pin;
    if(++operations==fail_at)return ESP_FAIL;
    dirs[pin]=mode;signals[pin]=-1;return ESP_OK;
}
void esp_rom_gpio_connect_out_signal(int pin,int signal,bool inv,bool oen_inv){
    assert(is_rgb(pin)&&dirs[pin]==GPIO_MODE_OUTPUT&&!inv&&!oen_inv);
    assert(last_pin==pin);signals[pin]=signal;++routes;
}
esp_err_t esp_lcd_rgb_panel_restart(esp_lcd_panel_handle_t panel){
    assert(panel);assert(last_pin==PIN_LCD_PCLK);++restarts;return restart_error;
}
static void reset(void){
    operations=fail_at=restart_error=direction_calls=routes=restarts=0;
    for(unsigned i=0;i<49;i++){dirs[i]=0;signals[i]=-1;}
}
static void assert_input(void){for(unsigned i=0;i<20;i++)assert(dirs[expected_pins[i]]==GPIO_MODE_INPUT);}
int main(void){
    reset();assert(mix_board_rgb_scanout_suspend(NULL)==ESP_ERR_INVALID_ARG);
    assert(mix_board_rgb_scanout_resume(NULL)==ESP_ERR_INVALID_ARG);assert(!operations);
    assert(mix_board_rgb_scanout_suspend((void *)1)==ESP_OK);
    assert_input();assert(direction_calls==20&&!routes&&!restarts);
    assert(mix_board_rgb_scanout_resume((void *)1)==ESP_OK);
    assert(direction_calls==40&&routes==20&&restarts==1);
    for(unsigned i=0;i<20;i++){
        assert(dirs[expected_pins[i]]==GPIO_MODE_OUTPUT);
        assert(signals[expected_pins[i]]==(int)i);
    }
    for(int n=1;n<=20;n++){
        reset();fail_at=n;
        assert(mix_board_rgb_scanout_suspend((void *)1)==ESP_FAIL);
        assert(direction_calls==20); /* attempt every pad even on partial failure */
        assert(mix_board_rgb_scanout_resume((void *)1)==ESP_OK);
        for(unsigned i=0;i<20;i++)assert(dirs[expected_pins[i]]==GPIO_MODE_OUTPUT);
        reset();fail_at=n;
        assert(mix_board_rgb_scanout_resume((void *)1)==ESP_FAIL);
        assert_input();assert(!restarts); /* route failure restores high impedance */
    }
    reset();restart_error=ESP_FAIL;
    assert(mix_board_rgb_scanout_resume((void *)1)==ESP_FAIL);
    assert_input();assert(restarts==1);
    puts("RGB pad gate exact wiring, PCLK-last restore and failure recovery passed");
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix="mix-rgb-gate-") as directory:
            tmp = Path(directory)
            for name, content in headers.items():
                target = tmp / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            test = tmp / "gate.c"
            test.write_text(source, encoding="utf-8")
            exe = tmp / "gate.exe"
            built = subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror",
                                    "-I", str(tmp), "-I", str(MAIN), str(test), "-o", str(exe)],
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
