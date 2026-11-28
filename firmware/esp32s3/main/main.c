/* TypixOS — ESP local UI with explicit USB-negotiated Linux display ownership.
 * Board wiring and codec implementation inherited from TypixDeck (MIT).
 */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/i2c_master.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_rgb.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_system.h"
#include "nvs_flash.h"
#include "soc/rtc_cntl_reg.h"
#include "board_pins.h"
#include "aw9523.h"
#include "gt911.h"
#include "mix_i2c.h"
#include "lcd_spi_init.h"
#include "sensors.h"
#include "batt_log.h"
#include "mix_power_math.h"
#include "audio.h"
#include "usb_device_uac.h"
#include "mix_view.h"
#include "mix_ui.h"
#include "mix_present.h"
#include "mix_terminal.h"
#include "ttf_font.h"
#include "mix_keyboard.h"
#include "mix_input.h"
#include "mix_link.h"
#include "mix_apps.h"
#include "mix_ota.h"
#include "mix_health.h"
#include "mix_restart.h"

static const char *TAG=MIX_PRODUCT_NAME;
static i2c_master_bus_handle_t bus;
static i2c_master_dev_handle_t aw,tp,ina_bat,ina_usb,stc,cw;
static esp_lcd_panel_handle_t panel;
static portMUX_TYPE data_lock=portMUX_INITIALIZER_UNLOCKED;
static mix_view_t sampled,view;
static uint32_t sample_ms;
static bool codec_ready,usb_audio_allowed,device_service_enabled;
static esp_err_t audio_boot_error;
static bool link_initialized,usb_requested,ota_worker_ready;
static bool maintenance_mode;

/* The RGB driver is created once, before I2S claims GPIO47/48. IDF 5.4.2
 * exposes no RGB scanout-stop API: disp_on_off only toggles disp_gpio_num and
 * this board deliberately has none. A board-specific hook is therefore the
 * only accepted handoff path; without it Linux ownership is refused safely. */
typedef enum {
    ESP_UI = 0,
    SWITCHING_TO_LINUX,
    LINUX_DISPLAY,
    SWITCHING_TO_ESP,
} display_owner_state_t;
/* Only main changes ownership; AW maintains the desired MUX under its own
 * mutex so health recovery cannot apply a stale owner from another task. */
static display_owner_state_t s_display_state = ESP_UI;
static bool s_mux_esp_side = true, s_mux_known = true;
static bool s_scanout_suspended, s_display_handoff_blocked;
static bool s_return_yield, s_display_reclaiming;
static bool s_linux_requested = true, s_desktop_discovery;
static uint32_t s_desktop_requested_at;
#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
static bool s_diagnostic_done, s_diagnostic_started;
static uint32_t s_diagnostic_at;
#endif
static bool s_backlight_held;
static bool s_display_repaint_armed;
static uint32_t s_display_repaint_count;
static uint32_t s_display_deadline_ms, s_display_retry_ms;
#define DISPLAY_HANDOFF_TIMEOUT_MS 5000u
#define DISPLAY_RECOVERY_RETRY_MS 500u

#if CONFIG_MIX_RGB_SCANOUT_HOOK
#include "esp_idf_version.h"
#if !defined(CONFIG_IDF_TARGET_ESP32S3) || ESP_IDF_VERSION != ESP_IDF_VERSION_VAL(5, 4, 2)
#error "Re-audit the board RGB scanout hook and presenter for this target/IDF"
#endif
/* Board hook contract (both calls synchronous/bounded <= 250 ms):
 * suspend ESP_OK means all RGB pad outputs are high impedance. The in-tree
 * adapter keeps DMA/callbacks and buffer ownership alive internally; it makes
 * no DMA power-saving claim. On partial failure resume must restore all pads.
 * resume retains both buffers and requests a frame-boundary driver restart;
 * it re-gates the pads on failure. Neither call recreates/resets the panel,
 * accesses LCD SPI, GPIO47/48, codec/I2S, or AW P0_7. */
extern esp_err_t mix_board_rgb_scanout_suspend(esp_lcd_panel_handle_t panel);
extern esp_err_t mix_board_rgb_scanout_resume(esp_lcd_panel_handle_t panel);
#endif

static esp_err_t rgb_scanout_suspend(void);
static esp_err_t rgb_scanout_resume(void);
static void display_owner_tick(uint32_t now_ms);
static void keyboard_light_feedback_tick(void);
static esp_err_t hold_backlight(bool hold);
static DRAM_ATTR portMUX_TYPE rgb_lock=portMUX_INITIALIZER_UNLOCKED;
static DRAM_ATTR uint32_t rgb_vsyncs,rgb_frames;
/* ISR counters establish scanout activity, not a physical LCD self-test. */
static bool rgb_vsync(esp_lcd_panel_handle_t p,const esp_lcd_rgb_panel_event_data_t *e,void *ctx){
    (void)p;(void)e;(void)ctx;
    portENTER_CRITICAL_ISR(&rgb_lock);rgb_vsyncs++;portEXIT_CRITICAL_ISR(&rgb_lock);
    return false;
}
static bool rgb_frame_complete(esp_lcd_panel_handle_t p,const esp_lcd_rgb_panel_event_data_t *e,void *ctx){
    (void)p;(void)e;(void)ctx;
    portENTER_CRITICAL_ISR(&rgb_lock);rgb_frames++;portEXIT_CRITICAL_ISR(&rgb_lock);
    return mix_present_frame_complete();
}
static bool rgb_progress_healthy(uint32_t now){
    static uint32_t seen_vsync,seen_frame,vsync_at,frame_at;
    static bool observed,have_vsync,have_frame;
    portENTER_CRITICAL(&rgb_lock);uint32_t vs=rgb_vsyncs,fr=rgb_frames;portEXIT_CRITICAL(&rgb_lock);
    /* Establish the baseline after first draw; pre-render interrupts alone
     * must never pass the trial's display-health check. */
    if(!observed){observed=true;seen_vsync=vs;seen_frame=fr;return false;}
    if(vs!=seen_vsync){seen_vsync=vs;vsync_at=now;have_vsync=true;}
    if(fr!=seen_frame){seen_frame=fr;frame_at=now;have_frame=true;}
    return have_vsync&&have_frame&&(uint32_t)(now-vsync_at)<=1000&&(uint32_t)(now-frame_at)<=1000;
}
static esp_err_t rgb_scanout_suspend(void)
{
    if (s_scanout_suspended) return ESP_OK;
#if CONFIG_MIX_RGB_SCANOUT_HOOK
    if (!panel) return ESP_ERR_INVALID_STATE;
    esp_err_t e = mix_board_rgb_scanout_suspend(panel);
    /* Even a partial pad failure needs a full restore before local drawing.
     * The caller must not switch the MUX unless e is ESP_OK. */
    s_scanout_suspended = true;
    return e;
#else
    return ESP_ERR_NOT_SUPPORTED;
#endif
}

static esp_err_t rgb_scanout_resume(void)
{
    if (!s_scanout_suspended) return ESP_OK;
#if CONFIG_MIX_RGB_SCANOUT_HOOK
    if (!panel) return ESP_ERR_INVALID_STATE;
    esp_err_t e = mix_board_rgb_scanout_resume(panel);
    if (e == ESP_OK) s_scanout_suspended = false;
    return e;
#else
    return ESP_ERR_NOT_SUPPORTED;
#endif
}

static int brightness=10,volume=60;
static uint64_t mic_sums[2];static uint32_t mic_frames;
static int amp_wanted=-1;
static uint32_t clock_ms(void){return (uint32_t)(esp_timer_get_time()/1000);}

static i2c_master_dev_handle_t add_sensor(uint8_t address){
    esp_err_t probe=mix_i2c_probe(address,I2C_PROBE_TIMEOUT_MS);
    if(probe!=ESP_OK){ESP_LOGW(TAG,"I2C 设备 0x%02X 无应答: %s",address,esp_err_to_name(probe));return NULL;}
    return mix_i2c_add_device(address,I2C_STANDARD_HZ);
}
/* Main task is the only owner of tp. Never discard a handle if removal
 * fails, and never touch LCD SPI or audio pins during touch recovery. */
static esp_err_t recover_touch(void){
    esp_err_t e;
    if(tp){
        if((e=mix_i2c_rm_device(tp))!=ESP_OK)return e;
        tp=NULL;
    }
    if((e=aw9523_gt911_reset(aw))!=ESP_OK)return e;
    return gt911_init(&tp); /* probes both addresses and reloads volatile config */
}
/* Touch sampling state: main task only, including the present wait hook.
 * Keep every edge and movement in order. A single latest-point mailbox would
 * lose a short swipe's down/up pair, or turn a drag into a click. */
#define TOUCH_QUEUE_CAP 32u
typedef struct { int x,y; bool down,cancel; } touch_event_t;
static touch_event_t touch_queue[TOUCH_QUEUE_CAP];
static unsigned touch_read_at,touch_count;
static int touch_x,touch_y,tp_errors;
static bool tp_down;
static uint32_t last_tp_retry,last_tp_poll;
static void touch_enqueue(touch_event_t event){
    if(touch_count==TOUCH_QUEUE_CAP){
        /* A stalled owner must cancel, not replay an incomplete gesture.
         * Retain the current real frame so a real release can end quarantine. */
        touch_read_at=0;touch_count=1;
        touch_queue[0]=(touch_event_t){.cancel=true};
    }
    touch_queue[(touch_read_at+touch_count)%TOUCH_QUEUE_CAP]=event;
    ++touch_count;
}
static void sample_touch(uint32_t ms,bool quick){
    if(!tp||tp_errors>=3||(uint32_t)(ms-last_tp_poll)<16)return;
    last_tp_poll=ms;
    gt911_touch_t t={0};
    esp_err_t e=quick?gt911_try_read(tp,&t):gt911_read(tp,&t);
    if(e==ESP_OK){
        tp_errors=0;
        if(t.count){touch_x=t.x;touch_y=t.y;}
        tp_down=t.count>0;
        touch_enqueue((touch_event_t){touch_x,touch_y,tp_down,false});
    }else if(e==ESP_ERR_NOT_FOUND){
        /* Idle/bus busy is not an up event. A held finger stays held. */
        tp_errors=0;
    }else{
        touch_x=touch_y=0;tp_down=false;
        touch_enqueue((touch_event_t){.cancel=true});
        ++tp_errors;
    }
}
static void touch_wait_sample(void *ctx){
    (void)ctx;
    /* No recovery, UI dispatch, logging or drawing in the wait hook. */
    sample_touch(clock_ms(),true);
}
static void dispatch_touch(void){
#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
    if (s_diagnostic_started && !s_diagnostic_done) {
        touch_read_at = touch_count = 0;
        return;
    }
#endif
    /* Pop before dispatch: home-card feedback may itself present and sample.
     * Limit work to the entry count so input cannot starve link/OTA progress. */
    unsigned budget=touch_count;
    while(budget--&&touch_count){
        touch_event_t e=touch_queue[touch_read_at];
        touch_read_at=(touch_read_at+1)%TOUCH_QUEUE_CAP;--touch_count;
        if(e.cancel)mix_ui_touch_cancel();else mix_ui_touch(e.x,e.y,e.down);
    }
}
/* End touch sampling state. */

/* Begin display ownership policy: only these functions change the MUX. */
static void display_prepare_esp_frame(void)
{
    s_display_repaint_armed = false;
    if (!s_backlight_held || s_display_state != ESP_UI) return;
    /* Cancel any input-started animation immediately before this tick, so a
     * successful new present is a full repaint, not an old healthy frame or
     * a partial feedback update. */
    mix_ui_display_resume();
    mix_present_stats_t stats;
    if (mix_present_get_stats(&stats) == ESP_OK) {
        s_display_repaint_count = stats.present_count;
        s_display_repaint_armed = true;
    }
}

static void display_finish_esp_frame(void)
{
    bool armed = s_display_repaint_armed;
    s_display_repaint_armed = false;
    if (!armed || !s_backlight_held || s_display_state != ESP_UI ||
        !s_mux_known || !s_mux_esp_side || s_scanout_suspended ||
        !mix_ui_draw_healthy()) return;
    mix_present_stats_t stats;
    if (mix_present_get_stats(&stats) != ESP_OK || stats.locked ||
        stats.present_count == s_display_repaint_count) return;
    /* A new synchronous present completed its future-frame acknowledgement.
     * Preserve user brightness; LEDC errors retain the backlight hold. */
    if (hold_backlight(false) != ESP_OK)
        mix_ui_notice("Backlight restore failed; retrying");
}

static esp_err_t select_mux(bool esp_side)
{
    s_mux_esp_side = esp_side; /* desired, not proof that the transfer worked */
    s_mux_known = false;
    esp_err_t e = ESP_FAIL;
    for (unsigned retry = 0; retry < 3; ++retry) {
        e = aw9523_set_mux_owner(aw, esp_side); /* verifies OUTPUT, INPUT, CONFIG */
        if (e == ESP_OK) { s_mux_known = true; break; }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    return e;
}

static void display_cancel_touch(void)
{
    touch_read_at = touch_count = 0;
    touch_x = touch_y = 0; tp_down = false;
    mix_ui_touch_cancel();
    mix_keyboard_reset_input();
}

static bool display_release_acknowledged(void)
{
    if (s_return_yield) return mix_link_display_yielded();
    return !mix_link_display_wanted() && !mix_link_display_ready() && !mix_link_app_busy();
}

static void display_begin_return(uint32_t now_ms, bool emergency)
{
    if (s_display_state == ESP_UI) return;
    if (s_display_state != SWITCHING_TO_ESP) {
        s_return_yield = false;
        s_display_reclaiming = false;
        if (s_mux_known && s_mux_esp_side) mix_link_stop_app();
        else mix_link_display_release();
        s_display_state = SWITCHING_TO_ESP;
        s_display_deadline_ms = now_ms + DISPLAY_HANDOFF_TIMEOUT_MS;
        s_display_retry_ms = now_ms;
        display_cancel_touch();
    }
    if (emergency) s_display_deadline_ms = now_ms;
}

static void display_restore_esp(uint32_t now_ms)
{
    if ((int32_t)(now_ms - s_display_retry_ms) < 0) return;
    s_display_retry_ms = now_ms + DISPLAY_RECOVERY_RETRY_MS;
    /* GPIO21 is behind the MUX. Set the ESP backlight source dark BEFORE
     * selecting ESP, including normal RELEASE and all rollback paths. Keep
     * it dark across RGB pad and ~200 ms GT911 recovery until a fresh frame. */
    if (hold_backlight(true) != ESP_OK) {
        mix_ui_notice("Backlight hold failed; retrying display recovery");
        return;
    }
    /* A pending OPEN may be cancelled before any electrical handoff. */
    bool bus_moved = !s_mux_known || !s_mux_esp_side;
    if (bus_moved) {
        /* Even a failed/partial MUX write never permits a running ESP source.
         * The suspended flag also makes this check idempotent on retries. */
        if (rgb_scanout_suspend() != ESP_OK || select_mux(true) != ESP_OK) {
            mix_ui_notice("Display MUX recovery failed; retrying");
            return;
        }
    }
    if (rgb_scanout_resume() != ESP_OK) {
        mix_ui_notice("ESP scanout recovery failed; retrying");
        return;
    }
    display_cancel_touch();
    /* Always recover after a switch, even if an old GT911 handle exists.
     * Failure leaves tp_errors latched for the ordinary five-second retry. */
    esp_err_t touch = recover_touch();
    tp_errors = touch == ESP_OK ? 0 : 3;
    last_tp_retry = last_tp_poll = clock_ms();
    s_display_state = ESP_UI;
    s_return_yield = s_display_reclaiming = false;
    mix_ui_show_settings();
    if (touch != ESP_OK) mix_ui_notice("Touch recovery pending");
    mix_ui_display_resume(); /* full repaint; panel handle/framebuffers survive */
}

static void display_owner_tick(uint32_t now_ms)
{
    bool wanted = mix_link_display_wanted();
    bool online = view.linux_online;
    if (!wanted && !mix_link_app_busy()) s_display_handoff_blocked = false;
    bool blocked = maintenance_mode || view.maintenance_busy ||
                   view.ota_state || view.app_closing || mix_ota_pending_verify();
    if (s_display_state == LINUX_DISPLAY || s_display_state == SWITCHING_TO_LINUX) {
        if (!online || !wanted || blocked) {
            if (!online) mix_ui_notice("Linux offline; returning display to ESP");
            display_begin_return(now_ms, !online);
        }
    }
    switch (s_display_state) {
    case ESP_UI:
        if (!online || !wanted || blocked || s_display_handoff_blocked || s_backlight_held) return;
        s_display_state = SWITCHING_TO_LINUX;
        s_display_deadline_ms = now_ms + DISPLAY_HANDOFF_TIMEOUT_MS;
        display_cancel_touch();
        return;
    case SWITCHING_TO_LINUX:
        /* wanted is raised only by a verified compositor APP_OPENED. ready
         * is the later post-MUX CLAIMED/input ACK: waiting for it BEFORE
         * MUX/CLAIM deadlocks. Keep the transition until that ACK arrives. */
        if (s_mux_known && !s_mux_esp_side) {
            if (mix_link_display_ready()) {
                s_display_state = LINUX_DISPLAY;
            } else if ((int32_t)(now_ms - s_display_deadline_ms) >= 0) {
                s_display_handoff_blocked = true;
                mix_link_display_claimed(false);
                mix_ui_notice("Linux display claim timed out");
                display_begin_return(now_ms, true);
                display_restore_esp(now_ms);
            }
            return;
        }
        if (rgb_scanout_suspend() != ESP_OK) {
            s_display_handoff_blocked = true;
            mix_link_display_claimed(false);
            mix_ui_notice("Linux display unavailable: RGB pad gate failed");
            /* Partial pin changes need a full restore before local drawing. */
            display_begin_return(now_ms, true);
            display_restore_esp(now_ms);
            return;
        }
        if (select_mux(false) != ESP_OK) {
            s_display_handoff_blocked = true;
            mix_link_display_claimed(false);
            mix_ui_notice("Linux display MUX switch failed");
            display_begin_return(now_ms, true);
            display_restore_esp(now_ms);
            return;
        }
        mix_link_display_claimed(true); /* only after verified physical MUX */
        s_display_deadline_ms = now_ms + DISPLAY_HANDOFF_TIMEOUT_MS;
        return; /* still SWITCHING_TO_LINUX until matching CLAIMED */
    case LINUX_DISPLAY:
        if (!mix_link_display_ready()) {
            mix_ui_notice("Linux display stopped unexpectedly");
            display_begin_return(now_ms, true);
            display_restore_esp(now_ms);
        }
        return;
    case SWITCHING_TO_ESP:
        /* A normal return must prove that Linux detached Goodix. A timeout
         * cannot grant two I2C masters access to the same touch controller. */
        if (s_return_yield) {
            if (display_release_acknowledged()) display_restore_esp(now_ms);
            else if ((int32_t)(now_ms - s_display_deadline_ms) >= 0) {
                mix_ui_notice("Waiting for Linux touch release");
                s_display_deadline_ms = now_ms + DISPLAY_HANDOFF_TIMEOUT_MS;
            }
        } else if (!online || display_release_acknowledged() ||
                   (int32_t)(now_ms - s_display_deadline_ms) >= 0) {
            if (online && !display_release_acknowledged())
                mix_ui_notice("Linux display recovery timed out");
            display_restore_esp(now_ms);
        }
        return;
    }
}

static void physical_display_key(void)
{
#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
    s_diagnostic_done = true;
    mix_ui_show_settings();
#endif
    if (maintenance_mode || view.maintenance_busy || view.ota_state ||
        mix_ota_pending_verify()) return;
    if (s_display_state == LINUX_DISPLAY) {
        if (!mix_link_display_yield()) {
            mix_ui_notice("Linux display switch unavailable");
            return;
        }
        s_linux_requested = false;
        s_display_reclaiming = false;
        s_return_yield = true;
        s_display_state = SWITCHING_TO_ESP;
        s_display_deadline_ms = clock_ms() + DISPLAY_HANDOFF_TIMEOUT_MS;
        s_display_retry_ms = clock_ms();
        display_cancel_touch();
    } else if (s_display_state == ESP_UI) {
        if (mix_link_display_yielded()) {
            s_display_reclaiming = true;
        }
        if (mix_ui_terminal_visible()) {
            mix_link_close_terminal();
            mix_ui_show_settings();
        }
        s_linux_requested = true;
        s_desktop_discovery = false;
        s_display_handoff_blocked = false;
        display_cancel_touch();
    }
}

static void desktop_start_tick(uint32_t now_ms)
{
#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
    if (!s_diagnostic_done) return;
#endif
    if (!s_linux_requested || s_display_state != ESP_UI || s_backlight_held ||
        maintenance_mode || view.maintenance_busy || view.ota_state ||
        mix_ota_pending_verify() || !mix_ui_draw_healthy() || !view.linux_online)
        return;
    if (!mix_link_display_supported()) return;
    if (mix_link_display_yielded()) {
        if (mix_link_display_reclaim()) { s_linux_requested = false; s_display_reclaiming = true; }
        return;
    }
    if (mix_link_display_wanted()) { s_linux_requested = false; return; }
    if (mix_link_app_busy()) return;
    if (!s_desktop_discovery) {
        if (!mix_link_apps_refresh()) return;
        s_desktop_discovery = true;
        s_desktop_requested_at = now_ms;
        return;
    }
    if (mix_link_apps_state() == MIX_APPS_READY) {
        const mix_app_entry_t *entries = NULL;
        uint32_t generation = 0;
        int count = mix_link_app_list(&entries, &generation);
        for (int i = 0; i < count; ++i) {
            if (!strcmp(entries[i].id, "mixos-desktop") &&
                entries[i].mode == MIX_APP_MODE_LINUX_DISPLAY) {
                if (mix_link_open_registered((unsigned)i, generation))
                    s_linux_requested = false;
                return;
            }
        }
        mix_ui_notice("Linux desktop is not configured");
        s_linux_requested = false;
    } else if ((uint32_t)(now_ms - s_desktop_requested_at) >= 35000u) {
        mix_ui_notice("Linux desktop request timed out; press square to retry");
        s_linux_requested = false;
    }
}
static void display_maintenance_tick(void)
{
    /* No dependency on successfully initialized UI/board: the initial state
     * is ESP_UI. Only a completed prior handoff can require reclamation. */
    if (s_display_state == ESP_UI) return;
    uint32_t now = clock_ms();
    display_begin_return(now, true);
    display_restore_esp(now);
}
/* End display ownership policy. */

#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
static bool display_diagnostic_tick(uint32_t now_ms)
{
    static mix_present_stats_t baseline;
    static uint32_t report_at;
    if (s_diagnostic_done) return false;
    if (view.maintenance_busy || view.ota_state || mix_ota_pending_verify() ||
        !mix_ui_draw_healthy() || s_backlight_held) return false;
    if (!s_diagnostic_started) {
        uint16_t *pattern = heap_caps_malloc(LCD_H_RES * LCD_V_RES * sizeof(*pattern),
                                             MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!pattern) { s_diagnostic_done = true; return false; }
        static const uint16_t colors[] = {0x8410, 0x08c5, 0x0000, 0xffff};
        for (unsigned y = 0; y < LCD_V_RES; ++y)
            for (unsigned x = 0; x < LCD_H_RES; ++x)
                pattern[y * LCD_H_RES + x] = colors[(y >= LCD_V_RES / 2) * 2 +
                                                   (x >= LCD_H_RES / 2)];
        esp_err_t e = mix_present_rect(0, 0, LCD_H_RES, LCD_V_RES, pattern);
        heap_caps_free(pattern);
        if (e != ESP_OK) { s_diagnostic_done = true; return false; }
        mix_present_get_stats(&baseline);
        s_diagnostic_started = true;
        s_diagnostic_at = report_at = now_ms;
        display_cancel_touch();
    }
    if ((uint32_t)(now_ms - report_at) >= 1000u) {
        mix_present_stats_t stats;
        if (mix_present_get_stats(&stats) == ESP_OK)
            ESP_LOGI(TAG, "Static RGB: presents=%lu frames=%lu copies=%llu",
                     (unsigned long)(stats.present_count - baseline.present_count),
                     (unsigned long)(stats.frame_count - baseline.frame_count),
                     (unsigned long long)(stats.bytes_copied - baseline.bytes_copied));
        report_at = now_ms;
    }
    if ((uint32_t)(now_ms - s_diagnostic_at) < 20000u) return true;
    s_diagnostic_done = true;
    display_cancel_touch();
    mix_ui_show_settings();
    return false;
}
#endif

static esp_err_t start_board(void){
    i2c_master_bus_config_t c={.i2c_port=-1,.sda_io_num=PIN_I2C_SDA,.scl_io_num=PIN_I2C_SCL,
        .clk_source=I2C_CLK_SRC_DEFAULT,.glitch_ignore_cnt=7,.flags.enable_internal_pullup=true};
    esp_err_t e=i2c_new_master_bus(&c,&bus);if(e!=ESP_OK)return e;
    /* Every driver reaches the bus through mix_i2c, so it must own the handle
     * before the first device is added. */
    if((e=mix_i2c_init(bus))!=ESP_OK)return e;
    if((e=aw9523_init(&aw))!=ESP_OK)return e;
    if((e=aw9523_update_bits(aw,AW9523_REG_OUTPUT_P1,AW9523_P1_LCD_RST,0))!=ESP_OK)return e;
    vTaskDelay(pdMS_TO_TICKS(20));
    if((e=aw9523_update_bits(aw,AW9523_REG_OUTPUT_P1,AW9523_P1_LCD_RST,AW9523_P1_LCD_RST))!=ESP_OK)return e;
    vTaskDelay(pdMS_TO_TICKS(120));
    if((e=lcd_jd9168s_spi_init())!=ESP_OK)return e;
    if(aw9523_gt911_reset(aw)==ESP_OK)gt911_init(&tp);
    /* GPIO47/48 are now free for I2S. Never re-init panel SPI while audio runs. */
    _Static_assert(LCD_V_RES % LCD_BOUNCE_LINES == 0,
                   "IDF requires whole bounce buffers per frame");
    esp_lcd_rgb_panel_config_t rgb={
        .clk_src=LCD_CLK_SRC_PLL240M,
        .timings={.pclk_hz=LCD_PCLK_HZ,.h_res=LCD_H_RES,.v_res=LCD_V_RES,
            .hsync_front_porch=LCD_HFP,.hsync_pulse_width=LCD_HSYNC_W,.hsync_back_porch=LCD_HBP,
            .vsync_front_porch=LCD_VFP,.vsync_pulse_width=LCD_VSYNC_W,.vsync_back_porch=LCD_VBP},
        /* mix_present explicitly fills the idle driver buffer and waits for
         * the bounce-frame callback before reusing the old one. Merely setting
         * num_fbs=2 does not synchronize copies from an external UI canvas. */
        .data_width=16,.bits_per_pixel=16,.num_fbs=2,.bounce_buffer_size_px=LCD_H_RES*LCD_BOUNCE_LINES,
        .hsync_gpio_num=PIN_LCD_HSYNC,.vsync_gpio_num=PIN_LCD_VSYNC,.de_gpio_num=PIN_LCD_DE,
        .pclk_gpio_num=PIN_LCD_PCLK,.disp_gpio_num=-1,
        .data_gpio_nums={PIN_LCD_B3,PIN_LCD_B4,PIN_LCD_B5,PIN_LCD_B6,PIN_LCD_B7,
            PIN_LCD_G2,PIN_LCD_G3,PIN_LCD_G4,PIN_LCD_G5,PIN_LCD_G6,PIN_LCD_G7,
            PIN_LCD_R3,PIN_LCD_R4,PIN_LCD_R5,PIN_LCD_R6,PIN_LCD_R7},.flags.fb_in_psram=true};
    if((e=esp_lcd_new_rgb_panel(&rgb,&panel))!=ESP_OK)return e;
    esp_lcd_rgb_panel_event_callbacks_t callbacks={.on_vsync=rgb_vsync,.on_frame_buf_complete=rgb_frame_complete};
    if((e=esp_lcd_rgb_panel_register_event_callbacks(panel,&callbacks,NULL))!=ESP_OK)return e;
    if((e=esp_lcd_panel_reset(panel))!=ESP_OK)return e;
    return esp_lcd_panel_init(panel);
}
static esp_err_t apply_brightness(int step){
    int wanted=brightness+step;if(wanted<1)wanted=1;if(wanted>10)wanted=10;
    uint32_t duty=!s_backlight_held?(uint32_t)wanted*1023/10:0;
    esp_err_t e=ledc_set_duty(LEDC_LOW_SPEED_MODE,LEDC_CHANNEL_0,duty);
    if(e==ESP_OK)e=ledc_update_duty(LEDC_LOW_SPEED_MODE,LEDC_CHANNEL_0);
    if(e==ESP_OK)brightness=wanted;
    else ESP_LOGW(TAG,"Backlight duty update failed: %s",esp_err_to_name(e));
    return e;
}
static esp_err_t hold_backlight(bool hold)
{
    s_backlight_held = hold;
    esp_err_t e = apply_brightness(0);
    /* Failed blanking forbids MUX/resume; failed unblanking must retry after
     * another complete frame. Ordinary brightness changes cannot bypass it. */
    if (e != ESP_OK) s_backlight_held = true;
    return e;
}
static esp_err_t start_backlight(void){
    ledc_timer_config_t t={.speed_mode=LEDC_LOW_SPEED_MODE,.duty_resolution=LEDC_TIMER_10_BIT,
        .timer_num=LEDC_TIMER_0,.freq_hz=10000,.clk_cfg=LEDC_AUTO_CLK};
    esp_err_t e=ledc_timer_config(&t);
    if(e!=ESP_OK)return e;
    ledc_channel_config_t c={.gpio_num=PIN_LCD_BL,.speed_mode=LEDC_LOW_SPEED_MODE,
        .channel=LEDC_CHANNEL_0,.timer_sel=LEDC_TIMER_0,.duty=0};
    e=ledc_channel_config(&c);
    if(e!=ESP_OK)return e;
    return apply_brightness(0);
}
static bool is_codec_ready(void){portENTER_CRITICAL(&data_lock);bool r=codec_ready;portEXIT_CRITICAL(&data_lock);return r;}
static void set_amp(bool on){
    esp_err_t e=aw9523_update_bits(aw,AW9523_REG_OUTPUT_P1,AW9523_P1_AMP_4V6_EN,on?AW9523_P1_AMP_4V6_EN:0);
    if(e==ESP_OK)e=aw9523_update_bits(aw,AW9523_REG_CONFIG_P1,AW9523_P1_AMP_4V6_EN,0);
    if(e==ESP_OK)amp_wanted=on;
    else ESP_LOGW(TAG,"Amplifier enable failed: %s",esp_err_to_name(e));
}
static bool audio_callbacks_enabled(void){portENTER_CRITICAL(&data_lock);bool enabled=usb_audio_allowed;portEXIT_CRITICAL(&data_lock);return enabled;}
static esp_err_t output(uint8_t *b,size_t n,void *ctx){
    (void)ctx;if(audio_callbacks_enabled())audio_write(b,n);return ESP_OK;
}
static esp_err_t input(uint8_t *b,size_t n,size_t *got,void *ctx){
    (void)ctx;
    if(!audio_callbacks_enabled()){memset(b,0,n);*got=n;return ESP_OK;}
    /* Only a capture that succeeded may be judged. On failure audio_read
     * zero-fills, and zeros are a dead line by any honest test, so accounting
     * them would make a failed codec rebuild trigger the next one. */
    if(audio_read(b,n)==ESP_OK)audio_note_capture(b,n);
    uint64_t sums[2]={0,0};
    /* The USB stack hands over whole stereo 16-bit frames. Anything else would
     * silently drop the tail sample and misalign the channel split. */
    size_t frames=n/4;
    if(n%4)ESP_LOGW(TAG,"USB capture buffer %u is not a whole stereo frame",(unsigned)n);
    const int16_t *p=(const int16_t*)(const void*)b;
    for(size_t i=0;i<frames;i++){int32_t l=p[i*2],r=p[i*2+1];sums[0]+=(uint64_t)(l*l);sums[1]+=(uint64_t)(r*r);}
    portENTER_CRITICAL(&data_lock);mic_sums[0]+=sums[0];mic_sums[1]+=sums[1];mic_frames+=(uint32_t)frames;portEXIT_CRITICAL(&data_lock);
    *got=n;return ESP_OK;
}
static void mute(uint32_t v,void *ctx){(void)ctx;if(audio_callbacks_enabled())audio_set_mute(v!=0);}
static void host_volume(uint32_t v,void *ctx){(void)ctx;if(audio_callbacks_enabled())audio_set_volume((int)v);}
static void usb_start_task(void *arg){
    bool with_audio=arg!=NULL;
    esp_err_t e=mix_watchdog_task_begin(MIX_HEALTH_USB_START);
    if(e!=ESP_OK){mix_health_usb_result(e);vTaskDelete(NULL);return;}
    if(with_audio){
        esp_err_t audio_err=audio_start(bus);
        if(audio_err!=ESP_OK)ESP_LOGE(TAG,"Audio codec unavailable: %s",esp_err_to_name(audio_err));
        portENTER_CRITICAL(&data_lock);
        codec_ready=audio_ready();audio_boot_error=audio_err!=ESP_OK?audio_err:(codec_ready?ESP_OK:ESP_ERR_INVALID_STATE);
        usb_audio_allowed=codec_ready&&device_service_enabled;
        portEXIT_CRITICAL(&data_lock);
        e=mix_watchdog_task_reset(MIX_HEALTH_USB_START);
    }
    /* Maintenance keeps precisely the same UAC+CDC descriptors and framing.
     * Its silent/drop callbacks never probe the codec or touch I2S GPIO47/48. */
    uac_device_config_t c={.skip_tinyusb_init=false,.output_cb=output,.input_cb=input,
        .set_mute_cb=mute,.set_volume_cb=host_volume};
    if(e==ESP_OK)e=uac_device_init(&c);
    if(e==ESP_OK)e=mix_link_start_io();
    esp_err_t ended=mix_watchdog_task_end(MIX_HEALTH_USB_START);
    if(e==ESP_OK)e=ended;
    mix_health_usb_result(e);
    vTaskDelete(NULL);
}
static void start_usb(bool with_audio){
    if(usb_requested)return;
    usb_requested=true;
    if(xTaskCreate(usb_start_task,"audio_usb",4096,with_audio?(void *)1:NULL,5,NULL)!=pdPASS)
        mix_health_usb_result(ESP_ERR_NO_MEM);
}
static void startup_failure(const char *stage,esp_err_t error){
    mix_health_record_failure(stage,error);
    if(mix_ota_pending_verify()){
        /* PENDING_VERIFY is deliberately left unconfirmed. Restarting lets
         * the bootloader select the previous valid slot. */
        vTaskDelay(pdMS_TO_TICKS(200));esp_restart();
    }
    maintenance_mode=true;
}
static void maintenance_loop(void){
    maintenance_mode=true;
    portENTER_CRITICAL(&data_lock);usb_audio_allowed=false;device_service_enabled=false;portEXIT_CRITICAL(&data_lock);
    ESP_LOGW(TAG,"USB maintenance mode: display/font/audio hardware are not required");
    if(link_initialized)start_usb(false);
    bool terminal_failure=!link_initialized||!ota_worker_ready;
    bool reported_usb=false;
    for(;;){
        uint32_t ms=clock_ms();
        display_maintenance_tick();
        if(link_initialized){
            mix_link_tick(ms,&view);
            if(mix_link_take_restart_request()){display_maintenance_tick();mix_restart();}
            if(mix_link_take_boot_request()){
                vTaskDelay(pdMS_TO_TICKS(100));REG_WRITE(RTC_CNTL_OPTION1_REG,RTC_CNTL_FORCE_DOWNLOAD_BOOT);esp_restart();
            }
        }
        esp_err_t usb;
        if(mix_health_usb_finished(&usb)&&usb!=ESP_OK&&!reported_usb){
            reported_usb=true;terminal_failure=true;startup_failure("maintenance USB/link",usb);
        }
        esp_err_t wd=mix_watchdog_task_reset(MIX_HEALTH_MAIN);
        if(wd!=ESP_OK)startup_failure("maintenance watchdog",wd);
        ms=clock_ms();
        /* Maintenance is an update/recovery route, never evidence that this
         * trial's local display works. This budget is independent of a host. */
        mix_ota_local_health_tick(ms,false);
        if(terminal_failure)mix_health_degraded_handoff(ms);
        else mix_health_handoff(ms);
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}
static void device_task(void *arg){
    (void)arg;mix_view_t s={0};s.runtime_hours=NAN;
    /* The rotating presence scan. Named constants replace the bare address
     * table that used to sit here alongside four hard-coded special cases. */
    static const uint8_t addresses[]={
        AW9523_I2C_ADDR, INA219_VBAT_ADDR, INA219_VBUS_ADDR, STC3117_I2C_ADDR,
        CW2015_I2C_ADDR, GT911_I2C_ADDR_PRIMARY, MIX_KEYBOARD_I2C_ADDR,
        0x10 /* ES8389, alternates probed below */, IMU_I2C_ADDR, AUX_I2C_ADDR};
    enum { PROBE_COUNT = sizeof(addresses)/sizeof(addresses[0]) };
    enum { PROBE_STC = 3, PROBE_GT911 = 5, PROBE_CODEC = 7, PROBE_IMU = 8 };
    uint32_t last=0,batt_log_at=0,stc_probe_at=0;
    int hp=-1,hp_candidate=-1,stable=0,health_fail=0,probe=0;
    mix_soc_filter_t soc_filter={0};
    bool stc_implausible_logged=false;
    for(;;){
        portENTER_CRITICAL(&data_lock);
        bool service_enabled=device_service_enabled;
        portEXIT_CRITICAL(&data_lock);
        if(!service_enabled){vTaskDelay(pdMS_TO_TICKS(100));continue;}
        bool mux_on_esp=aw9523_mux_is_esp();
        uint8_t in=0;
        if(aw9523_read_reg(aw,AW9523_REG_INPUT_P1,&in)==ESP_OK){
            int raw=!!(in&AW9523_P1_HP_DET);s.headphone_valid=true;
            if(raw==hp_candidate)stable++;else {hp_candidate=raw;stable=0;}
            if(stable>=1){hp=raw;s.headphone_inserted=hp==0;}
            if(hp>=0&&amp_wanted!=(hp!=0))set_amp(hp!=0);
            if(hp>=0&&is_codec_ready())audio_set_dac_lr_swap(hp!=0);
        }else s.headphone_valid=false;
        uint32_t ms=clock_ms();
        if((uint32_t)(ms-last)>=1000){
            last=ms;s.battery_v=s.battery_a=s.usb_v=s.usb_a=NAN;
            s.battery_valid=ina_bat&&ina219_read(ina_bat,&s.battery_v,&s.battery_a)==ESP_OK;
            s.usb_valid=ina_usb&&ina219_read(ina_usb,&s.usb_v,&s.usb_a)==ESP_OK;
            bool usb_plugged=s.usb_valid&&isfinite(s.usb_v)&&s.usb_v>BOARD_USB_PRESENT_V;

            if(!stc&&mux_on_esp&&(stc_probe_at==0||(uint32_t)(ms-stc_probe_at)>=10000u)){
                stc_probe_at=ms;
                stc=add_sensor(STC3117_I2C_ADDR);
            }

            float stc_v=NAN,stc_soc=NAN;
            bool stc_ok=false;
            if(mux_on_esp&&stc){
                esp_err_t stc_err=stc3117_poll(stc,s.battery_valid?s.battery_a:NAN,
                                               usb_plugged,&stc_v,&stc_soc);
                if(stc_err==ESP_OK){
                    stc_ok=stc3117_soc_is_plausible(stc_v,stc_soc);
                    if(!stc_ok&&!stc_implausible_logged){
                        ESP_LOGW(TAG,"STC3117 SOC %.3f%% 与电压 %.3fV 不一致，忽略并启用平滑回退",stc_soc,stc_v);
                        stc_implausible_logged=true;
                    }else if(stc_ok){
                        stc_implausible_logged=false;
                    }
                }
            }

            bool cw_ok=false;int cw_soc=-1;
            if(cw&&(!stc_ok||!soc_filter.valid||soc_filter.source==MIX_SOC_SRC_CW2015)){
                float cw_v=NAN;
                cw_ok=cw2015_read(cw,&cw_v,&cw_soc)==ESP_OK&&cw_soc>=0&&cw_soc<=100;
            }

            float filtered_soc=NAN;
            s.soc_valid=mix_soc_filter_step(&soc_filter,mux_on_esp,
                                            stc_ok,stc_soc,
                                            cw_ok,(float)cw_soc,
                                            s.battery_valid,s.battery_v,s.battery_a,usb_plugged,
                                            &filtered_soc);
            s.soc=s.soc_valid?filtered_soc:NAN;

            if(batt_log_at==0||(uint32_t)(ms-batt_log_at)>=(uint32_t)BATT_LOG_INTERVAL_S*1000u){
                batt_log_at=ms;
                batt_log_record(s.battery_valid?s.battery_v:0.0f,
                                s.battery_valid?s.battery_a:0.0f,
                                s.usb_valid?usb_plugged:true,
                                stc_ok?stc_soc:-1.0f,
                                s.soc_valid?s.soc:-1.0f);
            }

            s.capacity_mah=batt_log_capacity_mah();s.calibration_verified=batt_log_calibration_verified();s.runtime_hours=NAN;
            float watts=0;
            int w_samples=batt_log_avg_discharge_w(60,&watts);
            if(w_samples==0&&s.battery_valid&&isfinite(s.battery_v)&&isfinite(s.battery_a)&&s.battery_v>2.5f&&s.battery_a>0.03f)
                watts=s.battery_v*s.battery_a;
            if(s.calibration_verified&&s.soc_valid&&isfinite(s.soc)&&watts>0.1f)
                s.runtime_hours=s.capacity_mah*0.001f*BOARD_BATT_NOMINAL_V*s.soc*0.01f/watts;
            if(!aw9523_state_matches(aw)){
                if(aw9523_recover(aw)!=ESP_OK&&++health_fail>=3){health_fail=0;mix_i2c_reset_bus();}
            }else health_fail=0;
            if(mux_on_esp||(probe!=PROBE_STC&&probe!=PROBE_GT911)){
                uint8_t a=addresses[probe];bool found=mix_i2c_probe(a,I2C_PROBE_TIMEOUT_MS)==ESP_OK;
                if(!found&&probe==PROBE_GT911)found=mix_i2c_probe(GT911_I2C_ADDR_ALT,I2C_PROBE_TIMEOUT_MS)==ESP_OK;
                if(!found&&probe==PROBE_CODEC){static const uint8_t codec[]=ES8389_I2C_ADDR_CANDIDATES;
                    for(unsigned i=1;i<sizeof(codec)/sizeof(codec[0])&&!found;i++)
                        found=mix_i2c_probe(codec[i],I2C_PROBE_TIMEOUT_MS)==ESP_OK;}
                if(!found&&probe==PROBE_IMU)found=mix_i2c_probe(IMU_I2C_ADDR_ALT,I2C_PROBE_TIMEOUT_MS)==ESP_OK;
                s.sensors_checked|=(uint16_t)(1u<<probe);
                if(found)s.sensors_present|=(uint16_t)(1u<<probe);else s.sensors_present&=(uint16_t)~(1u<<probe);
            }
            probe=(probe+1)%PROBE_COUNT;
            portENTER_CRITICAL(&data_lock);
            uint64_t l=mic_sums[0],r=mic_sums[1];uint32_t n=mic_frames;
            mic_sums[0]=mic_sums[1]=0;mic_frames=0;
            portEXIT_CRITICAL(&data_lock);
            s.mic_l=n?sqrtf((float)l/n):0;s.mic_r=n?sqrtf((float)r/n):0;
            /* The ES8389 has been seen to stop driving its I2S data pin after
             * many hours, with the handle still open and playback unaffected,
             * so nothing else in this loop would notice. audio_maintain rate
             * limits itself and logs its own outcome; see audio.h. */
            audio_maintain();
            portENTER_CRITICAL(&data_lock);codec_ready=audio_ready();portEXIT_CRITICAL(&data_lock);
        }
        s.audio_ready=is_codec_ready();
        portENTER_CRITICAL(&data_lock);sampled=s;sample_ms=clock_ms();portEXIT_CRITICAL(&data_lock);
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}
static bool light_feedback_pending;
static int light_feedback_target;
static uint32_t light_feedback_at;
static void adjust_brightness(int step){
    esp_err_t e=apply_brightness(step);
    mix_ui_feedback(MIX_UI_BRIGHTNESS,e==ESP_OK?brightness*10:-1);
    if(e==ESP_OK)mix_link_set_controls((uint8_t)(brightness*10),(uint8_t)volume);
}
static void adjust_volume(int step){
    int wanted=volume+step;if(wanted<0)wanted=0;if(wanted>100)wanted=100;
    esp_err_t e=audio_set_volume(wanted);
    if(e==ESP_OK){volume=wanted;mix_ui_volume(volume);mix_link_set_controls((uint8_t)(brightness*10),(uint8_t)volume);}
    mix_ui_feedback(MIX_UI_VOLUME,e==ESP_OK?volume:-1);
}
static void adjust_keyboard_light(void){
    int level=mix_keyboard_backlight_level();
    if(level<0){mix_ui_feedback(MIX_UI_KEYBOARD_LIGHT,-1);return;}
    light_feedback_target=((light_feedback_pending?light_feedback_target:level)+1)%9;
    /* Absolute targets preserve rapid presses even when the next device
     * report still describes the previous command. */
    mix_keyboard_backlight_set((uint8_t)light_feedback_target);
    light_feedback_pending=true;light_feedback_at=clock_ms();
}
static void keyboard_light_feedback_tick(void){
    if(light_feedback_pending){
        int observed=mix_keyboard_backlight_level();
        if(observed==light_feedback_target){mix_ui_feedback(MIX_UI_KEYBOARD_LIGHT,observed);light_feedback_pending=false;}
        else if(observed<0||(uint32_t)(clock_ms()-light_feedback_at)>800){
            mix_ui_feedback(MIX_UI_KEYBOARD_LIGHT,-1);light_feedback_pending=false;
        }
    }
}
static void key_event(int action,const uint8_t *bytes,size_t len,void *ctx){
    (void)ctx;
#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
    if (s_diagnostic_started && !s_diagnostic_done) return;
#endif
    switch(action){
    case MIX_KEY_TEXT:
        if(view.maintenance_busy)mix_ui_key(bytes,len);
        else if(mix_ui_terminal_visible()&&view.terminal_open){if(!mix_link_input(bytes,len))mix_ui_notice("Terminal input unavailable");}
        else mix_ui_key(bytes,len);break;
    case MIX_KEY_BRIGHT_UP:adjust_brightness(1);break;
    case MIX_KEY_BRIGHT_DOWN:adjust_brightness(-1);break;
    case MIX_KEY_BACKLIGHT:adjust_keyboard_light();break;
    case MIX_KEY_VOLUME_UP:case MIX_KEY_VOLUME_DOWN:
        adjust_volume(action==MIX_KEY_VOLUME_UP?5:-5);break;
    }
}
static bool managed_game_input(void)
{
    /* Linux additionally requires the exact root-trusted argv snapshot. */
    return s_display_state == LINUX_DISPLAY &&
           !maintenance_mode && !view.maintenance_busy && !view.ota_state &&
           view.linux_online && !view.app_closing && mix_link_display_ready() &&
           mix_link_display_wanted() && view.running_app == MIX_APP_DYNAMIC &&
           (!strcmp(view.running_app_id, "mixos-doom") ||
            !strcmp(view.running_app_id, "retroarch"));
}
static void sync_game_input(void)
{
    static bool previous;
    bool enabled = managed_game_input();
    if (enabled == previous) return;
    previous = enabled;
    mix_input_set_game_mode(enabled);
    /* Drain the transport and wait for its atomic all-up snapshot. No held
     * key may be inherited from a launcher, prior session or reconnect. */
    mix_keyboard_reset_input();
}
static void hybrid_key_event(int action,const uint8_t *bytes,size_t len,void *ctx)
{
    if (action == MIX_KEY_GAME) {
        if (managed_game_input() && !mix_link_display_input(bytes, len)) {
            /* Failure to enqueue either edge cannot leave a key held.
             * STOP uses the existing reliable close barrier and host cleanup. */
            mix_link_stop_app();
            mix_ui_notice("Game keyboard input unavailable");
        }
        return;
    }
    if (action == MIX_KEY_DISPLAY) {
        physical_display_key();
        mix_keyboard_reset_input();
        return;
    }
    if (s_display_state == LINUX_DISPLAY) {
        /* Device-level controls remain local keys even when Linux owns pixels.
         * They update both sides; ordinary UI drawing remains suspended. */
        if(action==MIX_KEY_BRIGHT_UP||action==MIX_KEY_BRIGHT_DOWN){
            adjust_brightness(action==MIX_KEY_BRIGHT_UP?1:-1);return;
        }
        if(action==MIX_KEY_VOLUME_UP||action==MIX_KEY_VOLUME_DOWN){
            adjust_volume(action==MIX_KEY_VOLUME_UP?5:-5);return;
        }
        if(action==MIX_KEY_BACKLIGHT){adjust_keyboard_light();return;}
        if (action == MIX_KEY_TEXT) {
            if (!mix_link_display_input(bytes,len))mix_ui_notice("Linux keyboard input unavailable");
        } else if (action == MIX_KEY_IME_TOGGLE) {
            static const uint8_t toggle[]=MIX_IME_TOGGLE_SEQUENCE;
            mix_link_display_input(toggle,sizeof(toggle)-1);
        }
        return;
    }
    /* Local UI key handlers may draw immediately; keep them out of Linux
     * ownership and both transitions, not merely out of mix_ui_tick. */
    if (s_display_state == ESP_UI) key_event(action,bytes,len,ctx);
}

static void actions(void){mix_action_t a;
    while(mix_ui_take_action(&a)){
        if(a.kind==MIX_ACTION_DISPLAY_TOGGLE){physical_display_key();continue;}
        if(s_display_state!=ESP_UI)continue;
        switch(a.kind){
        case MIX_ACTION_TERMINAL_OPEN:
            if(mix_link_app_busy())mix_ui_notice("Return to Linux to use the desktop terminal");
            else if(!mix_link_open_app(MIX_APP_SHELL))mix_ui_notice("Linux is offline");
            break;
        case MIX_ACTION_TERMINAL_CLOSE:mix_link_close_terminal();break;
        case MIX_ACTION_TERM_GEOMETRY:mix_link_resize(mix_terminal_cols(),mix_terminal_rows());break;
        case MIX_ACTION_NET_SCAN:if(!mix_link_net_scan())mix_ui_notice("Network request unavailable");break;
        case MIX_ACTION_NET_CONNECT:
            if(!mix_link_net_connect(mix_ui_net_ssid(),mix_ui_net_passphrase()))mix_ui_notice("Network request unavailable");
            break;
        case MIX_ACTION_NET_FORGET:
            if(!mix_link_net_forget(mix_ui_net_ssid()))mix_ui_notice("Network request unavailable");break;
        case MIX_ACTION_BRIGHT_UP:adjust_brightness(1);break;
        case MIX_ACTION_BRIGHT_DOWN:adjust_brightness(-1);break;
        case MIX_ACTION_KBD_BACKLIGHT:adjust_keyboard_light();break;
        case MIX_ACTION_VOLUME_UP:case MIX_ACTION_VOLUME_DOWN:
            adjust_volume(a.kind==MIX_ACTION_VOLUME_UP?5:-5);break;
        case MIX_ACTION_JOB_START:mix_link_job(true);break;
        case MIX_ACTION_JOB_CANCEL:mix_link_job(false);break;
        case MIX_ACTION_INPUT_RESET:mix_keyboard_reset_input();break;
        case MIX_ACTION_FAN_MODE:
            if(!view.linux_online)mix_ui_notice("Linux is offline");
            else if(a.value>=0&&a.value<=3)mix_link_set_fan_mode((uint8_t)a.value);
            break;
        default:break;
        }
    }
}
void app_main(void){
    esp_err_t health=mix_health_init();
    ESP_LOGI(TAG,"%s %s - Linux default display; ESP settings",MIX_PRODUCT_NAME,MIX_VERSION);
    esp_err_t nvs=nvs_flash_init();
    /* Preserve original settings: never silently erase NVS on a migration error.
     * OTA's confirmed-state journal must see initialized NVS. */
    mix_ota_init();
    if(health!=ESP_OK)startup_failure("watchdog initialization",health);
    if(nvs!=ESP_OK)startup_failure("NVS initialization",nvs);
    esp_err_t e=mix_ota_init_worker();
    ota_worker_ready=e==ESP_OK;
    if(e!=ESP_OK)startup_failure("OTA worker allocation",e);
    e=mix_link_init();link_initialized=e==ESP_OK;
    if(e!=ESP_OK)startup_failure("link allocation",e);
    if(maintenance_mode||mix_health_maintenance_required())maintenance_loop();
    if((e=start_board())!=ESP_OK){startup_failure("board/LCD initialization",e);maintenance_loop();}
    if((e=mix_watchdog_task_reset(MIX_HEALTH_MAIN))!=ESP_OK){startup_failure("main watchdog",e);maintenance_loop();}
    if((e=start_backlight())!=ESP_OK){startup_failure("backlight initialization",e);maintenance_loop();}
    if((e=ttf_font_init())!=ESP_OK){startup_failure("font initialization",e);maintenance_loop();}
    if((e=mix_ui_init(panel))!=ESP_OK){startup_failure("UI allocation",e);maintenance_loop();}
    if((e=mix_watchdog_task_reset(MIX_HEALTH_MAIN))!=ESP_OK){startup_failure("main watchdog",e);maintenance_loop();}
    ina_bat=add_sensor(INA219_VBAT_ADDR);ina_usb=add_sensor(INA219_VBUS_ADDR);
    stc=add_sensor(STC3117_I2C_ADDR);cw=add_sensor(CW2015_I2C_ADDR);
    /* A sleeping CW2015 returns a frozen reading forever, so a failed wake is
     * the difference between a fallback gauge and a gauge that silently lies. */
    if(cw){esp_err_t e=cw2015_wake(cw);
        if(e!=ESP_OK){ESP_LOGW(TAG,"CW2015 wake failed: %s; dropping the fallback gauge",esp_err_to_name(e));cw=NULL;}}
    batt_log_start(ina_bat,ina_usb,stc,cw);
    /* Without AUDIO_3V3 the codec probe below cannot possibly succeed, so a
     * failure here is worth naming rather than discovering as "no ES8389". */
    esp_err_t dac_power=aw9523_update_bits(aw,AW9523_REG_OUTPUT_P1,AW9523_P1_DAC_3V3_EN,AW9523_P1_DAC_3V3_EN);
    if(dac_power==ESP_OK)dac_power=aw9523_update_bits(aw,AW9523_REG_CONFIG_P1,AW9523_P1_DAC_3V3_EN,0);
    if(dac_power!=ESP_OK){startup_failure("audio power initialization",dac_power);maintenance_loop();}
    set_amp(false);vTaskDelay(pdMS_TO_TICKS(200));
    portENTER_CRITICAL(&data_lock);device_service_enabled=true;portEXIT_CRITICAL(&data_lock);
    start_usb(true);
    if(xTaskCreate(device_task,"devices",6144,NULL,3,NULL)!=pdPASS)ESP_LOGE(TAG,"Device task allocation failed");
    if(mix_keyboard_init(hybrid_key_event,NULL)!=ESP_OK)mix_ui_notice("Keyboard unavailable");
    gpio_config_t button={.pin_bit_mask=1ULL<<PIN_BOOT_BTN,.mode=GPIO_MODE_INPUT,.pull_up_en=GPIO_PULLUP_ENABLE};
    esp_err_t btn=gpio_config(&button);
    if(btn!=ESP_OK)ESP_LOGW(TAG,"BOOT button unavailable: %s",esp_err_to_name(btn));
    mix_ui_volume(volume);
    mix_link_set_controls((uint8_t)(brightness*10),(uint8_t)volume);
    int prev=1,candidate=1;
    uint32_t edge=0;char old_notice[96]={0};
    last_tp_retry=clock_ms()-5001u;
    mix_present_set_wait_hook(touch_wait_sample,NULL);
    bool unhealthy_started=false,draw_error_reported=false;uint32_t unhealthy_since=0;
    while(true){
        uint32_t ms=clock_ms(),stamp;
        portENTER_CRITICAL(&data_lock);view=sampled;stamp=sample_ms;portEXIT_CRITICAL(&data_lock);
        if((uint32_t)(ms-stamp)>3000){view.battery_valid=view.usb_valid=view.soc_valid=view.headphone_valid=false;}
        view.brightness=brightness;view.free_psram=(uint32_t)heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
        mix_link_tick(ms,&view);
        /* Consume the durable OTA restart before input/audio/UI work. The
         * only intervening work is bounded reclamation of an owned LCD bus. */
        if(mix_link_take_restart_request()){display_maintenance_tick();mix_restart();}
        uint8_t shared_brightness,shared_volume;
        if(mix_link_take_controls(&shared_brightness,&shared_volume)){
            /* Host audio already reaches the physical codec through USB UAC.
             * Publish its slider value without applying a second gain change. */
            volume=shared_volume;mix_ui_volume(volume);
            int wanted=shared_brightness/10;
            if(wanted!=brightness&&apply_brightness(wanted-brightness)!=ESP_OK)
                mix_ui_notice("Shared brightness update failed");
            view.brightness=brightness;
        }
        /* Ownership decisions happen after the link has published Linux
         * readiness/online state, and before any local touch or present call.
         * Boot policy uses fresh trial/maintenance state before draining OPEN. */
        view.firmware_on_trial=mix_ota_pending_verify();
        desktop_start_tick(ms);
        display_owner_tick(ms);
        sync_game_input();
        bool esp_display = s_display_state == ESP_UI;
        if(mix_link_take_input_reset())mix_keyboard_reset_input();
        if(esp_display){
            /* Previously sampled gestures precede a newly observed lock key. */
            dispatch_touch();
            mix_keyboard_tick(ms);view.keyboard_online=mix_keyboard_online();view.keyboard_overflows=mix_keyboard_overflows();
            /* Drain previous display-wait input before recovery or fresh polling,
             * then apply the newest sample before the next UI render. */
            dispatch_touch();
            if((!tp||tp_errors>=3)&&(uint32_t)(ms-last_tp_retry)>5000){
                last_tp_retry=ms;touch_x=touch_y=0;tp_down=false;
                touch_read_at=touch_count=0;mix_ui_touch_cancel();
                esp_err_t retry=recover_touch();
                if(retry==ESP_OK){tp_errors=0;ESP_LOGI(TAG,"GT911 touch recovered");}
                else ESP_LOGW(TAG,"GT911 recovery failed: %s",esp_err_to_name(retry));
            }
            sample_touch(clock_ms(),true);
            dispatch_touch();
        } else {
            /* Keep the keyboard/link alive for RELEASE/STOP while Linux owns
             * the panel, but never poll GT911 or submit an ESP frame. */
            mix_keyboard_tick(ms);
            view.keyboard_online=mix_keyboard_online();
            view.keyboard_overflows=mix_keyboard_overflows();
        }
        int level=gpio_get_level(PIN_BOOT_BTN);
        if(level!=candidate){candidate=level;edge=ms;}
        if(level!=prev&&(uint32_t)(ms-edge)>=40){
            bool pressed=prev==1&&level==0;
            prev=level;
            if(pressed) physical_display_key();
        }
        actions();
        /* Actions can OPEN then STOP before the next link tick. Publish the
         * close barrier now so UI never treats the pre-action idle snapshot
         * as an acknowledgement and leaves a still-closing application. */
        view.app_busy=mix_link_app_busy();
        keyboard_light_feedback_tick();
        display_owner_tick(clock_ms());
        esp_display = s_display_state == ESP_UI;
        const char *msg=mix_link_notice();if(strcmp(msg,old_notice)){snprintf(old_notice,sizeof(old_notice),"%s",msg);if(esp_display)mix_ui_notice(msg);}
        view.firmware_on_trial=mix_ota_pending_verify();
        if(esp_display){
            display_prepare_esp_frame();
#if CONFIG_MIX_STATIC_DISPLAY_DIAGNOSTIC
            if (!display_diagnostic_tick(clock_ms()))
#endif
                mix_ui_tick(&view,clock_ms());
            /* Ordinary returns remain dark until a complete settings frame. */
            display_finish_esp_frame();
        }

        /* Only a completed render/loop counts as main-task progress. Driver
         * success, continuing scanout, USB init and actual IO/OTA worker loops
         * are distinct evidence; USB mount alone is not a protocol health test. */
        e=mix_watchdog_task_reset(MIX_HEALTH_MAIN);
        if(e!=ESP_OK){startup_failure("main watchdog progress",e);maintenance_loop();}
        ms=clock_ms();
        esp_err_t usb;
        if(mix_health_usb_finished(&usb)){
            if(usb!=ESP_OK){startup_failure("USB/link initialization",usb);maintenance_loop();}
            portENTER_CRITICAL(&data_lock);esp_err_t audio_error=audio_boot_error;portEXIT_CRITICAL(&data_lock);
            if(audio_error!=ESP_OK){startup_failure("audio initialization",audio_error);maintenance_loop();}
        }
        bool draw=esp_display&&mix_ui_draw_healthy();
        if(!draw&&!draw_error_reported&&esp_display){
            ESP_LOGE(TAG,"UI draw submission failed: %s",esp_err_to_name(mix_ui_last_draw_error()));
            draw_error_reported=true;
        }else if(draw)draw_error_reported=false;
        bool local_healthy=draw&&rgb_progress_healthy(ms)&&mix_health_usb_ready()&&mix_health_progress_ok(ms);
        /* Linux ownership is a legitimate runtime state, but never proves the
         * ESP display works for OTA trial confirmation. */
        bool runtime_healthy=local_healthy ||
            (s_display_state==LINUX_DISPLAY&&mix_link_display_ready()&&
             mix_link_host_healthy(ms)&&mix_health_usb_ready()&&mix_health_progress_ok(ms));
        mix_health_handoff(ms);
        mix_ota_local_health_tick(ms,local_healthy);
        mix_ota_health_tick(ms,local_healthy&&mix_link_host_healthy(ms));
        mix_health_note_stable(ms,local_healthy);
        if(runtime_healthy)unhealthy_started=false;
        else {
            if(!unhealthy_started){unhealthy_started=true;unhealthy_since=ms;}
            /* Trial timeout/rollback belongs to mix_ota_local_health_tick.
             * A valid image stays reachable for repair instead of rebooting
             * repeatedly or attempting LCD SPI initialization over live I2S. */
            if(!mix_ota_pending_verify()&&(uint32_t)(ms-unhealthy_since)>=MIX_HEALTH_WATCHDOG_MS){
                startup_failure("local UI/USB progress lost",ESP_ERR_TIMEOUT);maintenance_loop();
            }
        }
        if(mix_link_take_boot_request()){
            display_maintenance_tick();
            mix_keyboard_reset_input();
            if(s_display_state==ESP_UI){mix_ui_notice("Entering ROM download mode");mix_ui_tick(&view,ms);}
            vTaskDelay(pdMS_TO_TICKS(100));REG_WRITE(RTC_CNTL_OPTION1_REG,RTC_CNTL_FORCE_DOWNLOAD_BOOT);esp_restart();
        }
        /* RGB presentation paces motion at frame boundaries; avoid adding a
         * fixed 20 ms sleep to every animation frame. Input polling is bounded
         * independently, and OTA retains its existing 5 ms cadence. */
        vTaskDelay(pdMS_TO_TICKS(view.ota_state==MIX_OTA_RECEIVING?5:mix_ui_needs_fast_tick()?2:20));
    }
}
