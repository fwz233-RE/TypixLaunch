"""Host fault injection for the real display ownership policy in main.c."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "firmware/esp32s3/main"


def function(text, signature):
    start = text.index(signature)
    opening = text.index("{", start)
    end, depth = opening + 1, 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[start:end]


PREAMBLE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef int esp_err_t;
typedef void *esp_lcd_panel_handle_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_STATE 2
#define ESP_ERR_NOT_SUPPORTED 3
#define pdMS_TO_TICKS(x) (x)
static esp_lcd_panel_handle_t panel=(void *)1;
static void *aw=(void *)2;
static struct { bool linux_online,maintenance_busy,app_closing,terminal_open; unsigned ota_state,running_app; char running_app_id[33]; } view;
#define MIX_APP_DYNAMIC 0x40
#define MIX_APPS_READY 2
#define MIX_APP_MODE_LINUX_DISPLAY 1
typedef struct { const char *id; int mode; } mix_app_entry_t;
static mix_app_entry_t entries[]={{"other",0},{"mixos-desktop",MIX_APP_MODE_LINUX_DISPLAY}};
static bool maintenance_mode,trial,wanted,ready,busy;
static bool yielded,yield_ack,yield_accept=true,reclaim_accept=true,supported=true;
static unsigned yield_calls,reclaim_calls,refresh_calls,open_calls,settings,stop_calls,release_calls,claim_calls,claim_failed,notice_calls;
static char last_notice[96];
static int apps_state;
static bool physical_esp=true,scanout=true,terminal_visible;
static bool draw_healthy=true,stats_failed,stats_locked;
static int fail_backlight_set,fail_backlight_update,fail_suspend,fail_resume,fail_mux_linux,fail_mux_esp,fail_touch;
static unsigned backlight=1023,staged_backlight=1023,presents,suspended,resumed,mux_calls,touch_calls,repaints,cancels,reset_keys;
static uint32_t now,last_tp_retry,last_tp_poll;
static unsigned touch_read_at,touch_count;
static int touch_x,touch_y,tp_errors;
static bool tp_down;
#define LEDC_LOW_SPEED_MODE 0
#define LEDC_CHANNEL_0 0
#define ESP_LOGW(...) ((void)0)
static bool mix_link_display_supported(void){return supported;}
static bool mix_link_display_yield(void){++yield_calls;if(!yield_accept)return false;yielded=true;ready=false;return true;}
static bool mix_link_display_yielded(void){return yielded&&yield_ack;}
static bool mix_link_display_reclaim(void){++reclaim_calls;if(!reclaim_accept)return false;yielded=yield_ack=false;wanted=busy=true;return true;}
static bool mix_link_apps_refresh(void){++refresh_calls;return true;}
static int mix_link_apps_state(void){return apps_state;}
static int mix_link_app_list(const mix_app_entry_t **out,uint32_t *gen){*out=entries;*gen=7;return 2;}
static bool mix_link_open_registered(unsigned index,uint32_t gen){assert(index==1&&gen==7);++open_calls;wanted=busy=true;return true;}
static void mix_link_close_terminal(void){terminal_visible=false;}
static void mix_ui_show_settings(void){++settings;last_notice[0]=0;}
static bool mix_ui_terminal_visible(void){return terminal_visible;}
static bool mix_ui_draw_healthy(void){return draw_healthy;}
static bool mix_ota_pending_verify(void){return trial;}
typedef struct { uint32_t present_count,locked; } mix_present_stats_t;
static esp_err_t mix_present_get_stats(mix_present_stats_t *out){if(stats_failed)return ESP_FAIL;out->present_count=presents;out->locked=stats_locked;return ESP_OK;}
static esp_err_t ledc_set_duty(int mode,int channel,uint32_t duty){assert(mode==LEDC_LOW_SPEED_MODE&&channel==LEDC_CHANNEL_0&&duty<=1023);if(fail_backlight_set)return ESP_FAIL;staged_backlight=duty;return ESP_OK;}
static esp_err_t ledc_update_duty(int mode,int channel){assert(mode==LEDC_LOW_SPEED_MODE&&channel==LEDC_CHANNEL_0);if(fail_backlight_update)return ESP_FAIL;backlight=staged_backlight;return ESP_OK;}
static bool mix_link_display_wanted(void){return wanted;}
static bool mix_link_display_ready(void){return ready;}
static bool mix_link_app_busy(void){return busy;}
static void mix_link_stop_app(void){++stop_calls;busy=false;}
static void mix_link_display_release(void){++release_calls;wanted=ready=false;}
static void mix_link_display_claimed(bool ok){if(ok){++claim_calls;assert(!physical_esp&&!scanout);}else{++claim_failed;wanted=ready=false;}}
static void mix_ui_touch_cancel(void){++cancels;}
static void mix_keyboard_reset_input(void){++reset_keys;}
static void mix_ui_notice(const char *s){assert(s&&*s);++notice_calls;snprintf(last_notice,sizeof(last_notice),"%s",s);}
static void mix_ui_display_resume(void){assert(physical_esp&&scanout);++repaints;}
static void vTaskDelay(unsigned ms){(void)ms;}
static esp_err_t recover_touch(void){assert(physical_esp&&scanout&&!backlight);++touch_calls;return fail_touch?ESP_FAIL:ESP_OK;}
static esp_err_t aw9523_set_mux_owner(void *dev,bool esp){assert(dev==aw&&!scanout);if(esp)assert(!backlight);++mux_calls;physical_esp=esp;return (esp?fail_mux_esp:fail_mux_linux)?ESP_FAIL:ESP_OK;}
#if CONFIG_MIX_RGB_SCANOUT_HOOK
static esp_err_t mix_board_rgb_scanout_suspend(esp_lcd_panel_handle_t p){assert(p==panel);++suspended;scanout=false;return fail_suspend?ESP_FAIL:ESP_OK;}
static esp_err_t mix_board_rgb_scanout_resume(esp_lcd_panel_handle_t p){assert(p==panel&&physical_esp);++resumed;if(fail_resume)return ESP_FAIL;scanout=true;return ESP_OK;}
#endif
static uint32_t clock_ms(void){return now;}
static void mix_link_set_controls(uint8_t a,uint8_t b){(void)a;(void)b;}
static void mix_ui_volume(int v){(void)v;}
static bool mix_link_display_input(const uint8_t *b,size_t n){(void)b;(void)n;return true;}
#include "mix_input.h"
static unsigned local_keys,brightness_keys,volume_keys,keyboard_light_keys;
static bool managed_game_input(void){return false;}
static void adjust_brightness(int delta){assert(delta==1||delta==-1);++brightness_keys;}
static void adjust_volume(int delta){assert(delta==5||delta==-5);++volume_keys;}
static void adjust_keyboard_light(void){++keyboard_light_keys;}
static void key_event(int action,const uint8_t *b,size_t n,void *ctx){(void)action;(void)b;(void)n;(void)ctx;++local_keys;}
'''

TESTS = r'''
static void reset_case(void){
 s_display_state=ESP_UI;s_mux_esp_side=s_mux_known=physical_esp=scanout=true;
 s_scanout_suspended=s_display_handoff_blocked=s_return_yield=false;
 s_linux_requested=true;s_desktop_discovery=false;s_desktop_requested_at=0;
 s_display_deadline_ms=s_display_retry_ms=0;brightness=10;
 s_backlight_held=s_display_repaint_armed=false;s_display_repaint_count=0;
 draw_healthy=true;stats_failed=stats_locked=false;presents=0;backlight=staged_backlight=1023;
 fail_backlight_set=fail_backlight_update=fail_suspend=fail_resume=fail_mux_linux=fail_mux_esp=fail_touch=0;
 maintenance_mode=trial=wanted=ready=busy=yielded=yield_ack=false;yield_accept=reclaim_accept=supported=true;
 apps_state=MIX_APPS_READY;refresh_calls=open_calls=yield_calls=reclaim_calls=stop_calls=release_calls=claim_calls=claim_failed=notice_calls=0;
 last_notice[0]=0;
 suspended=resumed=mux_calls=touch_calls=repaints=cancels=reset_keys=settings=0;now=0;terminal_visible=false;
 view.linux_online=true;view.maintenance_busy=view.app_closing=false;view.ota_state=0;
}
static void request_display(void){wanted=busy=true;display_owner_tick(now);}
static void acquire(void){request_display();display_owner_tick(++now);ready=true;display_owner_tick(++now);assert(s_display_state==LINUX_DISPLAY);}
int main(void){
 reset_case(); desktop_start_tick(1); assert(refresh_calls==1&&open_calls==0); desktop_start_tick(2); assert(open_calls==1);
 reset_case(); supported=false; desktop_start_tick(1); assert(!refresh_calls&&!open_calls);
 reset_case();draw_healthy=false;desktop_start_tick(1);assert(!refresh_calls);draw_healthy=true;
 apps_state=0;desktop_start_tick(UINT32_MAX-100);desktop_start_tick(34898);assert(s_linux_requested);
 desktop_start_tick(34899);assert(!s_linux_requested&&!open_calls);
 reset_case();entries[1].mode=0;desktop_start_tick(1);desktop_start_tick(2);assert(!open_calls&&!s_linux_requested);entries[1].mode=MIX_APP_MODE_LINUX_DISPLAY;
 reset_case();yielded=yield_ack=true;reclaim_accept=false;desktop_start_tick(1);assert(reclaim_calls==1&&s_linux_requested&&!open_calls);
 reclaim_accept=true;desktop_start_tick(2);assert(reclaim_calls==2&&!s_linux_requested&&!open_calls);
#if !CONFIG_MIX_RGB_SCANOUT_HOOK
 reset_case();request_display();display_owner_tick(1);
 assert(s_display_state==ESP_UI&&physical_esp&&scanout&&!mux_calls&&claim_failed==1);
 puts("display ownership fault injection passed");return 0;
#else
 reset_case(); acquire(); assert(s_display_state==LINUX_DISPLAY);
 hybrid_key_event(MIX_KEY_BRIGHT_UP,NULL,0,NULL);hybrid_key_event(MIX_KEY_VOLUME_DOWN,NULL,0,NULL);hybrid_key_event(MIX_KEY_BACKLIGHT,NULL,0,NULL);
 assert(brightness_keys==1&&volume_keys==1&&keyboard_light_keys==1&&!local_keys);
 hybrid_key_event(MIX_KEY_DISPLAY,NULL,0,NULL);assert(reset_keys>0);
 assert(yield_calls==1&&s_display_state==SWITCHING_TO_ESP&&!physical_esp);
 display_owner_tick(5001); assert(!physical_esp&&s_display_state==SWITCHING_TO_ESP);
 yield_ack=true; display_owner_tick(5002); assert(s_display_state==ESP_UI&&physical_esp&&touch_calls==1&&settings==1);
 reset_case(); acquire(); physical_display_key(); yield_ack=true; display_owner_tick(3); assert(s_display_state==ESP_UI&&!notice_calls&&!last_notice[0]);
 assert(s_backlight_held&&!backlight);
 display_finish_esp_frame();assert(!backlight);
 display_prepare_esp_frame();display_finish_esp_frame();assert(!backlight);
 display_prepare_esp_frame();++presents;display_finish_esp_frame();assert(backlight==1023);
 physical_display_key(); desktop_start_tick(4); assert(reclaim_calls==1&&open_calls==0&&!stop_calls&&!release_calls);
 reset_case(); request_display(); fail_suspend=1; display_owner_tick(1); assert(physical_esp&&scanout&&claim_failed==1);
 reset_case(); acquire(); physical_display_key(); yield_ack=false; display_owner_tick(6000); assert(!physical_esp);
 display_owner_tick(60000);assert(!physical_esp&&!touch_calls&&!stop_calls&&!release_calls);
 yield_ack=true;fail_backlight_set=1;display_owner_tick(60001);assert(!physical_esp&&!touch_calls);
 fail_backlight_set=0;fail_backlight_update=1;display_owner_tick(60501);assert(!physical_esp);
 fail_backlight_update=0;fail_resume=1;display_owner_tick(61001);assert(physical_esp&&!scanout&&!touch_calls);
 fail_resume=0;fail_touch=1;display_owner_tick(61501);assert(scanout&&tp_errors==3&&s_display_state==ESP_UI);
 assert(!strcmp(last_notice,"Touch recovery pending"));
 assert(!backlight&&s_backlight_held);
 display_prepare_esp_frame();++presents;draw_healthy=false;display_finish_esp_frame();assert(!backlight);
 draw_healthy=true;display_prepare_esp_frame();++presents;stats_locked=true;display_finish_esp_frame();assert(!backlight);
 stats_locked=false;stats_failed=true;display_prepare_esp_frame();stats_failed=false;++presents;display_finish_esp_frame();assert(!backlight);
 presents=UINT32_MAX;display_prepare_esp_frame();presents=0;fail_backlight_update=1;display_finish_esp_frame();assert(!backlight&&s_backlight_held);
 fail_backlight_update=0;display_prepare_esp_frame();++presents;display_finish_esp_frame();assert(backlight==1023);
 reset_case();request_display();fail_mux_linux=1;display_owner_tick(1);
 assert(physical_esp&&scanout&&claim_failed==1&&mux_calls==4&&touch_calls==1);
 reset_case();request_display();fail_mux_linux=fail_mux_esp=1;display_owner_tick(1);
 assert(!scanout&&!s_mux_known&&!touch_calls);unsigned before=mux_calls;display_owner_tick(500);assert(mux_calls==before);
 fail_mux_linux=fail_mux_esp=0;display_owner_tick(501);assert(physical_esp&&scanout&&touch_calls==1);
 reset_case();acquire();yield_accept=false;physical_display_key();assert(s_display_state==LINUX_DISPLAY&&!stop_calls&&!release_calls);
 reset_case();trial=true;desktop_start_tick(1);request_display();assert(s_display_state==ESP_UI&&!refresh_calls&&!suspended);
 reset_case();view.maintenance_busy=true;desktop_start_tick(1);request_display();assert(s_display_state==ESP_UI&&!refresh_calls);
 reset_case();acquire();view.linux_online=false;display_owner_tick(3);assert(physical_esp&&scanout&&touch_calls==1);
 reset_case();acquire();now=UINT32_MAX-100;physical_display_key();display_owner_tick(4899);
 assert(!physical_esp&&!touch_calls);yield_ack=true;display_owner_tick(4900);assert(physical_esp&&touch_calls==1);
 reset_case();acquire();display_maintenance_tick();assert(physical_esp&&scanout);
 puts("display ownership fault injection passed");return 0;
#endif
}
'''


class DisplayOwnershipTests(unittest.TestCase):
    def run_c(self, source, defines=()):
        compiler = shutil.which("clang")
        if not compiler:
            self.skipTest("clang unavailable")
        with tempfile.TemporaryDirectory(prefix="display-owner-") as directory:
            tmp = Path(directory)
            test = tmp / "test.c"
            test.write_text(source, encoding="utf-8")
            exe = tmp / "test.exe"
            built = subprocess.run([compiler,"-std=c11","-Wall","-Wextra","-Werror","-Wno-unused-function","-Wno-unused-variable",*defines,"-I",str(tmp),"-I",str(MAIN),str(test),"-o",str(exe)],capture_output=True,text=True,timeout=60)
            self.assertEqual(built.returncode,0,built.stdout+built.stderr)
            run=subprocess.run([str(exe)],capture_output=True,text=True,timeout=15)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
            return run.stdout

    def policy_source(self):
        main=(MAIN/"main.c").read_text(encoding="utf-8")
        state=main[main.index("typedef enum {"):main.index("#if CONFIG_MIX_RGB_SCANOUT_HOOK")]
        hooks="\n".join(function(main,n) for n in ("static esp_err_t rgb_scanout_suspend(void)\n{","static esp_err_t rgb_scanout_resume(void)\n{"))
        policy=main[main.index("/* Begin display ownership policy:"):main.index("/* End display ownership policy.")]
        backlight=main[main.index("static int brightness="):main.index("static uint64_t mic_sums")]
        backlight += function(main,"static esp_err_t apply_brightness(")+function(main,"static esp_err_t hold_backlight(bool hold)\n{")
        return PREAMBLE+state+hooks+backlight+policy+function(main,"static void hybrid_key_event(")+TESTS

    def test_display_ownership_yield_reclaim_and_faults(self):
        self.assertIn("display ownership fault injection passed",self.run_c(self.policy_source(),("-DCONFIG_MIX_RGB_SCANOUT_HOOK=1",)))

    def test_disabled_hook_refuses_handoff(self):
        source=self.policy_source()
        self.assertIn("display ownership fault injection passed",self.run_c(source,("-DCONFIG_MIX_RGB_SCANOUT_HOOK=0",)))

    def test_main_uses_square_display_key_and_linux_default_start(self):
        main=(MAIN/"main.c").read_text(encoding="utf-8")
        app=function(main,"void app_main(")
        self.assertIn("if(pressed) physical_display_key();",app)
        self.assertIn("desktop_start_tick(ms);",app)
        self.assertNotIn("MIX_KEY_LOCK",main)
        self.assertNotIn("voice_trigger_matches",main)
        recovery=function(main,"static void display_restore_esp(")
        self.assertLess(recovery.index("select_mux(true)"),recovery.index("rgb_scanout_resume()"))
        self.assertLess(recovery.index("rgb_scanout_resume()"),recovery.index("recover_touch()"))
        self.assertLess(recovery.index("mix_ui_show_settings()"),recovery.index('mix_ui_notice("Touch recovery pending")'))

if __name__ == "__main__":
    unittest.main()
