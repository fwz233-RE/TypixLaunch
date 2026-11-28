/* Host-only UI integration harness. Built by test_preview_ui.py with SDK stubs.
 *
 * The firmware UI is included as a translation unit so the test can inspect the
 * page, section and passphrase state directly. Everything below the UI - the
 * panel, NVS, the font, the battery log and the USB link - is replaced by a
 * stub that records what the UI asked for, so a drawing mistake shows up as a
 * failed assertion instead of a corrupted panel.
 */
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include "../firmware/esp32s3/main/mix_terminal.h"
static void recorded_terminal_clean(void);
#define mix_terminal_clean recorded_terminal_clean
#include "../firmware/esp32s3/main/mix_ui.c"
#undef mix_terminal_clean

static unsigned terminal_cleans;
static void recorded_terminal_clean(void) { terminal_cleans++; mix_terminal_clean(); }
static bool record_text, layout_metrics, record_body_only;
static unsigned text_count, glyph_count, width_calls;
static struct { int x, y, size, width; uint16_t color; char value[160]; } text_calls[128];
static unsigned draws, full_draws, deferred_draws, allocations, cell_draws;
static uint32_t clk = 10000, fake_present_ms;
static unsigned long long presented_pixels;
static int last_x0,last_x1;
static int last_y0, last_y1;
static long presented_rows;          /* rows handed to the panel since the last reset */
static uint16_t *guarded;
static bool fake_font = true;
static esp_err_t next_draw_error;
static int cell_w_seen, cell_h_seen, cell_size_seen;
static bool fake_deferred_pending;
static unsigned last_rect_count;
static mix_present_rect_t last_rects[MIX_PRESENT_MAX_RECTS];
static uint16_t screen[W*H];

/* ---------- platform stubs ---------- */
void *heap_caps_malloc(size_t n, unsigned caps) {
    (void)caps; allocations++; assert(n == 1572864);
    guarded = calloc(1, n + 4); assert(guarded);
    guarded[0] = 0xa55a; guarded[n / 2 + 1] = 0x5aa5;
    return guarded + 1;
}
int64_t esp_timer_get_time(void){return (int64_t)clk*1000;}
esp_err_t mix_present_get_stats(mix_present_stats_t *out) {
    assert(out);memset(out,0,sizeof(*out));out->frame_count=clk/35;out->present_count=draws;return ESP_OK;
}
esp_err_t mix_present_init(esp_lcd_panel_handle_t p){assert(p);return ESP_OK;}
esp_err_t mix_present_rects(const mix_present_rect_t *regions,unsigned count,const uint16_t *pixels) {
    assert(regions&&count>0&&count<=MIX_PRESENT_MAX_RECTS);
    assert(pixels==fb&&guarded[0]==0xa55a&&guarded[786433]==0x5aa5);
    int x0=W,x1=0,y0=H,y1=0;
    for(unsigned i=0;i<count;i++) {
        const mix_present_rect_t *r=&regions[i];
        assert(r->x0>=0&&r->x1<=W&&r->x1>r->x0&&r->y0>=0&&r->y1<=H&&r->y1>r->y0);
        if(r->x0<x0)x0=r->x0;
        if(r->x1>x1)x1=r->x1;
        if(r->y0<y0)y0=r->y0;
        if(r->y1>y1)y1=r->y1;
        presented_rows+=r->y1-r->y0;
        presented_pixels+=(unsigned long long)(r->x1-r->x0)*(r->y1-r->y0);
    }
    draws++;
    if(count==1&&x0==0&&x1==W&&y0==0&&y1==H)full_draws++;
    if(next_draw_error!=ESP_OK) {
        esp_err_t error=next_draw_error;next_draw_error=ESP_OK;return error;
    }
    clk+=fake_present_ms;
    for(unsigned i=0;i<count;i++) {
        const mix_present_rect_t *r=&regions[i];
        for(int y=r->y0;y<r->y1;y++)memcpy(screen+y*W+r->x0,fb+y*W+r->x0,(r->x1-r->x0)*2);
    }
    fake_deferred_pending=false;
    last_rect_count=count;memcpy(last_rects,regions,count*sizeof(*regions));
    last_x0=x0;last_x1=x1;last_y0=y0;last_y1=y1;return ESP_OK;
}
esp_err_t mix_present_rects_deferred(const mix_present_rect_t *regions,unsigned count,const uint16_t *pixels) {
    deferred_draws++;
    esp_err_t result=mix_present_rects(regions,count,pixels);
    if(result==ESP_OK)fake_deferred_pending=true;
    return result;
}
esp_err_t mix_present_rect(int x0,int y0,int x1,int y1,const uint16_t *pixels) {
    const mix_present_rect_t r={x0,y0,x1,y1};return mix_present_rects(&r,1,pixels);
}

/* The status bar prints the first four bytes of the ELF hash so the running
 * firmware can be told apart on the device. Fixed values here: the test
 * asserts layout, not which binary was compiled. */
const esp_app_desc_t *esp_app_get_description(void) {
    static const esp_app_desc_t desc = { .date = "Jan  1 2026", .time = "00:00:00",
                                         .app_elf_sha256 = { 0xe7, 0xcc, 0x4d, 0xe3 } };
    return &desc;
}

/* A faithful little NVS: keys start absent, so the UI's own defaults are
 * actually exercised, and a value the UI writes is read back the way the real
 * flash-backed store would return it. */
typedef struct { char key[16]; uint8_t value; bool present; } nvs_entry_t;
static nvs_entry_t nvs_store[8], nvs_staged[8];
static unsigned nvs_fail_open,nvs_fail_get,nvs_fail_set,nvs_fail_commit;
esp_err_t nvs_open(const char *ns, int mode, nvs_handle_t *h) {
    assert(strcmp(ns, "mixui") == 0);
    if(nvs_fail_open){nvs_fail_open--;return ESP_ERR_INVALID_STATE;}
    if(mode==NVS_READWRITE)memcpy(nvs_staged,nvs_store,sizeof(nvs_store));
    *h = 1; return ESP_OK;
}
esp_err_t nvs_get_u8(nvs_handle_t h, const char *key, uint8_t *v) {
    (void)h;
    if(nvs_fail_get){nvs_fail_get--;return ESP_ERR_INVALID_STATE;}
    for (unsigned i = 0; i < 8; i++)
        if (nvs_store[i].present && !strcmp(nvs_store[i].key, key)) { *v = nvs_store[i].value; return ESP_OK; }
    return ESP_ERR_NVS_NOT_FOUND;
}
esp_err_t nvs_set_u8(nvs_handle_t h, const char *key, uint8_t v) {
    (void)h;
    if(nvs_fail_set){nvs_fail_set--;return ESP_ERR_INVALID_STATE;}
    for (unsigned i = 0; i < 8; i++)
        if (!nvs_staged[i].present || !strcmp(nvs_staged[i].key, key)) {
            snprintf(nvs_staged[i].key, sizeof(nvs_staged[i].key), "%s", key);
            nvs_staged[i].value = v; nvs_staged[i].present = true; return ESP_OK;
        }
    return ESP_ERR_NO_MEM;
}
esp_err_t nvs_commit(nvs_handle_t h) {
    (void)h;
    if(nvs_fail_commit){nvs_fail_commit--;return ESP_ERR_INVALID_STATE;}
    for (unsigned i = 0; i < 8; i++) if (nvs_staged[i].present) nvs_store[i] = nvs_staged[i];
    return ESP_OK;
}
void nvs_close(nvs_handle_t h) { (void)h; }

bool ttf_font_ready(void) { return fake_font; }
int ttf_text_width(int size, const char *s) {
    if(record_text)width_calls++;
    if(!layout_metrics)return (int)strlen(s)*12;
    /* Size-aware, deliberately wide Latin and full-width CJK estimates.
     * This checks layout contracts, not the appearance of an installed font. */
    int width=0;
    for(const unsigned char *p=(const unsigned char *)s;*p;p++) {
        if((*p&0xc0)==0x80)continue;
        width+=*p>=0x80?size:(size*62+99)/100;
    }
    return width;
}
int ttf_draw_text(uint16_t *buf, int w, int h, int x, int y, int size, uint16_t color, const char *s) {
    (void)size;
    if (record_text&&(!record_body_only||y<CONTENT_H)) {
        assert(text_count < sizeof(text_calls) / sizeof(text_calls[0]));
        text_calls[text_count].x = x; text_calls[text_count].y = y;
        text_calls[text_count].size=size; text_calls[text_count].width=ttf_text_width(size,s);
        text_calls[text_count].color=color;
        snprintf(text_calls[text_count++].value, sizeof(text_calls[0].value), "%s", s);
    }
    assert(buf == fb && w == W && h>0 && h<=H);
    assert(h == draw_limit_y);
    if (x >= 0 && x < w && y >= draw_clip_y0 && y < h) buf[y * w + x] = color;
    /* Give numeric page labels content-dependent pixels. A one-pixel font
     * stub makes "1 / 11" and "2 / 11" indistinguishable on the panel, hiding
     * missed label presents. These seven-bit signatures are not font glyphs. */
    return 12;
}
int ttf_draw_text_clipped(uint16_t *buf, int w, int h, int clip_y0, int clip_y1,
                          int x, int y, int size, uint16_t color, const char *s) {
    assert(h==H&&clip_y0==draw_clip_y0&&clip_y1==draw_limit_y);
    return ttf_draw_text(buf,w,clip_y1,x,y,size,color,s);
}
void ttf_draw_cell(uint16_t *buf, int w, int h, int x, int y, int cell_w, int cell_h, int size,
                   uint16_t color, uint32_t cp, bool bold) {
    (void)cp; (void)bold; cell_draws++;
    assert(buf == fb && w == W && h == H);
    /* The cell must match the geometry preset the UI claims to be using, and
     * must never reach outside the framebuffer. */
    assert(cell_w == geom()->cw || cell_w == 2 * geom()->cw);
    assert(cell_h == geom()->ch && size == geom()->font);
    assert(x >= 0 && x + cell_w <= w && y >= 0 && y + cell_h <= CONTENT_H);
    buf[y * w + x] = color;
}
/* The icon path renders a real glyph bitmap. A solid square is enough: the test
 * cares that the icon is centred inside the framebuffer, not what it depicts. */
bool ttf_font_glyph(uint32_t cp, int size, ttf_glyph_t *out) {
    (void)cp;
    if (record_text&&(!record_body_only||draw_limit_y<=CONTENT_H)) glyph_count++;
    if (!fake_font || size <= 0) return false;
    static uint8_t alpha[64 * 64];
    int side = size > 64 ? 64 : size;
    memset(alpha, 0xff, (size_t)side * side);
    *out = (ttf_glyph_t){ .bitmap = alpha, .w = (int16_t)side, .h = (int16_t)side,
                          .left = 0, .top = (int16_t)side, .advance = (int16_t)side };
    return true;
}
int batt_log_get(batt_sample_t *out, int max) {
    assert(max == BATT_LOG_CAP);
    for (int i = 0; i < max; i++)
        out[i] = (batt_sample_t){.mv = (uint16_t)(3000 + i), .ma = (int16_t)(i - 360),
                                 .soc = (int8_t)(i % 101), .plugged = 1};
    return max;
}

/* The link is a stub: the UI may only read network state, never reach past it. */
static mix_net_entry_t networks[MIX_NET_MAX];
static int network_count;
static bool net_busy;
static char net_message[96];
int mix_link_net_list(const mix_net_entry_t **out) { *out = networks; return network_count; }
bool mix_link_net_busy(void) { return net_busy; }
const char *mix_link_net_message(void) { return net_message; }


static uint32_t step(uint32_t ms){clk+=ms;return clk;}
static void tick(mix_view_t *v,uint32_t ms){mix_ui_tick(v,step(ms));}
static void tap(int x,int y){mix_ui_touch(x,y,true);mix_ui_touch(x,y,false);}
static void key(const char *s){mix_ui_key((const uint8_t *)s,strlen(s));}
static mix_action_t take(mix_action_kind_t kind){mix_action_t a;assert(mix_ui_take_action(&a));assert(a.kind==kind);return a;}
static void empty(void){mix_action_t a;assert(!mix_ui_take_action(&a));}
static void root(mix_view_t *v){mix_ui_show_settings();mix_ui_touch(0,0,false);tick(v,20);assert(page==PAGE_SETTINGS&&settings_view==SETTINGS_DASHBOARD);empty();}
static void open_menu(mix_view_t *v){root(v);tap(DASH_MORE_X+DASH_MORE_W/2,DASH_MORE_Y+DASH_MORE_H/2);tick(v,20);assert(page==PAGE_SETTINGS&&settings_view==SETTINGS_MENU);empty();}
static void category(mix_view_t *v,int index){open_menu(v);tap(100+(index%2)*496,70+(index/2)*152);tick(v,20);assert(settings_view==SETTINGS_DETAIL&&section==settings_category(index));}
int main(int argc,char **argv){
 (void)argc;(void)argv;
 mix_view_t v={.linux_online=true,.keyboard_online=true,.brightness=5,.audio_ready=true,
               .linux_cpu=18.0f,.linux_temp=51.3f,.linux_cpu_mhz=2400,
               .linux_mem_used_kib=768*1024,.linux_mem_total_kib=4096*1024,
               .linux_fan_rpm=0,.linux_fan_pwm=0};
 mix_terminal_init();
 assert(mix_ui_init(NULL)==ESP_ERR_INVALID_ARG);
 assert(mix_ui_init((void*)1)==ESP_OK);assert(allocations==1);
 assert(mix_ui_init((void*)1)==ESP_ERR_INVALID_STATE);
 tick(&v,20);assert(page==PAGE_SETTINGS&&settings_view==SETTINGS_DASHBOARD&&mix_ui_draw_healthy());empty();
 size_t bytes;uint16_t width,height;assert(mix_ui_framebuffer(&bytes,&width,&height)==fb);
 assert(bytes==1572864&&width==1024&&height==768);
 /* Stopped fan (0 RPM) performs zero idle redraws. */
 unsigned before=draws;tick(&v,300);assert(draws==before);
 /* Active fan updates only the bounded rotor rect with smooth breathing cadence. */
 v.linux_fan_rpm=6641;v.linux_fan_pwm=130;v.linux_fan_mode=1;tick(&v,1000);
 before=draws;unsigned full_before=full_draws;uint8_t step_before=fan_breath_step;
 tick(&v,60);assert(draws==before&&fan_breath_step==step_before);
 tick(&v,40);assert(draws==before+1&&full_draws==full_before&&fan_breath_step==(uint8_t)((step_before+1)%DASH_FAN_BREATH_STEPS));
 assert(last_x0==DASH_FAN_DIRTY_X0&&last_x1==DASH_FAN_DIRTY_X1);
 assert(last_y0==DASH_FAN_DIRTY_Y0&&last_y1==DASH_FAN_DIRTY_Y1);
 /* High RPM (>=8000) breathes faster at 70 ms/step. */
 v.linux_fan_rpm=9200;v.linux_fan_pwm=220;v.linux_fan_mode=2;tick(&v,1000);
 before=draws;step_before=fan_breath_step;
 tick(&v,70);assert(draws==before+1&&fan_breath_step==(uint8_t)((step_before+1)%DASH_FAN_BREATH_STEPS));
 /* Back navigation: detail -> 8-tile menu -> dashboard; Home -> dashboard. */
 category(&v,0);tap(60,700);tick(&v,20);assert(settings_view==SETTINGS_MENU);
 tap(60,700);tick(&v,20);assert(settings_view==SETTINGS_DASHBOARD);
 category(&v,1);tap(180,700);tick(&v,20);assert(settings_view==SETTINGS_DASHBOARD);
 /* Stop fan again for deterministic non-animating layout and footer assertions. */
 v.linux_fan_rpm=0;v.linux_fan_pwm=0;tick(&v,1000);
 /* Dashboard and every fixed category remain reachable & bounded in both languages and 12 themes. */
 for(int t=0;t<MIX_THEME_COUNT;t++)for(int lang=0;lang<2;lang++) {
  theme=t;language=lang;layout_metrics=true;
  root(&v);record_text=true;record_body_only=true;text_count=0;settings_body_draw();record_text=false;
  for(unsigned j=0;j<text_count;j++){
   assert(text_calls[j].x>=0&&text_calls[j].x+text_calls[j].width<=W);
   assert(text_calls[j].y>=0&&text_calls[j].y+text_calls[j].size<=CONTENT_H);
  }
  for(int i=0;i<SEC_COUNT;i++) {
   category(&v,i);record_text=true;record_body_only=true;text_count=0;settings_body_draw();record_text=false;
   for(unsigned j=0;j<text_count;j++){
    assert(text_calls[j].x>=0&&text_calls[j].x+text_calls[j].width<=W);
    assert(text_calls[j].y>=0&&text_calls[j].y+text_calls[j].size<=CONTENT_H);
   }
  }
 }
 layout_metrics=false;
 category(&v,0);tap(SET_THEME_X0+SET_THEME_W+SET_THEME_GAP_X+20,SET_THEME_Y0+30);assert(theme==1);
 load_prefs();assert(theme==1);empty();
 category(&v,1);tap(100,200);take(MIX_ACTION_BRIGHT_DOWN);tap(450,200);take(MIX_ACTION_BRIGHT_UP);
 tap(450,420);assert(language==1);load_prefs();assert(language==1);
 /* Drag threshold and failed-sample quarantine never synthesize a click. */
 mix_ui_touch(100,200,true);mix_ui_touch(113,200,true);mix_ui_touch(100,200,false);empty();
 mix_ui_touch(100,200,true);mix_ui_touch_cancel();mix_ui_touch(100,200,false);empty();tap(100,200);take(MIX_ACTION_BRIGHT_DOWN);
 category(&v,2);tap(100,200);take(MIX_ACTION_VOLUME_DOWN);tap(450,200);take(MIX_ACTION_VOLUME_UP);
 tap(100,400);take(MIX_ACTION_KBD_BACKLIGHT);tap(100,550);take(MIX_ACTION_TERM_GEOMETRY);assert(geometry==0);
 /* Network paging, bounded local text, modal input isolation and erasure. */
 network_count=5;for(int i=0;i<network_count;i++){snprintf(networks[i].ssid,sizeof(networks[i].ssid),"network-%d",i);networks[i].secured=true;}
 category(&v,3);tap(800,120);take(MIX_ACTION_NET_SCAN);tap(450,520);assert(net_scroll==3);
 tap(100,240);assert(net_view&&!strcmp(net_ssid,"network-3"));key("secret-password");assert(net_pass_len==15);
 tap(100,470);take(MIX_ACTION_NET_CONNECT);assert(!strcmp(mix_ui_net_passphrase(),"secret-password"));tick(&v,20);assert(!net_pass[0]);
 key("temporary");tap(450,470);assert(modal==MIX_ACTION_NET_FORGET&&!mix_ui_terminal_visible());key("\033");assert(!modal);empty();
 key("\033");assert(!net_view&&!net_pass[0]);
 /* Return hook cancels password, modal and a held gesture without STOP/CLOSE. */
 tap(100,240);key("discard");tap(450,470);mix_ui_touch(700,480,true);
 mix_ui_show_settings();assert(!modal&&!net_pass[0]&&touch_block_until_up&&!mix_ui_draw_healthy());empty();
 mix_ui_touch(700,480,false);tick(&v,20);assert(mix_ui_draw_healthy());
 tap(300,700);take(MIX_ACTION_DISPLAY_TOGGLE);empty();
 /* Cooling fan mode selection lives at tile index 6 (left of Version info). */
 category(&v,6);assert(section==SEC_FAN);
 for(int i=0;i<4;i++) {
  int rx=FAN_CARD_X0+(i%2)*(FAN_CARD_W+FAN_CARD_GAP_X)+60;
  int ry=FAN_CARD_Y0+(i/2)*(FAN_CARD_H+FAN_CARD_GAP_Y)+60;
  tap(rx,ry);mix_action_t a=take(MIX_ACTION_FAN_MODE);assert(a.value==i&&view.linux_fan_mode==i);
 }
 /* Communication diagnostics and maintenance shell are merged into Device status (Runtime & maint. tab). */
 category(&v,5);tap(800,120);tick(&v,20);assert(device_page==2);
 tap(100,560);assert(modal==MIX_ACTION_JOB_START);key("\r");take(MIX_ACTION_JOB_START);
 v.job_running=true;tick(&v,1000);tap(100,560);assert(modal==MIX_ACTION_JOB_CANCEL);key("\r");take(MIX_ACTION_JOB_CANCEL);
 tap(600,560);assert(page==PAGE_TERMINAL);take(MIX_ACTION_TERMINAL_OPEN);assert(!mix_ui_terminal_visible());
 v.terminal_open=true;v.running_app=MIX_APP_SHELL;v.app_busy=true;tick(&v,20);assert(mix_ui_terminal_visible());
 mix_terminal_feed((const uint8_t *)"hello",5);before=draws;tick(&v,20);assert(draws>before&&deferred_draws>0);
 before=draws;tick(&v,20);assert(draws==before);
 mix_terminal_feed((const uint8_t *)" world",6);next_draw_error=ESP_ERR_INVALID_STATE;tick(&v,20);
 assert(!mix_ui_draw_healthy()&&mix_terminal_dirty(0));tick(&v,20);assert(mix_ui_draw_healthy()&&!mix_terminal_dirty(0));
 v.maintenance_busy=true;tick(&v,20);assert(!mix_ui_terminal_visible());tap(60,700);empty();
 v.maintenance_busy=false;tick(&v,20);tap(60,700);take(MIX_ACTION_TERMINAL_CLOSE);assert(page==PAGE_SETTINGS);empty();
 /* Show-settings never closes an existing session. */
 category(&v,5);tap(800,120);tick(&v,20);tap(600,560);take(MIX_ACTION_TERMINAL_OPEN);mix_ui_show_settings();empty();tick(&v,20);
 /* Local confirmations consume local keys without forwarding terminal data. */
 category(&v,5);tap(450,560);assert(modal==MIX_ACTION_INPUT_RESET);key("\r");take(MIX_ACTION_INPUT_RESET);
 /* Footer telemetry and feedback avoid repeated full submissions. */
 root(&v);before=full_draws;v.host_time_s=86400;tick(&v,1000);assert(full_draws==before&&last_y0==STATUS_Y);
 before=draws;tick(&v,20);assert(draws==before);
 mix_ui_feedback(MIX_UI_VOLUME,65);tick(&v,20);assert(last_y0==TOAST_Y&&volume_percent==65);
 tick(&v,1500);assert(!toast.active);
 mix_ui_notice("test\nnotice");assert(!strcmp(notice,"test notice"));tick(&v,20);assert(notice_visible);
 tick(&v,5000);assert(!notice_visible);
 mix_ui_display_resume();assert(!mix_ui_draw_healthy());next_draw_error=ESP_ERR_INVALID_STATE;tick(&v,20);assert(!mix_ui_draw_healthy());tick(&v,20);assert(mix_ui_draw_healthy());
 char perf[256];assert(mix_ui_performance(perf,sizeof(perf))>0&&strstr(perf,"frames"));
 assert(guarded[0]==0xa55a&&guarded[786433]==0x5aa5);
 puts("settings maintenance UI passed: bilingual layouts, persistence, controls, network privacy, cancellation, diagnostics, shell, sparse batches, draw recovery");
 return 0;
}
