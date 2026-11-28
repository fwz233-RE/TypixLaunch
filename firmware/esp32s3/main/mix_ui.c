/* SPDX-License-Identifier: MIT
 * TypixOS local settings and shell maintenance UI. One 1.5 MiB framebuffer;
 * fixed settings pages and sparse terminal row batches keep idle refresh low.
 */
#include "mix_ui.h"
#include "mix_link.h"
#include "mix_md3.h"
#include "mix_nav_icons.h"
#include "mix_fan_anim.h"
#include "mix_terminal.h"
#include "mix_present.h"
#include "esp_timer.h"
#include "ttf_font.h"
#include "batt_log.h"
#include "esp_app_desc.h"
#include "esp_heap_caps.h"
#include "nvs.h"
#include <time.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define W 1024
#define H 768
#define STATUS_H 120
#define STATUS_Y (H-STATUS_H)
#define CONTENT_H STATUS_Y
_Static_assert(CONTENT_H == MIX_PRESENT_BODY_END, "UI/presenter content bounds disagree");
/* Settings and dashboard are fixed pages. There is deliberately no content
 * drag or scroll offset: every control sits inside the 648-pixel body. */
typedef enum { SETTINGS_DASHBOARD, SETTINGS_MENU, SETTINGS_DETAIL } settings_view_t;
static settings_view_t settings_view = SETTINGS_DASHBOARD;
static bool settings_tap_active;
static uint8_t fan_breath_step;
static uint32_t fan_anim_ms;
static int settings_tap_x,settings_tap_y;
static int draw_offset_y,draw_limit_y=CONTENT_H,draw_clip_y0;
static bool touch_block_until_up,settings_body_dirty,settings_footer_dirty;
static uint32_t settings_frame_ms;
#define TOAST_Y (CONTENT_H-116)
#define TOAST_H 104
static struct { bool active,dirty,shown; mix_ui_feedback_t kind; int value; uint32_t at; } toast;
static void toast_draw(void);
static void navigation_back(void);
static void dashboard_open(void);
static void settings_menu_open(void);
#define RGB(r,g,b) ((uint16_t)((((r)>>3)<<11)|(((g)>>2)<<5)|((b)>>3)))
_Static_assert(W * H * sizeof(uint16_t) == 1572864, "UI framebuffer must be 1.5 MiB");

typedef enum { PAGE_SETTINGS,PAGE_TERMINAL } page_t;
typedef enum { SEC_APPEARANCE,SEC_DISPLAY,SEC_INPUT,SEC_NETWORK,SEC_POWER,
 SEC_DEVICE,SEC_FAN,SEC_ABOUT,SEC_COUNT } section_t;
typedef struct { uint16_t bg, card, raised, text, muted, accent, warning; } palette_t;
static uint8_t theme, language, geometry=1;
static const palette_t palettes[MIX_THEME_COUNT] = {
 {RGB(19,23,26),RGB(29,35,39),RGB(43,51,56),RGB(240,245,243),RGB(163,178,176),RGB(135,235,194),RGB(244,190,111)},
 {RGB(241,244,240),RGB(255,255,251),RGB(222,231,221),RGB(29,46,38),RGB(78,101,90),RGB(24,116,81),RGB(151,80,14)},
 {RGB(17,25,42),RGB(26,38,59),RGB(39,55,80),RGB(235,242,255),RGB(165,187,215),RGB(136,193,255),RGB(255,202,132)},
 {RGB(29,24,22),RGB(42,34,29),RGB(60,48,36),RGB(255,242,221),RGB(198,176,146),RGB(244,188,106),RGB(255,154,128)},
 {RGB(14,25,36),RGB(22,40,58),RGB(36,62,84),RGB(235,247,255),RGB(168,202,219),RGB(110,201,255),RGB(255,183,137)},
 {RGB(246,242,251),RGB(255,250,255),RGB(230,221,240),RGB(45,35,57),RGB(94,78,110),RGB(100,78,170),RGB(178,66,80)},
 {RGB(39,18,26),RGB(56,25,37),RGB(80,36,53),RGB(255,236,239),RGB(220,165,181),RGB(255,143,177),RGB(255,183,129)},
 {RGB(255,248,238),RGB(255,253,245),RGB(244,228,198),RGB(60,44,20),RGB(111,88,54),RGB(149,91,0),RGB(186,58,35)},
 {RGB(11,31,30),RGB(16,48,46),RGB(24,69,65),RGB(226,250,246),RGB(157,201,194),RGB(83,218,200),RGB(255,185,128)},
 {RGB(241,243,255),RGB(251,252,255),RGB(219,225,250),RGB(30,39,79),RGB(77,91,133),RGB(70,83,170),RGB(181,69,65)},
 {RGB(40,22,20),RGB(60,30,28),RGB(84,43,39),RGB(255,237,234),RGB(224,166,156),RGB(255,146,122),RGB(255,193,96)},
 {RGB(246,248,237),RGB(254,255,248),RGB(224,233,197),RGB(38,48,28),RGB(83,99,67),RGB(83,117,24),RGB(179,65,17)}
};
#define P (palettes[theme<MIX_THEME_COUNT?theme:0])

/* Both presets fit inside the parser's 80x28 buffer, so switching costs no
 * extra memory. The 3.2 inch panel is why the larger cell exists at all. */
typedef struct { uint8_t cols, rows, cw, ch, font; } geometry_t;
static const geometry_t geometries[2] = {
 {80, 27, 12, 24, 20},   /* compact: 960x648 above the bottom bar */
 {64, 20, 16, 32, 30},   /* large:   1024x640, readable at arm's length */
};
#define GEOMETRY_COUNT 2
static uint16_t *fb;
static bool first_frame_presented;
static esp_err_t last_draw_error=ESP_ERR_INVALID_STATE;
static mix_view_t view;
static page_t page = PAGE_SETTINGS;
static section_t section;
static int volume_percent = -1;
static bool repaint = true, have_view, touch_down;
static int tx, ty;
static int nav_pressed=-1,drag_y=-1,drag_rest;
static uint32_t seen_terminal_exit;
static bool touch_test, test_dirty;
static uint32_t view_ms,term_ms,ui_ms;
#define TERM_FRAME_MS 16u
#define TERM_FAST_MS 100u
static bool term_recent,term_footer_dirty;
static uint32_t term_present_ms;
static int last_cursor_x=-1,last_cursor_y=-1,last_scroll_offset=-1;
static bool last_cursor_visible;
static uint32_t ui_clock_ms(void){return (uint32_t)(esp_timer_get_time()/1000);}
static uint32_t elapsed_us(int64_t start){return (uint32_t)(esp_timer_get_time()-start);}
static uint32_t render_frames,render_max_us,present_max_us;
static int modal;
static uint8_t device_page;
/* Material 3 basic dialog: 352dp surface, 28dp corners, 24dp padding,
 * headline-small/body-medium and trailing text actions with 48dp targets. */
#define MODAL_X 72
#define MODAL_Y 48
#define MODAL_W 880
#define MODAL_H 568
#define MODAL_PAD MIX_SPACE_6
#define MODAL_BUTTON_Y 436
#define MODAL_BUTTON_H MIX_TOUCH_MIN
#define MODAL_CANCEL_X 452
#define MODAL_CANCEL_W 200
#define MODAL_ACCEPT_X 672
#define MODAL_ACCEPT_W 220
#define MODAL_SCRIM_ALPHA 82 /* 32% black, never the primary/button fill */
static int modal_pressed=-1;
static int modal_touch_x,modal_touch_y;
static int modal_touch_kind;
static mix_action_t actions[8];
static unsigned action_read, action_write;
static char notice[96];
static bool notice_visible;
static uint32_t notice_at;
#define NOTICE_H 104
#define NOTICE_MS 5000u
/* Network sub-view state. The passphrase never leaves this buffer except as a
 * single NET_CONNECT action, and is wiped on the tick after that action is
 * taken, once the parent has had its chance to read it. */
static int net_view, net_scroll;
static bool net_reveal, net_pass_expire;
static char net_ssid[MIX_SSID_MAX + 1];
static char net_pass[64];
static uint8_t net_pass_len;
static mix_net_entry_t net_painted_list[MIX_NET_MAX];
static int net_painted_count = -1;
static bool net_painted_busy;
static char net_painted_message[96];
static bool network_content_changed(void) {
 const mix_net_entry_t *list=NULL;int count=mix_link_net_list(&list);
 const char *message=mix_link_net_message();
 return count!=net_painted_count||net_painted_busy!=mix_link_net_busy()||
        strcmp(net_painted_message,message?message:"")||
        (count>0&&memcmp(net_painted_list,list,(size_t)count*sizeof(*list)));
}
static void network_content_record(void) {
 const mix_net_entry_t *list=NULL;int count=mix_link_net_list(&list);
 const char *message=mix_link_net_message();
 net_painted_count=count;net_painted_busy=mix_link_net_busy();
 snprintf(net_painted_message,sizeof(net_painted_message),"%s",message?message:"");
 if(count>0)memcpy(net_painted_list,list,(size_t)count*sizeof(*list));
}

static const char *tr(const char *en, const char *zh) { return language ? zh : en; }
static int clamp(int a, int lo, int hi) { return a < lo ? lo : a > hi ? hi : a; }
static bool inside(int x,int y,int rx,int ry,int rw,int rh){return x>=rx&&x<rx+rw&&y>=ry&&y<ry+rh;}
static int ratio_width(float value,int width){if(!isfinite(value)||value<=0)return 0;if(value>=1)return width;return (int)(value*width);}
static const geometry_t *geom(void){return &geometries[geometry<GEOMETRY_COUNT?geometry:0];}
static int term_ox(void){return (W-geom()->cols*geom()->cw)/2;}
static int term_oy(void){return (CONTENT_H-geom()->rows*geom()->ch)/2;}

/* ---------- primitives ---------- */
static void rect(int x,int y,int w,int h,uint16_t c) {
 y+=draw_offset_y;
 int left=clamp(x,0,W),top=clamp(y,draw_clip_y0,draw_limit_y);
 int right=clamp(x+w,0,W),bottom=clamp(y+h,0,draw_limit_y);
 if(left>=right||top>=bottom)return;
 uint16_t *row=fb+(size_t)top*W+left;
 for(int i=0;i<right-left;i++)row[i]=c;
 /* Only generate one scanline; optimized memcpy fills the remaining rows. */
 for(int j=top+1;j<bottom;j++)memcpy(fb+(size_t)j*W+left,row,(size_t)(right-left)*2);
}
static void roundbox(int x,int y,int w,int h,int r,uint16_t c) {
 int top=y+draw_offset_y;
 if(w<=0||h<=0||top+h<=draw_clip_y0||top>=draw_limit_y)return;
 if(r<0)r=0;
 if(r*2>w)r=w/2;
 if(r*2>h)r=h/2;
 /* Disjoint spans: the old two large rectangles painted their overlap twice. */
 rect(x,y+r,w,h-2*r,c);
 for(int dy=0;dy<r;dy++) {
  int inset=0;
  while(inset<r&&(r-inset)*(r-inset)+(r-dy)*(r-dy)>r*r)inset++;
  rect(x+inset,y+dy,w-2*inset,1,c);
  rect(x+inset,y+h-1-dy,w-2*inset,1,c);
 }
}
/* Emergency font: independent 5x7 alphabet/digits, for a missing font
 * partition. Normal text and terminal cells use the TTF renderer. */
static const uint8_t fallback[][5] = {
 {0x7e,0x11,0x11,0x11,0x7e},{0x7f,0x49,0x49,0x49,0x36},{0x3e,0x41,0x41,0x41,0x22},
 {0x7f,0x41,0x41,0x22,0x1c},{0x7f,0x49,0x49,0x49,0x41},{0x7f,9,9,9,1},
 {0x3e,0x41,0x49,0x49,0x7a},{0x7f,8,8,8,0x7f},{0,0x41,0x7f,0x41,0},
 {0x20,0x40,0x41,0x3f,1},{0x7f,8,0x14,0x22,0x41},{0x7f,0x40,0x40,0x40,0x40},
 {0x7f,2,0x0c,2,0x7f},{0x7f,4,8,0x10,0x7f},{0x3e,0x41,0x41,0x41,0x3e},
 {0x7f,9,9,9,6},{0x3e,0x41,0x51,0x21,0x5e},{0x7f,9,0x19,0x29,0x46},
 {0x46,0x49,0x49,0x49,0x31},{1,1,0x7f,1,1},{0x3f,0x40,0x40,0x40,0x3f},
 {0x1f,0x20,0x40,0x20,0x1f},{0x3f,0x40,0x38,0x40,0x3f},{0x63,0x14,8,0x14,0x63},
 {7,8,0x70,8,7},{0x61,0x51,0x49,0x45,0x43},
 {0x3e,0x51,0x49,0x45,0x3e},{0,0x42,0x7f,0x40,0},{0x42,0x61,0x51,0x49,0x46},
 {0x21,0x41,0x45,0x4b,0x31},{0x18,0x14,0x12,0x7f,0x10},{0x27,0x45,0x45,0x45,0x39},
 {0x3c,0x4a,0x49,0x49,0x30},{1,0x71,9,5,3},{0x36,0x49,0x49,0x49,0x36},{6,0x49,0x49,0x29,0x1e}
};
static void fallback_char(int x,int y,int scale,uint32_t ch,uint16_t color) {
 if(ch==' ') return;
 if(ch>='a'&&ch<='z') ch-=32;
 int n=ch>='A'&&ch<='Z'?(int)ch-'A':ch>='0'&&ch<='9'?(int)ch-'0'+26:-1;
 if(n>=0) { for(int i=0;i<5;i++) for(int j=0;j<7;j++) if(fallback[n][i]&(1<<j)) rect(x+i*scale,y+j*scale,scale,scale,color); }
 else if(ch=='.') rect(x+2*scale,y+6*scale,scale,scale,color);
 else if(ch=='-'||ch=='_') rect(x,y+(ch=='-'?3:6)*scale,5*scale,scale,color);
 else if(ch==':') {rect(x+2*scale,y+2*scale,scale,scale,color);rect(x+2*scale,y+5*scale,scale,scale,color);}
 else if(ch=='%') {rect(x,y,scale,2*scale,color);rect(x+4*scale,y+5*scale,scale,2*scale,color);rect(x+2*scale,y+3*scale,scale,scale,color);}
 else {rect(x,y,5*scale,scale,color);rect(x,y,scale,7*scale,color);rect(x+4*scale,y,scale,7*scale,color);rect(x,y+6*scale,5*scale,scale,color);}
}
static bool text_visible(int y,int size) {
 int py=y+draw_offset_y,margin=size/3+4;
 return py+size+margin>draw_clip_y0&&py-margin<draw_limit_y;
}
static void text(int x,int y,int size,uint16_t color,const char *s) {
 if(!s)return;
 int py=y+draw_offset_y;
 /* Reject clipped text before invoking FreeType. */
 if(!text_visible(y,size))return;
 if(ttf_font_ready()) {
  if(draw_clip_y0==0)ttf_draw_text(fb,W,draw_limit_y,x,py,size,color,s);
  else ttf_draw_text_clipped(fb,W,H,draw_clip_y0,draw_limit_y,x,py,size,color,s);
  return;
 }
 int scale=size>=26?3:2;
 for(;*s;s++) { if(((uint8_t)*s&0xc0)==0x80) continue; fallback_char(x,y,scale,(uint8_t)*s,color);x+=6*scale; }
}
static int text_width(int size,const char *s) {
 if(!s)return 0;
 if(ttf_font_ready())return ttf_text_width(size,s);
 int scale=size>=26?3:2,n=0;
 for(const char *p=s;*p;p++) if(((uint8_t)*p&0xc0)!=0x80) n++;
 return n*6*scale;
}
static void text_mid(int cx,int y,int size,uint16_t color,const char *s){if(text_visible(y,size))text(cx-text_width(size,s)/2,y,size,color,s);}

/* ---------- interface icons ----------
 * An icon is a glyph in the Private Use Area of the same font partition MiSans
 * lives in. tools/build_font.py reads the ICON_* literals below straight out of
 * this file and merges exactly those glyphs in from Material Symbols, so the
 * set of icons the device can draw is defined here and nowhere else.
 *
 * The same caveat as any new character applies: the font partition is not
 * rewritten by an OTA, so an icon added here stays blank until the font is
 * flashed over USB.
 *
 * Icons are placed by their own ink box rather than by the text baseline. A
 * settings icon has to sit in the optical centre of its container, and the
 * font's line metrics describe a line of text, not a 70 px pictogram. */
#define ICON_APPEARANCE     "\ue40a"  /* palette */
#define ICON_NETWORK        "\ue63e"  /* wifi */
#define ICON_POWER          "\uea0b"  /* bolt */
#define ICON_DEVICE         "\ue322"  /* memory */
#define ICON_SYSTEM         "\ue88e"  /* info */
#define ICON_WIFI_UNKNOWN   "\uf067"  /* signal_wifi_statusbar_null */
#define ICON_WIFI_OFF       "\ue1da"  /* signal_wifi_off */
#define ICON_WIFI_0         "\uf0b0"  /* signal_wifi_0_bar */
#define ICON_WIFI_1         "\uebe4"  /* network_wifi_1_bar */
#define ICON_WIFI_2         "\uebd6"  /* network_wifi_2_bar */
#define ICON_WIFI_3         "\uebe1"  /* network_wifi_3_bar */
#define ICON_WIFI_4         "\ue1ba"  /* network_wifi */
#define ICON_BATT_0         "\uebdc"  /* battery_0_bar */
#define ICON_BATT_1         "\uf09c"  /* battery_1_bar */
#define ICON_BATT_2         "\uf09d"  /* battery_2_bar */
#define ICON_BATT_3         "\uf09e"  /* battery_3_bar */
#define ICON_BATT_4         "\uf09f"  /* battery_4_bar */
#define ICON_BATT_5         "\uf0a0"  /* battery_5_bar */
#define ICON_BATT_6         "\uf0a1"  /* battery_6_bar */
#define ICON_BATT_FULL      "\ue1a5"  /* battery_full */
#define ICON_BATT_CHARGING  "\ue1a3"  /* battery_charging_full */
#define ICON_BATT_ALERT     "\ue19c"  /* battery_alert */
#define ICON_BATT_UNKNOWN   "\ue1a6"  /* battery_unknown */

/* RGB565 alpha blend, the same one ttf_font.c uses: a glyph bitmap is an
 * antialiased coverage mask, so it needs a per-channel mix, not a threshold. */
static inline uint16_t blend565(uint16_t dst,uint16_t fg,uint8_t a) {
 if(a>=250)return fg;
 uint32_t dr=(dst>>11)&0x1F,dg=(dst>>5)&0x3F,db=dst&0x1F;
 uint32_t fr=(fg>>11)&0x1F,fgg=(fg>>5)&0x3F,fbb=fg&0x1F;
 uint32_t r=(dr*(255u-a)+fr*a+127u)/255u;
 uint32_t g=(dg*(255u-a)+fgg*a+127u)/255u;
 uint32_t b=(db*(255u-a)+fbb*a+127u)/255u;
 return (uint16_t)((r<<11)|(g<<5)|b);
}
/* Every ICON_* literal is one Private Use Area codepoint, which UTF-8 always
 * encodes in three bytes; ASCII is accepted so a caller can pass a plain
 * character while an icon is being chosen. */
static uint32_t icon_codepoint(const char *s) {
 const uint8_t *p=(const uint8_t*)s;
 if(!p||!p[0])return 0;
 if(p[0]<0x80)return p[0];
 if((p[0]&0xF0)==0xE0&&p[1]&&p[2])
  return ((uint32_t)(p[0]&0x0F)<<12)|((uint32_t)(p[1]&0x3F)<<6)|(uint32_t)(p[2]&0x3F);
 return 0;
}
/* Shared, ink-centred alpha compositing for live font glyphs and the official
 * bundled navigation glyphs. Both use identical RGB565 blending and clipping. */
static void icon_alpha(int cx,int cy,uint16_t color,const uint8_t *bitmap,int w,int h) {
 if(!bitmap||w<=0||h<=0)return;
 int x0=cx-w/2,y0=cy-h/2+draw_offset_y;
 for(int row=0;row<h;row++) {
  int fy=y0+row;
  if(fy<draw_clip_y0||fy>=draw_limit_y)continue;
  const uint8_t *src=bitmap+(size_t)row*w;
  uint16_t *dst=fb+(size_t)fy*W;
  for(int col=0;col<w;col++) {
   int fx=x0+col;
   if(fx<0||fx>=W)continue;
   uint8_t a=src[col];
   if(a)dst[fx]=blend565(dst[fx],color,a);
  }
 }
}
/* Draws `glyph` centred on (cx,cy). Silently draws nothing when the font
 * partition is missing, which is the same degradation the text path takes. */
static void icon(int cx,int cy,int size,uint16_t color,const char *glyph) {
 if(!ttf_font_ready())return;
 int py=cy+draw_offset_y;
 if(py+size/2<=draw_clip_y0||py-size/2>=draw_limit_y)return;
 uint32_t cp=icon_codepoint(glyph);
 ttf_glyph_t g;
 if(!cp||!ttf_font_glyph(cp,size,&g))return;
 icon_alpha(cx,cy,color,g.bitmap,g.w,g.h);
}

/* Fixed-size text is ellipsized at UTF-8 boundaries rather than shrunk into
 * unreadability. The width comes from the same renderer that draws the text. */
static const char *fit_text(int size,int width,const char *s,char *out,size_t cap) {
 if(text_width(size,s)<=width)return s;
 size_t n=strlen(s);if(n>cap-4)n=cap-4;
 while(n&&((uint8_t)s[n]&0xc0)==0x80)n--;
 memcpy(out,s,n);
 for(;;) {
  memcpy(out+n,"...",4);
  if(text_width(size,out)<=width||!n)return text_width(size,out)<=width?out:"";
  do {n--;} while(n&&((uint8_t)out[n]&0xc0)==0x80);
 }
}
static void text_fit(int x,int y,int width,int size,uint16_t color,const char *s) {
 if(!text_visible(y,size))return;
 char clipped[192];text(x,y,size,color,fit_text(size,width,s,clipped,sizeof(clipped)));
}
static void text_mid_fit(int cx,int y,int width,int size,uint16_t color,const char *s) {
 if(!text_visible(y,size))return;
 char clipped[192];text_mid(cx,y,size,color,fit_text(size,width,s,clipped,sizeof(clipped)));
}
#define UI_BUTTON_H MIX_TOUCH_MIN
typedef struct { int x,y,w,h; } button_region_t;
static button_region_t settings_buttons[24];
static unsigned settings_button_count;
static bool settings_feedback_active;
static void settings_feedback_clear(void);
/* A state layer changes colour, never bounds or label size. Only the contact
 * attached to the displayed model can press a control; slides stay cancelled. */
static bool control_pressed(int x,int y,int w,int h) {
 return page==PAGE_SETTINGS&&touch_down&&!touch_block_until_up&&!modal&&
  !view.maintenance_busy&&!view.ota_state&&settings_tap_active&&
  inside(tx,ty,x,y,w,h)&&inside(settings_tap_x,settings_tap_y,x,y,w,h);
}
static void button_style(int x,int y,int w,int h,int size,const char *en,const char *zh,bool active) {
 if(page==PAGE_SETTINGS&&y>=0&&y+h<=CONTENT_H&&settings_button_count<24)
  settings_buttons[settings_button_count++]=(button_region_t){x,y,w,h};
 uint16_t fill=active?P.accent:P.raised,ink=active?P.bg:P.text;
 if(control_pressed(x,y,w,h))fill=blend565(fill,ink,26); /* 10% pressed state */
 roundbox(x,y,w,h,14,fill);
 text_mid_fit(x+w/2,y+(h-size)/2,w-24,size,ink,tr(en,zh));
}
static void button(int x,int y,int w,const char *en,const char *zh,bool active) {
 /* A modal must not change the geometry or typography of its background page. */
 button_style(x,y,w,UI_BUTTON_H,MIX_TYPE_BODY_L,en,zh,active);
}
static void line(int x0,int y0,int x1,int y1,uint16_t c) {
 int dx=abs(x1-x0),sx=x0<x1?1:-1,dy=-abs(y1-y0),sy=y0<y1?1:-1,err=dx+dy;
 for(;;) {rect(x0,y0,2,2,c);if(x0==x1&&y0==y1)break;int e=2*err;if(e>=dy){err+=dy;x0+=sx;}if(e<=dx){err+=dx;y0+=sy;}}
}
static void present_rect(int x0,int y0,int x1,int y1) {
 x0=clamp(x0,0,W);x1=clamp(x1,0,W);y0=clamp(y0,0,H);y1=clamp(y1,0,H);
 if(y1<=y0||x1<=x0)return;
 int64_t began=esp_timer_get_time();
 esp_err_t e=mix_present_rect(x0,y0,x1,y1,fb);
 uint32_t spent=elapsed_us(began);
 if(spent>present_max_us)present_max_us=spent;
 if(e!=ESP_OK) {
  last_draw_error=e;repaint=true;
 } else if(x0==0&&x1==W&&y0==0&&y1==H) {
  first_frame_presented=true;last_draw_error=ESP_OK;
 }
}
static void present_batch(const mix_present_rect_t *regions,unsigned count) {
 if(!count)return;
 esp_err_t e=mix_present_rects(regions,count,fb);
 if(e!=ESP_OK){last_draw_error=e;repaint=true;}
}
static void present_deferred_batch(const mix_present_rect_t *regions,unsigned count) {
 if(!count)return;
 esp_err_t e=mix_present_rects_deferred(regions,count,fb);
 if(e!=ESP_OK){last_draw_error=e;repaint=true;}
}
static void present(int y0,int y1){present_rect(0,y0,W,y1);}
bool mix_ui_draw_healthy(void) {return fb&&first_frame_presented&&last_draw_error==ESP_OK;}
esp_err_t mix_ui_last_draw_error(void) {return last_draw_error;}

static void save_prefs(void) {
 nvs_handle_t h;
 if(nvs_open("mixui",NVS_READWRITE,&h)==ESP_OK) {
  esp_err_t e=nvs_set_u8(h,"theme",theme);
  if(e==ESP_OK)e=nvs_set_u8(h,"lang",language);
  if(e==ESP_OK)e=nvs_set_u8(h,"term",geometry);
  if(e==ESP_OK)e=nvs_commit(h);
  nvs_close(h);
  if(e!=ESP_OK)mix_ui_notice("Preferences not saved");
 } else mix_ui_notice("Preferences not saved");
}
static void load_prefs(void) {
 theme=language=0;geometry=1;
 nvs_handle_t h;
 if(nvs_open("mixui",NVS_READONLY,&h)==ESP_OK) {
  uint8_t stored;
  if(nvs_get_u8(h,"theme",&stored)==ESP_OK&&stored<MIX_THEME_COUNT)theme=stored;
  if(nvs_get_u8(h,"lang",&stored)==ESP_OK&&stored<=1)language=stored;
  if(nvs_get_u8(h,"term",&stored)==ESP_OK&&stored<GEOMETRY_COUNT)geometry=stored;
  nvs_close(h);
 }
}
static void queue_value(mix_action_kind_t kind,int value) {
 unsigned next=(action_write+1)%8;
 if(next==action_read){mix_ui_notice("Action queue full; retry");return;}
 actions[action_write]=(mix_action_t){.kind=kind,.value=value};action_write=next;
}
static void queue(mix_action_kind_t kind){queue_value(kind,0);}
static void go_section(section_t s) {
 if(s>=SEC_COUNT)return;
 device_page=0;touch_test=false;
 section=s;settings_view=SETTINGS_DETAIL;settings_tap_active=false;net_view=0;net_scroll=0;
 memset(net_pass,0,sizeof(net_pass));net_pass_len=0;net_reveal=false;
 repaint=true;
}
static void dashboard_open(void) {
 settings_view=SETTINGS_DASHBOARD;settings_tap_active=false;section=SEC_APPEARANCE;net_view=0;net_scroll=0;
 memset(net_pass,0,sizeof(net_pass));net_pass_len=0;net_reveal=false;
 repaint=true;
}
static void settings_menu_open(void) {
 settings_view=SETTINGS_MENU;settings_tap_active=false;section=SEC_APPEARANCE;net_view=0;net_scroll=0;
 memset(net_pass,0,sizeof(net_pass));net_pass_len=0;net_reveal=false;
 repaint=true;
}
static section_t settings_category(int index) {
 static const section_t map[8]={SEC_APPEARANCE,SEC_DISPLAY,SEC_INPUT,SEC_NETWORK,SEC_POWER,SEC_DEVICE,SEC_FAN,SEC_ABOUT};
 return index>=0&&index<8?map[index]:SEC_APPEARANCE;
}

/* ---------- status bar ---------- */
/* Battery and radio come from the icon font. The charge level picks one of the
 * eight discrete Material fill steps instead of the proportional bar this used
 * to draw: the gauge's own accuracy does not justify a continuous bar, and a
 * stepped icon matches the rest of the system's iconography. Colour still
 * carries the state that matters - unknown, low, charging. */
static void battery_icon(int cx,int cy,int size) {
 if(!view.soc_valid||!isfinite(view.soc)){icon(cx,cy,size,P.muted,ICON_BATT_UNKNOWN);return;}
 if(view.usb_valid&&isfinite(view.usb_v)&&view.usb_v>4.0f){icon(cx,cy,size,P.accent,ICON_BATT_CHARGING);return;}
 if(view.soc<15.0f){icon(cx,cy,size,P.warning,ICON_BATT_ALERT);return;}
 static const char *const steps[8]={ICON_BATT_0,ICON_BATT_1,ICON_BATT_2,ICON_BATT_3,
                                    ICON_BATT_4,ICON_BATT_5,ICON_BATT_6,ICON_BATT_FULL};
 icon(cx,cy,size,P.text,steps[clamp((int)view.soc*8/100,0,7)]);
}
/* `bars` is 0..4. Unknown means the host has not reported the radio at all,
 * which is a different statement from being disconnected, and the two use
 * different glyphs so neither is mistaken for the other. */
static void wifi_icon(int cx,int cy,int bars,bool unknown,bool connected,int size) {
 if(unknown){icon(cx,cy,size,P.muted,ICON_WIFI_UNKNOWN);return;}
 if(!connected){icon(cx,cy,size,P.muted,ICON_WIFI_OFF);return;}
 static const char *const steps[5]={ICON_WIFI_0,ICON_WIFI_1,ICON_WIFI_2,ICON_WIFI_3,ICON_WIFI_4};
 icon(cx,cy,size,P.text,steps[clamp(bars,0,4)]);
}
static void clock_string(char *out,size_t cap) {
 if(!view.host_time_s) {snprintf(out,cap,"--:--");return;}
 int64_t local=(int64_t)view.host_time_s+(int64_t)view.host_tz_offset_min*60;
 unsigned day_seconds=(unsigned)((local%86400+86400)%86400);
 snprintf(out,cap,"%02u:%02u",day_seconds/3600,(day_seconds/60)%60);
}
static void date_string(char *out,size_t cap) {
 if(!view.host_time_s) {snprintf(out,cap,"--/--/--");return;}
 /* Civil-date conversion keeps the firmware preview portable: newlib and the
  * Windows host harness expose different reentrant time APIs. */
 int64_t seconds=(int64_t)view.host_time_s+(int64_t)view.host_tz_offset_min*60;
 int64_t days=seconds/86400; if(seconds<0&&seconds%86400)days--;
 int64_t z=days+719468,era=(z>=0?z:z-146096)/146097;
 unsigned doe=(unsigned)(z-era*146097);
 unsigned yoe=(doe-doe/1460+doe/36524-doe/146096)/365;
 int year=(int)(yoe+era*400);
 unsigned doy=doe-(365*yoe+yoe/4-yoe/100);
 unsigned month_index=(5*doy+2)/153;
 unsigned day=doy-(153*month_index+2)/5+1;
 int month=(int)month_index+(month_index<10?3:-9);
 year+=(month<=2);
 snprintf(out,cap,"%04d-%02d-%02u",year,month,day);
}
static void speed_string(char *out,size_t cap) {
 if(!view.wifi_speed_valid||!isfinite(view.wifi_rx_bps)||view.wifi_rx_bps<0) {
  snprintf(out,cap,"--");return;
 }
 double rate=view.wifi_rx_bps;
 static const char *const units[]={"B/s","KB/s","MB/s","GB/s","TB/s"};
 int unit=0;
 while(rate>=999.5&&unit<4){rate/=1000.0;unit++;}
 if(rate>=999.5)snprintf(out,cap,"--");
 else snprintf(out,cap,rate>=9.95?"%.0f%s":"%.1f%s",rate,units[unit]);
}
static void status_bar(void) {
 char b[64];
 int saved_offset=draw_offset_y,saved_limit=draw_limit_y,saved_clip=draw_clip_y0;
 draw_offset_y=0;draw_limit_y=H;draw_clip_y0=0;
 rect(0,STATUS_Y,W,STATUS_H,P.card);
 /* A separate high-contrast boundary, not another near-background surface. */
 rect(0,STATUS_Y,W,3,P.muted);
 /* Three 120x120 physical-pixel touch targets (48dp at 400 PPI):
  * Back, Settings and direct display switching. */
 int cy=STATUS_Y+60;
 uint16_t back=(page==PAGE_TERMINAL||settings_view!=SETTINGS_DASHBOARD||modal)?P.text:P.muted;
 uint16_t nav=P.text;
 /* Back and Home use bundled Material Symbols Rounded coverage masks;
  * neither needs a font-partition update. */
 icon_alpha(60,cy,back,mix_nav_arrow_back_alpha,MIX_NAV_ARROW_BACK_WIDTH,MIX_NAV_ARROW_BACK_HEIGHT);
 icon_alpha(180,cy,nav,mix_nav_home_alpha,MIX_NAV_HOME_WIDTH,MIX_NAV_HOME_HEIGHT);
 icon_alpha(300,cy,nav,mix_nav_swap_horiz_alpha,MIX_NAV_SWAP_HORIZ_WIDTH,MIX_NAV_SWAP_HORIZ_HEIGHT);
 const char *title=page==PAGE_TERMINAL?tr("Maintenance shell","维护终端"):
                   settings_view==SETTINGS_DASHBOARD?tr("Overview","设备概览"):
                   tr("Settings","设置");
 text_fit(384,STATUS_Y+14,220,32,P.text,title);
 const esp_app_desc_t *built=esp_app_get_description();
 if(built) {
  snprintf(b,sizeof(b),"%02x%02x%02x%02x",built->app_elf_sha256[0],built->app_elf_sha256[1],
           built->app_elf_sha256[2],built->app_elf_sha256[3]);
  text(390,STATUS_Y+72,20,P.muted,b);
 }
 clock_string(b,sizeof(b));text_mid(700,STATUS_Y+16,35,view.host_time_s?P.text:P.muted,b);
 date_string(b,sizeof(b));text_mid_fit(700,STATUS_Y+75,184,28,P.muted,b);
 int bars=view.wifi_reported&&view.wifi_connected&&view.wifi_signal>=0?1+view.wifi_signal*3/100:0;
 wifi_icon(858,STATUS_Y+39,bars,!view.wifi_reported,view.wifi_connected,44);
 speed_string(b,sizeof(b));text_mid_fit(858,STATUS_Y+75,132,28,P.muted,b);
 battery_icon(974,STATUS_Y+39,44);
 if(view.soc_valid&&isfinite(view.soc))snprintf(b,sizeof(b),"%d%%",clamp((int)view.soc,0,100));
 else snprintf(b,sizeof(b),"--");
 text_mid_fit(974,STATUS_Y+75,84,28,P.muted,b);
 if(!view.linux_online)text(390,STATUS_Y+96,16,P.warning,tr("Offline","离线"));
 else if(page==PAGE_TERMINAL&&mix_terminal_scroll_offset()) {
  snprintf(b,sizeof(b),"-%d",mix_terminal_scroll_offset());text(390,STATUS_Y+96,16,P.warning,b);
 }
 draw_offset_y=saved_offset;draw_limit_y=saved_limit;draw_clip_y0=saved_clip;
}

#define SET_HEAD MIX_TYPE_TITLE_M
#define SET_BODY MIX_TYPE_BODY_L
#define SET_VALUE MIX_SP(20)
#define SET_SMALL MIX_SP(13)
static const char *const settings_names_en[SEC_COUNT]={"Theme","Display","Sound & keyboard","Network","Battery","Device status","Cooling fan","Version info"};
static const char *const settings_names_zh[SEC_COUNT]={"主题","屏幕","声音与键盘","网络","电池","设备状态","散热风扇","版本信息"};
static void metric(int x,int y,int width,const char *en,const char *zh,bool valid,float value,const char *unit) {
 char b[64];roundbox(x,y,width,168,24,P.card);
 text_fit(x+24,y+20,width-48,SET_SMALL,P.muted,tr(en,zh));
 if(valid&&isfinite(value))snprintf(b,sizeof(b),"%.2f %s",(double)value,unit);
 else snprintf(b,sizeof(b),"-- %s",unit);
 text_fit(x+24,y+88,width-48,SET_VALUE,valid?P.text:P.muted,b);
}

/* ---------- fixed settings pages ---------- */
#define SET_PAGE_X 32
#define SET_PAGE_W 960
#define SET_TITLE_Y 24
#define SET_TILE_X0 32
#define SET_TILE_W 464
#define SET_TILE_H 128
#define SET_TILE_GAP_X 32
#define SET_TILE_Y0 24
#define SET_TILE_GAP_Y 24
#define SET_ACTION_Y 480
#define SET_ACTION_W 300
#define SET_ACTION_GAP 24
#define SET_THEME_COLS 3
#define SET_THEME_W 296
#define SET_THEME_H 112
#define SET_THEME_GAP_X 20
#define SET_THEME_GAP_Y 14
#define SET_THEME_X0 32
#define SET_THEME_Y0 76
#define SET_NETWORK_ROWS 3
static int network_page_limit(int count) {
 return count>0?((count-1)/SET_NETWORK_ROWS)*SET_NETWORK_ROWS:0;
}
static void settings_title(const char *en,const char *zh) {
 text(SET_PAGE_X,SET_TITLE_Y,SET_HEAD,P.text,tr(en,zh));
}
static void settings_menu_tile(int index,const char *en,const char *zh,const char *glyph) {
 int col=index%2,row=index/2;
 int x=SET_TILE_X0+col*(SET_TILE_W+SET_TILE_GAP_X);
 int y=SET_TILE_Y0+row*(SET_TILE_H+SET_TILE_GAP_Y);
 roundbox(x,y,SET_TILE_W,SET_TILE_H,20,P.card);
 if(glyph)icon(x+48,y+SET_TILE_H/2,MIX_SP(18),P.accent,glyph);
 else icon_alpha(x+48,y+SET_TILE_H/2,P.accent,mix_fan_icon_alpha,MIX_FAN_ICON_W,MIX_FAN_ICON_H);
 text_fit(x+92,y+(SET_TILE_H-SET_BODY)/2,SET_TILE_W-112,SET_BODY,P.text,tr(en,zh));
}
static void settings_menu_draw(void) {
 static const char *glyphs[SEC_COUNT]={ICON_APPEARANCE,ICON_DEVICE,ICON_POWER,ICON_NETWORK,
                               ICON_BATT_FULL,ICON_DEVICE,NULL,ICON_SYSTEM};
 for(int i=0;i<SEC_COUNT;i++)settings_menu_tile(i,settings_names_en[i],settings_names_zh[i],glyphs[i]);
}
static void fixed_theme_draw(void) {
 settings_title("Theme","主题");
 static const char *en[MIX_THEME_COUNT]={"Graphite","Paper","Midnight","Ember","Ocean","Lavender","Rose","Amber","Teal","Indigo","Coral","Lime"};
 static const char *zh[MIX_THEME_COUNT]={"石墨薄荷","纸白森林","午夜蓝","暖琥珀","海洋蓝","薰衣草","玫瑰红","琥珀金","深青绿","靛青","珊瑚橙","青柠绿"};
 for(int i=0;i<MIX_THEME_COUNT;i++) {
  int col=i%SET_THEME_COLS,row=i/SET_THEME_COLS;
  int x=SET_THEME_X0+col*(SET_THEME_W+SET_THEME_GAP_X);
  int y=SET_THEME_Y0+row*(SET_THEME_H+SET_THEME_GAP_Y);
  bool active=theme==i;
  roundbox(x,y,SET_THEME_W,SET_THEME_H,16,active?P.accent:P.card);
  roundbox(x+20,y+24,64,64,32,active?P.bg:P.raised);
  roundbox(x+32,y+36,40,40,20,palettes[i].accent);
  text_fit(x+108,y+36,SET_THEME_W-124,SET_BODY,active?P.bg:P.text,tr(en[i],zh[i]));
 }
}
static void fixed_display_draw(void) {
 char b[64];settings_title("Display","屏幕");
 roundbox(SET_PAGE_X,76,SET_PAGE_W,224,24,P.card);
 snprintf(b,sizeof(b),"%s  %d%%",tr("Brightness","亮度"),view.brightness*10);
 text(64,106,SET_BODY,P.text,b);
 button(64,174,300,"Dimmer","调暗",false);button(388,174,300,"Brighter","调亮",false);
 roundbox(SET_PAGE_X,310,SET_PAGE_W,200,24,P.card);
 text(64,322,SET_BODY,P.text,tr("Interface language","界面语言"));
 button(64,382,300,"English","English",!language);
 button(388,382,300,"中文","中文",language);
}
static void fixed_input_draw(void) {
 char b[64];settings_title("Sound & keyboard","声音与键盘");
 roundbox(SET_PAGE_X,76,SET_PAGE_W,216,24,P.card);
 if(volume_percent>=0)snprintf(b,sizeof(b),"%s  %d%%",tr("Volume","音量"),volume_percent);
 else snprintf(b,sizeof(b),"%s  --",tr("Volume","音量"));
 text(64,106,SET_BODY,P.text,b);
 button(64,164,300,"Quieter","调小",false);button(388,164,300,"Louder","调大",false);
 text(64,308,SET_BODY,P.text,tr("Keyboard backlight","键盘背光"));
 button(64,368,624,"Adjust","调节",false);
 text(724,408,SET_SMALL,P.muted,tr("Terminal size","终端字号"));
 button(64,510,300,"Compact 80x27","紧凑 80x27",geometry==0);
 button(388,510,300,"Large 64x20","大字 64x20",geometry==1);
}
static void fixed_network_draw(void) {
 const char *state=!view.linux_online?tr("Linux offline","Linux 离线"):
  !view.wifi_reported?tr("Wi-Fi unknown","无线状态未知"):
  view.wifi_connected?view.wifi_ssid:tr("Not connected","未连接");
 settings_title("Network","网络");
 roundbox(SET_PAGE_X,76,SET_PAGE_W,132,24,P.card);
 text_fit(64,106,620,SET_BODY,view.wifi_connected?P.accent:P.text,state);
 text_fit(64,162,620,SET_SMALL,P.muted,view.host_ip[0]?view.host_ip:"IP --");
 button(716,88,240,"Scan","扫描",mix_link_net_busy());
 const mix_net_entry_t *list=NULL;int count=mix_link_net_list(&list);
 net_scroll=clamp(net_scroll,0,network_page_limit(count));
 int rows=count-net_scroll;if(rows>SET_NETWORK_ROWS)rows=SET_NETWORK_ROWS;if(rows<0)rows=0;
 for(int i=0;i<rows;i++) {
  int y=212+i*84;bool current=view.wifi_connected&&!strcmp(list[net_scroll+i].ssid,view.wifi_ssid);
  roundbox(SET_PAGE_X,y,SET_PAGE_W,68,16,current?P.raised:P.card);
  text_fit(64,y+16,600,SET_BODY,P.text,list[net_scroll+i].ssid);
  text(760,y+20,SET_SMALL,P.muted,list[net_scroll+i].secured?tr("Secured","加密"):tr("Open","开放"));
 }
 if(!count)text(64,238,SET_BODY,P.muted,tr("No networks found","尚无扫描结果"));
 const char *message=mix_link_net_message();
 if(message&&message[0])text_fit(64,450,880,SET_SMALL,P.muted,message);
 button(64,486,300,"Previous","上一页",false);button(388,486,300,"Next","下一页",false);
}
static void fixed_network_connect_draw(void) {
 settings_title("Connect","连接网络");
 roundbox(SET_PAGE_X,76,SET_PAGE_W,148,24,P.card);
 text(64,106,SET_SMALL,P.muted,tr("Network","网络"));text_fit(64,148,880,SET_VALUE,P.text,net_ssid);
 roundbox(SET_PAGE_X,248,SET_PAGE_W,180,24,P.card);
 text(64,278,SET_HEAD,P.muted,tr("Passphrase","密码"));
 if(net_pass_len&&net_reveal) {
  const char *visible=net_pass;
  while(*visible&&text_width(SET_BODY,visible)>704)visible++;
  text(64,338,SET_BODY,P.text,visible);
 } else text_fit(64,338,704,SET_BODY,P.text,net_pass_len?"••••••":tr("Type on keyboard","用键盘输入"));
 button(800,300,160,net_reveal?"Hide":"Show",net_reveal?"隐藏":"显示",net_reveal);
 button(64,434,300,"Connect","连接",false);button(388,434,300,"Forget","忘记网络",false);
 const char *message=mix_link_net_message();
 if(message&&message[0])text_fit(64,574,880,SET_SMALL,P.warning,message);
}
static void fixed_power_draw(void) {
 settings_title("Power","电源");
 metric(SET_PAGE_X,76,300,"Battery voltage","电池电压",view.battery_valid,view.battery_v,"V");
 metric(356,76,300,"USB voltage","USB 电压",view.usb_valid,view.usb_v,"V");
 metric(680,76,312,"Battery current","电池电流",view.battery_valid,view.battery_a,"A");
 metric(SET_PAGE_X,268,300,"USB current","USB 电流",view.usb_valid,view.usb_a,"A");
 metric(356,268,300,"Battery power","电池功率",view.battery_valid,view.battery_v*view.battery_a,"W");
 metric(680,268,312,"USB power","USB 功率",view.usb_valid,view.usb_v*view.usb_a,"W");
 text_fit(32,456,960,SET_SMALL,view.calibration_verified?P.accent:P.warning,
          view.calibration_verified?tr("Battery capacity calibrated (auto-learning)","电池容量已校准（支持库仑自学习）")
                                   :tr("Battery capacity not calibrated","电池容量未校准"));
 char b[128];
 if(view.calibration_verified&&isfinite(view.capacity_mah)&&view.capacity_mah>0)
  snprintf(b,sizeof(b),"%s %.0f mAh",tr("Capacity","电池容量"),(double)view.capacity_mah);
 else snprintf(b,sizeof(b),"%s",tr("Capacity: unavailable","容量：暂无估算"));
 text_fit(32,504,960,SET_SMALL,P.text,b);
 bool usb_pwr=view.usb_valid&&isfinite(view.usb_v)&&view.usb_v>4.0f;
 if(view.calibration_verified&&isfinite(view.runtime_hours)&&view.runtime_hours>0) {
  if(usb_pwr)snprintf(b,sizeof(b),tr("USB power · Est. battery runtime %.1f h","USB 供电中 · 当前功耗预计续航 %.1f h"),(double)view.runtime_hours);
  else snprintf(b,sizeof(b),"%s %.1f h",tr("Runtime","续航估算"),(double)view.runtime_hours);
 } else if(usb_pwr) {
  snprintf(b,sizeof(b),"%s",tr("USB external power connected","USB 外部供电中"));
 } else {
  snprintf(b,sizeof(b),"%s",tr("Runtime: unavailable","续航：暂无估算"));
 }
 text_fit(32,552,960,SET_SMALL,P.muted,b);
}
/* All device content is fixed inside y=216..504; tabs and actions retain
 * 120px targets. No hidden old scroll coordinates participate in hit tests. */
#define DEVICE_TAB_Y 76
#define DEVICE_ACTION_Y 516
static void fixed_device_draw(void) {
 char b[128];settings_title(settings_names_en[SEC_DEVICE],settings_names_zh[SEC_DEVICE]);
 button(32,DEVICE_TAB_Y,300,"Hardware","硬件",device_page==0);
 button(356,DEVICE_TAB_Y,300,"Sensors","传感器",device_page==1);
 button(680,DEVICE_TAB_Y,312,"Runtime & maint.","运行与维护",device_page==2);
 if(device_page==1) {
  for(int i=0;i<16;i++) {
   bool checked=(view.sensors_checked&(1u<<i))!=0,present=(view.sensors_present&(1u<<i))!=0;
   snprintf(b,sizeof(b),"%02d  %s",i,tr(checked?(present?"Present":"Absent"):"Unknown",
                                    checked?(present?"在位":"未连接"):"未知"));
   text_fit(64+(i%2)*480,216+(i/2)*36,432,SET_SMALL,checked&&present?P.text:P.muted,b);
  }
  text_fit(64,548,880,SET_SMALL,P.muted,tr("16 probe slots; unchecked is unknown","共 16 个检测位；未检测显示为未知"));
  return;
 }
 if(device_page==0) {
  text(64,216,SET_BODY,P.text,tr(view.keyboard_online?"Keyboard connected":"Keyboard offline",view.keyboard_online?"键盘已连接":"键盘离线"));
  snprintf(b,sizeof(b),"%s",view.linux_online?tr("Linux online","Linux 在线"):tr("Linux offline","Linux 离线"));
  text_fit(544,216,432,SET_BODY,view.linux_online?P.accent:P.muted,b);
  snprintf(b,sizeof(b),"PSRAM %.2f MiB",view.free_psram/1048576.0);text(64,268,SET_SMALL,P.muted,b);
  snprintf(b,sizeof(b),"%s %lu",tr("Resyncs","重新同步"),(unsigned long)view.keyboard_overflows);
  text_fit(544,268,432,SET_SMALL,P.muted,b);
  text_fit(64,316,432,SET_BODY,P.text,tr(view.headphone_valid?(view.headphone_inserted?"Headphones connected":"Headphones disconnected"):"Headphones unknown",view.headphone_valid?(view.headphone_inserted?"耳机已连接":"耳机未连接"):"耳机状态未知"));
  if(view.linux_online&&isfinite(view.linux_cpu))snprintf(b,sizeof(b),"Linux CPU %.0f%%",(double)view.linux_cpu);
  else snprintf(b,sizeof(b),"Linux CPU --");
  text_fit(544,316,432,SET_SMALL,P.muted,b);
  for(int i=0;i<2;i++) {
   int x=64+i*480;float f=i?view.mic_r:view.mic_l;
   text(x,368,SET_SMALL,P.muted,i?"R":"L");rect(x+48,380,360,16,P.raised);
   if(view.audio_ready&&isfinite(f))rect(x+48,380,ratio_width(f,360),16,P.accent);
  }
  text_fit(64,412,432,SET_SMALL,P.muted,tr(view.audio_ready?"Microphones ready":"Audio unavailable",view.audio_ready?"麦克风已就绪":"音频不可用"));
  if(view.linux_online&&isfinite(view.linux_temp))snprintf(b,sizeof(b),"Linux %.1f C",(double)view.linux_temp);
  else snprintf(b,sizeof(b),"Linux -- C");
  text_fit(544,412,432,SET_SMALL,P.muted,b);
  if(touch_test) {
   snprintf(b,sizeof(b),"X %d   Y %d   %s",tx,ty,touch_down?"DOWN":"UP");
   text_fit(64,460,432,SET_SMALL,P.accent,b);
  }
  if(view.linux_online)snprintf(b,sizeof(b),"RAM %u/%u MiB",(unsigned)(view.linux_mem_used_kib/1024),(unsigned)(view.linux_mem_total_kib/1024));
  else snprintf(b,sizeof(b),"RAM --");
  text_fit(544,460,432,SET_SMALL,P.muted,b);
  button(64,DEVICE_ACTION_Y,300,touch_test?"Stop":"Touch test",touch_test?"结束":"触摸测试",touch_test);
  button(388,DEVICE_ACTION_Y,360,"Unstick keys","解除按键卡住",false);
  return;
 }
 if(view.linux_online&&isfinite(view.linux_cpu))snprintf(b,sizeof(b),"Linux CPU %.0f%%",(double)view.linux_cpu);
 else snprintf(b,sizeof(b),"%s",tr(view.linux_online?"Linux CPU --":"Linux offline",view.linux_online?"Linux CPU --":"Linux 离线"));
 text(64,216,SET_BODY,P.text,b);
 if(view.linux_online&&isfinite(view.linux_temp))snprintf(b,sizeof(b),"%.1f C",(double)view.linux_temp);
 else snprintf(b,sizeof(b),"-- C");
 text(720,216,SET_BODY,P.muted,b);
 if(view.linux_online)snprintf(b,sizeof(b),"RAM %u / %u MiB",(unsigned)(view.linux_mem_used_kib/1024),(unsigned)(view.linux_mem_total_kib/1024));
 else snprintf(b,sizeof(b),"RAM --");
 text(64,268,SET_SMALL,P.text,b);
 snprintf(b,sizeof(b),"IP %s",view.linux_online&&view.host_ip[0]?view.host_ip:"--");text_fit(64,316,912,SET_SMALL,P.muted,b);
 if(view.linux_online)snprintf(b,sizeof(b),"%s %lu s",tr("Uptime","运行时间"),(unsigned long)view.linux_uptime_s);
 else snprintf(b,sizeof(b),"%s --",tr("Uptime","运行时间"));
 text_fit(64,364,912,SET_SMALL,P.muted,b);
 if(view.ota_state==1)snprintf(b,sizeof(b),"%s %d%%",tr("Firmware receiving","正在接收固件"),clamp(view.ota_percent,0,100));
 else snprintf(b,sizeof(b),"%s",tr(view.ota_state==2?"Verified; restarting":view.firmware_on_trial?"Trial firmware":"USB A/B firmware update",
                                    view.ota_state==2?"已校验，正在重启":view.firmware_on_trial?"固件试运行中":"USB A/B 固件升级"));
 text_fit(64,412,912,SET_SMALL,view.firmware_on_trial?P.warning:P.muted,b);
 snprintf(b,sizeof(b),"%s %d%%",tr(view.job_running?"USB diagnostic test running":"USB diagnostics & SHA-256 test",view.job_running?"USB 诊断任务运行中":"USB 通信诊断与任务测试"),clamp(view.job_percent,0,100));
 text_fit(64,460,912,SET_SMALL,P.muted,b);
 button(64,DEVICE_ACTION_Y,424,view.job_running?"Cancel test":"Link task test",view.job_running?"取消测试":"通信任务测试",false);
 button(512,DEVICE_ACTION_Y,448,"Shell terminal","维护终端",false);
}
#define FAN_CARD_X0 32
#define FAN_CARD_Y0 220
#define FAN_CARD_W 468
#define FAN_CARD_H 184
#define FAN_CARD_GAP_X 24
#define FAN_CARD_GAP_Y 20
static const char *fan_mode_short_label(int mode) {
 static const char *const en[4]={"Silent","Std","Turbo","Max"};
 static const char *const zh[4]={"静音","标准","狂暴","极限"};
 if(mode<0||mode>=4)return "--";
 return tr(en[mode],zh[mode]);
}
static void fixed_fan_draw(void) {
 char b[128];
 settings_title(settings_names_en[SEC_FAN],settings_names_zh[SEC_FAN]);
 /* Live fan telemetry summary card */
 roundbox(SET_PAGE_X,76,SET_PAGE_W,124,24,P.card);
 if(!view.linux_online) {
  text_fit(64,96,530,SET_BODY,P.muted,tr("Linux offline","Linux 离线"));
 } else {
  char rpm_s[24],pwm_s[24];
  if(view.linux_fan_rpm>=0)snprintf(rpm_s,sizeof(rpm_s),"%ld RPM",(long)view.linux_fan_rpm);
  else snprintf(rpm_s,sizeof(rpm_s),"-- RPM");
  if(view.linux_fan_pwm>=0)snprintf(pwm_s,sizeof(pwm_s),"%d%% PWM",(view.linux_fan_pwm*100+127)/255);
  else if(view.linux_fan_rpm==0)snprintf(pwm_s,sizeof(pwm_s),"0%% PWM");
  else snprintf(pwm_s,sizeof(pwm_s),"-- PWM");
  snprintf(b,sizeof(b),"%s  ·  %s",rpm_s,pwm_s);
  text_fit(64,96,530,SET_BODY,P.text,b);
 }
 if(view.linux_online&&isfinite(view.linux_temp))
  snprintf(b,sizeof(b),"%s %.1f °C",tr("SoC","核心温度"),(double)view.linux_temp);
 else snprintf(b,sizeof(b),"%s -- °C",tr("SoC","核心温度"));
 text_fit(612,96,356,SET_BODY,view.linux_online&&isfinite(view.linux_temp)&&view.linux_temp>=67.5f?P.warning:P.accent,b);
 snprintf(b,sizeof(b),"%s: %s",tr("Active strategy","当前调速策略"),
          view.linux_online&&view.linux_fan_mode>=0?fan_mode_short_label(view.linux_fan_mode):tr("Unknown","未知"));
 text_fit(64,152,896,SET_SMALL,P.muted,b);

 /* Gaming-laptop-style 4-mode cooling selector */
 static const char *const title_en[4]={"Silent","Balanced","Turbo","Max"};
 static const char *const title_zh[4]={"静音模式","标准模式","狂暴模式","极限模式"};
 static const char *const tag_en[4]={"Quiet","Auto","Fast","100%"};
 static const char *const tag_zh[4]={"低噪","均衡","高频","满速"};
 static const char *const desc_en[4]={
  "Low noise, passive below 58 C",
  "Default thermal & noise balance",
  "Early cooling for heavy load",
  "Locked at maximum airflow"
 };
 static const char *const desc_zh[4]={
  "低噪优先，低温自动停转",
  "默认均衡，温控与噪音平衡",
  "提前起转，高负载强力降温",
  "始终满速运转，极限散热"
 };
 static const char *const curve_en[4]={
  "58 C start · 80 C protection",
  "50 C start · 75 C full speed",
  "41% base · 68 C full speed",
  "100% PWM · ~10600 RPM"
 };
 static const char *const curve_zh[4]={
  "58°C 轻柔起转 · 80°C 保护",
  "50°C 起转 · 75°C 满速",
  "41% 常转基线 · 68°C 满速",
  "100% PWM · 约 10600 RPM"
 };
 for(int i=0;i<4;i++) {
  int col=i%2,row=i/2;
  int x=FAN_CARD_X0+col*(FAN_CARD_W+FAN_CARD_GAP_X);
  int y=FAN_CARD_Y0+row*(FAN_CARD_H+FAN_CARD_GAP_Y);
  if(settings_button_count<24)
   settings_buttons[settings_button_count++]=(button_region_t){x,y,FAN_CARD_W,FAN_CARD_H};
  bool active=view.linux_online&&view.linux_fan_mode==i;
  uint16_t fill=active?P.accent:P.card;
  uint16_t ink=active?P.bg:P.text;
  uint16_t sub_ink=active?blend565(P.accent,P.bg,205):P.muted;
  if(control_pressed(x,y,FAN_CARD_W,FAN_CARD_H))fill=blend565(fill,ink,26);
  roundbox(x,y,FAN_CARD_W,FAN_CARD_H,20,fill);
  text_fit(x+28,y+24,300,SET_BODY,ink,tr(title_en[i],title_zh[i]));
  uint16_t pill_bg=active?P.bg:P.raised;
  uint16_t pill_fg=active?P.accent:P.muted;
  roundbox(x+FAN_CARD_W-120,y+22,96,36,18,pill_bg);
  text_mid_fit(x+FAN_CARD_W-72,y+29,84,20,pill_fg,active?tr("Active","当前"):tr(tag_en[i],tag_zh[i]));
  text_fit(x+28,y+80,FAN_CARD_W-56,SET_SMALL,ink,tr(desc_en[i],desc_zh[i]));
  text_fit(x+28,y+128,FAN_CARD_W-56,20,sub_ink,tr(curve_en[i],curve_zh[i]));
 }
}
static void fixed_about_draw(void) {
 char b[96];settings_title(settings_names_en[SEC_ABOUT],settings_names_zh[SEC_ABOUT]);
 roundbox(SET_PAGE_X,76,SET_PAGE_W,190,24,P.card);
 text(64,106,SET_VALUE,P.text,MIX_PRODUCT_NAME " " MIX_VERSION);
 text(64,180,SET_BODY,P.muted,"ESP32-S3 / RGB565");
 const esp_app_desc_t *built=esp_app_get_description();
 if(built) {
  snprintf(b,sizeof(b),"%s %s",built->date,built->time);
  text(64,302,SET_BODY,P.text,b);
  snprintf(b,sizeof(b),"ELF %02x%02x%02x%02x",built->app_elf_sha256[0],built->app_elf_sha256[1],
           built->app_elf_sha256[2],built->app_elf_sha256[3]);
  text(64,378,SET_BODY,P.muted,b);
 }
 text(64,474,SET_BODY,P.text,tr(view.firmware_on_trial?"Trial firmware":"Validated firmware",
                             view.firmware_on_trial?"固件试运行中":"已验证固件"));
}
/* 1:1 physical-scale cooling fan geometry for TypixDeck 3.2" 1024x768 LCD:
 *   Active area: 64.512 x 48.384 mm (0.063 mm/px = 15.873 px/mm, ~403 PPI).
 *   Rear-mounted 30.0 x 30.0 mm Delta AFB0305HA fan (shifted +40 px right to
 *   align cleanly with the physical rear fan and balance the PWM strip):
 *   frame x=[152..628] (476 px wide), y=[-110..366] (476 px tall).
 *   Uses smooth 32-step raised-cosine luminance breathing suited to the
 *   26 MHz (~28 Hz) RGB565 scanout rather than discrete frame rotation. */
#define DASH_FAN_FRAME_X 152
#define DASH_FAN_FRAME_Y (-110)
#define DASH_FAN_FRAME_SIZE 476
#define DASH_FAN_CX 390
#define DASH_FAN_CY 128
#define DASH_FAN_WELL_R 217
#define DASH_FAN_HUB_R MIX_FAN_ANIM_HUB_R
#define DASH_FAN_HOLE_OFF 190
#define DASH_FAN_DIRTY_X0 (DASH_FAN_CX - MIX_FAN_ANIM_RADIUS)
#define DASH_FAN_DIRTY_X1 (DASH_FAN_CX + MIX_FAN_ANIM_RADIUS)
#define DASH_FAN_DIRTY_Y0 0
#define DASH_FAN_DIRTY_Y1 MIX_FAN_ANIM_H
#define DASH_FAN_BREATH_STEPS 32u
#define DASH_MORE_X 860
#define DASH_MORE_Y 513
#define DASH_MORE_W 148
#define DASH_MORE_H 119
static const uint8_t fan_breath_lut[DASH_FAN_BREATH_STEPS] = {
 0, 2, 10, 22, 37, 57, 79, 103, 128, 152, 176, 198, 218, 233, 245, 253,
 255, 253, 245, 233, 218, 198, 176, 152, 128, 103, 79, 57, 37, 22, 10, 2
};
static bool fan_is_active(void) {
 return view.linux_online&&(view.linux_fan_rpm>0||(view.linux_fan_rpm<0&&view.linux_fan_pwm>0));
}
static uint32_t fan_step_ms(void) {
 if(!view.linux_online)return 0;
 if(view.linux_fan_rpm>0) {
  if(view.linux_fan_rpm>=8000)return 70u;  /* ~2.2s smooth energetic pulse (Turbo/Max) */
  if(view.linux_fan_rpm>=4500)return 100u; /* ~3.2s steady pulse (Balanced) */
  return 130u;                             /* ~4.2s calm gentle pulse (Silent) */
 }
 if(view.linux_fan_rpm<0&&view.linux_fan_pwm>0) {
  if(view.linux_fan_pwm>=210)return 70u;
  if(view.linux_fan_pwm>=110)return 100u;
  return 130u;
 }
 return 0; /* Stopped or offline: static impeller, zero panel bus traffic */
}
static void aa_disc(int cx,int cy,int r,uint16_t c) {
 int py0=clamp(cy+draw_offset_y-r-1,draw_clip_y0,draw_limit_y);
 int py1=clamp(cy+draw_offset_y+r+2,draw_clip_y0,draw_limit_y);
 int px0=clamp(cx-r-1,0,W),px1=clamp(cx+r+2,0,W);
 float rf=(float)r;
 for(int fy=py0;fy<py1;fy++) {
  int dy=fy-(cy+draw_offset_y);
  uint16_t *row=fb+(size_t)fy*W;
  for(int fx=px0;fx<px1;fx++) {
   int dx=fx-cx;
   int d2=dx*dx+dy*dy;
   if(d2<=(r-1)*(r-1)){row[fx]=c;continue;}
   if(d2>=(r+1)*(r+1))continue;
   float cov=rf+0.5f-sqrtf((float)d2);
   if(cov<=0.0f)continue;
   if(cov>=1.0f)row[fx]=c;
   else row[fx]=blend565(row[fx],c,(uint8_t)(cov*255.0f+0.5f));
  }
 }
}
static void aa_ring(int cx,int cy,int r_in,int r_out,uint16_t c) {
 int py0=clamp(cy+draw_offset_y-r_out-1,draw_clip_y0,draw_limit_y);
 int py1=clamp(cy+draw_offset_y+r_out+2,draw_clip_y0,draw_limit_y);
 int px0=clamp(cx-r_out-1,0,W),px1=clamp(cx+r_out+2,0,W);
 int min2=(r_in-1)*(r_in-1),max2=(r_out+1)*(r_out+1);
 float fin=(float)r_in,fout=(float)r_out;
 for(int fy=py0;fy<py1;fy++) {
  int dy=fy-(cy+draw_offset_y);
  uint16_t *row=fb+(size_t)fy*W;
  for(int fx=px0;fx<px1;fx++) {
   int dx=fx-cx;
   int d2=dx*dx+dy*dy;
   if(d2<min2||d2>max2)continue;
   float d=sqrtf((float)d2);
   float a_out=fout+0.5f-d,a_in=d-(fin-0.5f);
   float cov=a_out<a_in?a_out:a_in;
   if(cov<=0.0f)continue;
   if(cov>=1.0f)row[fx]=c;
   else row[fx]=blend565(row[fx],c,(uint8_t)(cov*255.0f+0.5f));
  }
 }
}
static void progress_bar(int x,int y,int w,int h,float ratio,uint16_t fill) {
 int r=h/2;
 roundbox(x,y,w,h,r,P.raised);
 int fw=ratio_width(ratio,w);
 if(fw>0) {
  if(fw<h)fw=h;
  if(fw>w)fw=w;
  roundbox(x,y,fw,h,r,fill);
 }
}
static void vertical_progress_bar(int x,int y,int w,int h,float ratio,uint16_t fill) {
 int r=w/2;
 roundbox(x,y,w,h,r,P.raised);
 int fh=ratio_width(ratio,h);
 if(fh>0) {
  if(fh<w)fh=w;
  if(fh>h)fh=h;
  roundbox(x,y+h-fh,w,fh,r,fill);
 }
}
static void uptime_short_string(char *out,size_t cap) {
 if(!view.linux_online){snprintf(out,cap,"--");return;}
 uint32_t mins=view.linux_uptime_s/60u;
 if(mins>=1440u)snprintf(out,cap,"%lud %luh",(unsigned long)(mins/1440u),(unsigned long)((mins%1440u)/60u));
 else if(mins>=60u)snprintf(out,cap,"%luh %lum",(unsigned long)(mins/60u),(unsigned long)(mins%60u));
 else snprintf(out,cap,"%lum",(unsigned long)mins);
}
static uint8_t fan_breath_level(bool active) {
 return active?fan_breath_lut[fan_breath_step%DASH_FAN_BREATH_STEPS]:0u;
}
static uint16_t dashboard_fan_well_bg(bool active) {
 if(!active)return P.raised;
 uint8_t b=fan_breath_level(true);
 return blend565(P.card,P.accent,(uint8_t)(12u+(b*26u)/255u));
}
static void dashboard_fan_rotor_draw(void) {
 bool active=fan_is_active();
 uint8_t b=fan_breath_level(active);
 uint16_t well=dashboard_fan_well_bg(active);
 uint16_t blade_lo=blend565(P.card,P.accent,92);
 uint16_t blade=active?blend565(blade_lo,P.accent,b):blend565(P.raised,P.muted,145);
 uint16_t lut[16];
 lut[0]=well;
 for(unsigned i=1;i<16;i++)lut[i]=blend565(well,blade,(uint8_t)(i*17u));
 const uint8_t *src=mix_fan_impeller_mask;
 int x0=DASH_FAN_CX-MIX_FAN_ANIM_RADIUS;
 int min2=(DASH_FAN_HUB_R-1)*(DASH_FAN_HUB_R-1);
 int max2=(MIX_FAN_ANIM_RADIUS+1)*(MIX_FAN_ANIM_RADIUS+1);
 for(int row=0;row<MIX_FAN_ANIM_H;row++) {
  int fy=row;
  if(fy<draw_clip_y0||fy>=draw_limit_y)continue;
  int dy=fy-DASH_FAN_CY;
  int dy2=dy*dy;
  uint16_t *dst=fb+(size_t)fy*W+x0;
  const uint8_t *srow=src+(size_t)row*MIX_FAN_ANIM_STRIDE;
  for(int col=0;col<MIX_FAN_ANIM_W;col+=2) {
   uint8_t packed=srow[col>>1];
   int dx0=col-MIX_FAN_ANIM_RADIUS;
   int d2_0=dx0*dx0+dy2;
   if(d2_0>min2&&d2_0<=max2)dst[col]=lut[packed>>4];
   int dx1=dx0+1;
   int d2_1=dx1*dx1+dy2;
   if(d2_1>min2&&d2_1<=max2)dst[col+1]=lut[packed&0x0Fu];
  }
 }
 /* Restore hub rim AA with synchronized breathing highlight without touching interior hub text. */
 aa_ring(DASH_FAN_CX,DASH_FAN_CY,DASH_FAN_HUB_R-3,DASH_FAN_HUB_R-1,P.card);
 uint16_t rim_lo=blend565(P.raised,P.accent,108);
 aa_ring(DASH_FAN_CX,DASH_FAN_CY,DASH_FAN_HUB_R-2,DASH_FAN_HUB_R+1,
         active?blend565(rim_lo,P.accent,b):blend565(P.raised,P.muted,96));
}
static void dashboard_draw(void) {
 char b[80];
 bool active=fan_is_active();

 /* ===== Upper Zone (y = 0..366): Horizontal waterfall around 1:1 30x30mm fan ===== */

 /* 1. Far-left vertical PWM duty strip + active mode badge (18..138, w=120) */
 roundbox(18,16,120,350,24,P.card);
 text_mid_fit(78,32,88,20,P.muted,"PWM");
 float fan_ratio=0.0f;
 int pwm_pct=-1;
 if(view.linux_online&&view.linux_fan_pwm>=0) {
  fan_ratio=(float)view.linux_fan_pwm/255.0f;
  pwm_pct=(view.linux_fan_pwm*100+127)/255;
 } else if(view.linux_online&&view.linux_fan_rpm>0) {
  fan_ratio=(float)view.linux_fan_rpm/10600.0f;
 }
 vertical_progress_bar(60,68,36,196,fan_ratio,active?P.accent:P.muted);
 if(pwm_pct>=0)snprintf(b,sizeof(b),"%d%%",pwm_pct);
 else if(view.linux_online&&view.linux_fan_rpm==0)snprintf(b,sizeof(b),"0%%");
 else snprintf(b,sizeof(b),"--");
 text_mid_fit(78,278,88,24,active?P.accent:P.muted,b);
 uint16_t mode_bg=view.linux_online&&view.linux_fan_mode>=0?blend565(P.card,P.accent,30):P.raised;
 uint16_t mode_fg=view.linux_online&&view.linux_fan_mode>=0?P.accent:P.muted;
 roundbox(30,318,96,30,15,mode_bg);
 text_mid_fit(78,323,82,18,mode_fg,view.linux_online?fan_mode_short_label(view.linux_fan_mode):"--");

 /* 2. 1:1 physical-scale 30x30mm rear cooling fan (476x476 px, shifted +40 px right) */
 uint16_t rim=blend565(P.card,P.muted,54);
 roundbox(DASH_FAN_FRAME_X,DASH_FAN_FRAME_Y,DASH_FAN_FRAME_SIZE,DASH_FAN_FRAME_SIZE,36,rim);
 roundbox(DASH_FAN_FRAME_X+2,DASH_FAN_FRAME_Y+2,DASH_FAN_FRAME_SIZE-4,DASH_FAN_FRAME_SIZE-4,34,P.card);
 /* Recessed circular bore (27.4 mm = 434 px dia, top 89 px extends past y=0) */
 aa_disc(DASH_FAN_CX,DASH_FAN_CY,DASH_FAN_WELL_R,dashboard_fan_well_bg(active));
 aa_ring(DASH_FAN_CX,DASH_FAN_CY,DASH_FAN_WELL_R-1,DASH_FAN_WELL_R+3,
         active?blend565(P.card,P.accent,92):blend565(P.raised,P.muted,78));
 aa_ring(DASH_FAN_CX,DASH_FAN_CY,DASH_FAN_WELL_R-4,DASH_FAN_WELL_R-2,blend565(P.bg,P.card,120));
 /* Lower two real-scale mounting screw holes (24.0 mm pitch = +/-190 px from center) */
 for(int side=-1;side<=1;side+=2) {
  int hx=DASH_FAN_CX+side*DASH_FAN_HOLE_OFF,hy=DASH_FAN_CY+DASH_FAN_HOLE_OFF;
  aa_disc(hx,hy,24,P.raised);
  aa_disc(hx,hy,16,P.bg);
  aa_ring(hx,hy,16,18,blend565(P.raised,P.muted,88));
 }
 /* Static central motor hub cap (r=98, y=30..226, 100% visible) with live RPM */
 aa_disc(DASH_FAN_CX,DASH_FAN_CY,DASH_FAN_HUB_R-1,P.card);
 /* 7-blade swept impeller with smooth deep/light breathing highlight */
 dashboard_fan_rotor_draw();
 if(view.linux_online&&view.linux_fan_rpm>=0) {
  snprintf(b,sizeof(b),"%ld",(long)view.linux_fan_rpm);
  text_mid_fit(DASH_FAN_CX,68,152,42,active?P.text:P.muted,b);
 } else {
  text_mid_fit(DASH_FAN_CX,68,152,42,P.muted,"--");
 }
 text_mid_fit(DASH_FAN_CX,120,120,20,P.muted,"RPM");
 uint16_t state_bg=active?blend565(P.card,P.accent,34):P.raised;
 uint16_t state_fg=active?P.accent:P.muted;
 const char *fan_state=!view.linux_online?tr("Offline","离线"):
                       active?tr("Active","运转中"):
                       view.linux_fan_rpm==0?tr("Idle","待机停转"):
                       tr("No fan","无传感器");
 roundbox(DASH_FAN_CX-64,152,128,34,17,state_bg);
 text_mid_fit(DASH_FAN_CX,159,114,20,state_fg,fan_state);

 /* 3. Upper-right card 1: SoC temperature (x=642..1008, w=366) */
 roundbox(642,16,366,172,24,P.card);
 text_fit(666,36,164,24,P.muted,tr("SoC temp","核心温度"));
 bool has_temp=view.linux_online&&isfinite(view.linux_temp);
 bool hot=has_temp&&view.linux_temp>=67.5f;
 float temp_ratio=0.0f;
 const char *tstate=tr("N/A","暂无读数");
 uint16_t tpill_bg=P.raised,tpill_fg=P.muted;
 if(has_temp) {
  temp_ratio=(view.linux_temp-25.0f)/60.0f;
  tstate=view.linux_temp>=75.0f?tr("High load","高温全速"):
         view.linux_temp>=67.5f?tr("Warm","高负载散热"):
         view.linux_temp>=50.0f?tr("Cooling","温控运行"):
                                tr("Cool","低温静音");
  if(hot){tpill_bg=blend565(P.card,P.warning,38);tpill_fg=P.warning;}
  else if(view.linux_temp>=50.0f){tpill_bg=blend565(P.card,P.accent,32);tpill_fg=P.accent;}
  snprintf(b,sizeof(b),"%.1f °C",(double)view.linux_temp);
  text_fit(666,80,318,46,hot?P.warning:P.text,b);
 } else {
  text_fit(666,80,318,46,P.muted,"-- °C");
 }
 roundbox(844,30,140,38,19,tpill_bg);
 text_mid_fit(914,38,126,20,tpill_fg,tstate);
 progress_bar(666,146,318,12,temp_ratio,hot?P.warning:P.accent);

 /* 4. Upper-right card 2: CPU frequency & load (x=642..1008, w=366) */
 roundbox(642,202,366,164,24,P.card);
 text_fit(666,220,200,24,P.muted,tr("CPU","处理器"));
 roundbox(880,214,104,38,19,P.raised);
 if(view.linux_online&&isfinite(view.linux_cpu))snprintf(b,sizeof(b),"%.0f%%",(double)view.linux_cpu);
 else snprintf(b,sizeof(b),"--");
 text_mid_fit(932,222,88,22,P.text,b);
 float cpu_ratio=0.0f;
 if(view.linux_online&&view.linux_cpu_mhz>0) {
  if(view.linux_cpu_mhz>=1000)snprintf(b,sizeof(b),"%.2f GHz",view.linux_cpu_mhz/1000.0);
  else snprintf(b,sizeof(b),"%ld MHz",(long)view.linux_cpu_mhz);
  text_fit(666,262,318,46,P.text,b);
  cpu_ratio=(float)view.linux_cpu_mhz/2400.0f;
 } else {
  text_fit(666,262,318,46,P.muted,"-- GHz");
 }
 progress_bar(666,328,318,12,cpu_ratio,P.accent);

 /* ===== Lower Zone (y = 380..632): Staggered horizontal waterfall ===== */

 /* 5. Lower-left wide card: Memory usage (vertical seam at x=391, staggered from upper seams) */
 roundbox(18,380,366,252,24,P.card);
 text_fit(42,404,210,26,P.muted,tr("Memory","内存占用"));
 bool has_mem=view.linux_online&&view.linux_mem_total_kib>0;
 float mem_ratio=has_mem?(float)view.linux_mem_used_kib/(float)view.linux_mem_total_kib:0.0f;
 bool mem_high=has_mem&&mem_ratio>=0.85f;
 roundbox(266,398,94,38,19,mem_high?blend565(P.card,P.warning,38):P.raised);
 if(has_mem)snprintf(b,sizeof(b),"%d%%",clamp((int)(mem_ratio*100.0f+0.5f),0,100));
 else snprintf(b,sizeof(b),"--");
 text_mid_fit(313,406,78,22,mem_high?P.warning:P.text,b);
 if(has_mem) {
  double used_gb=view.linux_mem_used_kib/1048576.0;
  double total_gb=view.linux_mem_total_kib/1048576.0;
  double free_gb=total_gb>used_gb?total_gb-used_gb:0.0;
  snprintf(b,sizeof(b),"%.2f GB",used_gb);
  text_fit(42,456,318,48,P.text,b);
  snprintf(b,sizeof(b),tr("of %.1f GB · %.1f free","共 %.1f GB · 可用 %.1f GB"),total_gb,free_gb);
  text_fit(42,524,318,22,P.muted,b);
 } else {
  text_fit(42,456,318,48,P.muted,"-- GB");
  text_fit(42,524,318,22,P.muted,tr("Memory unavailable","暂无内存读数"));
 }
 progress_bar(42,584,318,14,mem_ratio,mem_high?P.warning:P.accent);

 /* 6. Lower-center top strip: Live Power (USB or Battery INA219 telemetry) */
 roundbox(398,380,448,119,22,P.card);
 text_fit(422,396,240,22,P.muted,tr("Power","供电功耗"));
 bool usb_pwr=view.usb_valid&&isfinite(view.usb_v)&&isfinite(view.usb_a)&&view.usb_v>4.0f;
 bool batt_pwr=!usb_pwr&&view.battery_valid&&isfinite(view.battery_v)&&isfinite(view.battery_a);
 bool has_pwr=usb_pwr||batt_pwr;
 const char *pwr_src=usb_pwr?"USB":batt_pwr?tr("Batt","电池"):"--";
 roundbox(734,392,90,30,15,usb_pwr?blend565(P.card,P.accent,34):P.raised);
 text_mid_fit(779,397,76,20,usb_pwr?P.accent:P.muted,pwr_src);
 if(has_pwr) {
  float pv=usb_pwr?view.usb_v:view.battery_v;
  float pa=fabsf(usb_pwr?view.usb_a:view.battery_a);
  snprintf(b,sizeof(b),"%.2f W",(double)(pv*pa));
  text_fit(422,434,196,40,P.text,b);
  snprintf(b,sizeof(b),"%.2fV · %.2fA",(double)pv,(double)pa);
  char clipped[64];
  const char *sub=fit_text(24,204,b,clipped,sizeof(clipped));
  text(824-text_width(24,sub),448,24,P.muted,sub);
 } else {
  text_fit(422,434,196,40,P.muted,"-- W");
  const char *sub="-- V · -- A";
  text(824-text_width(24,sub),448,24,P.muted,sub);
 }

 /* 7. Lower-center bottom strip: Network (IP & Wi-Fi SSID) */
 roundbox(398,513,448,119,22,P.card);
 text_fit(422,529,240,22,P.muted,tr("Network","网络"));
 bool net_up=view.linux_online&&view.wifi_connected;
 roundbox(714,525,110,30,15,net_up?blend565(P.card,P.accent,34):P.raised);
 text_mid_fit(769,530,96,20,net_up?P.accent:P.muted,
              !view.linux_online?tr("Offline","离线"):
              net_up?tr("Online","已连接"):tr("Idle","未连接"));
 const char *ip_txt=(view.linux_online&&view.host_ip[0])?view.host_ip:"--";
 text_fit(422,568,224,28,(view.linux_online&&view.host_ip[0])?P.text:P.muted,ip_txt);
 const char *ssid_txt=(net_up&&view.wifi_ssid[0])?view.wifi_ssid:tr("No Wi-Fi","无无线");
 char ssid_clip[64];
 const char *ssid_fit=fit_text(24,174,ssid_txt,ssid_clip,sizeof(ssid_clip));
 text(824-text_width(24,ssid_fit),572,24,net_up?P.accent:P.muted,ssid_fit);

 /* 8. Lower-right top mini-card: System uptime */
 roundbox(860,380,148,119,22,P.card);
 text_mid_fit(934,396,116,22,P.muted,tr("Uptime","运行时间"));
 uptime_short_string(b,sizeof(b));
 text_mid_fit(934,442,118,32,view.linux_online?P.text:P.muted,b);

 /* 9. Lower-right compact button -> opens 8-tile Settings grid */
 if(settings_button_count<24)
  settings_buttons[settings_button_count++]=(button_region_t){DASH_MORE_X,DASH_MORE_Y,DASH_MORE_W,DASH_MORE_H};
 uint16_t fill=blend565(P.card,P.accent,36);
 if(control_pressed(DASH_MORE_X,DASH_MORE_Y,DASH_MORE_W,DASH_MORE_H))fill=blend565(fill,P.text,26);
 roundbox(DASH_MORE_X,DASH_MORE_Y,DASH_MORE_W,DASH_MORE_H,24,fill);
 icon_alpha(DASH_MORE_X+DASH_MORE_W/2,DASH_MORE_Y+42,P.accent,
            mix_nav_settings_alpha,MIX_NAV_SETTINGS_WIDTH,MIX_NAV_SETTINGS_HEIGHT);
 text_mid_fit(934,589,116,24,P.text,tr("Settings","设置"));
}
static void fixed_settings_content_draw(void) {
 if(settings_view==SETTINGS_DASHBOARD){dashboard_draw();return;}
 if(settings_view==SETTINGS_MENU){settings_menu_draw();return;}
 switch(section) {
 case SEC_APPEARANCE:fixed_theme_draw();break;
 case SEC_DISPLAY:fixed_display_draw();break;
 case SEC_INPUT:fixed_input_draw();break;
 case SEC_NETWORK:
  if(net_view)fixed_network_connect_draw();else fixed_network_draw();
  network_content_record();break;
 case SEC_POWER:fixed_power_draw();break;
 case SEC_DEVICE:fixed_device_draw();break;
 case SEC_FAN:fixed_fan_draw();break;
 case SEC_ABOUT:fixed_about_draw();break;
 default:break;
 }
}
static void settings_notice_draw(void) {
 if(!notice_visible)return;
 roundbox(SET_PAGE_X,0,SET_PAGE_W,NOTICE_H,20,P.raised);
 text_mid_fit(W/2,32,SET_PAGE_W-48,SET_SMALL,P.warning,notice);
}
static void settings_body_draw(void) {
 settings_button_count=0;
 draw_clip_y0=0;draw_limit_y=CONTENT_H;
 rect(0,0,W,CONTENT_H,P.bg);
 fixed_settings_content_draw();
 settings_notice_draw();
 settings_body_dirty=false;settings_frame_ms=ui_ms;
}
static void settings_feedback_clear(void) {
 if(!settings_feedback_active)return;
 settings_feedback_active=false;
 if(page==PAGE_SETTINGS&&!modal){settings_body_draw();toast_draw();present(0,CONTENT_H);}
}
static void settings_feedback_press(int x,int y) {
 settings_feedback_active=false;
 for(unsigned i=0;i<settings_button_count;i++) {
  button_region_t r=settings_buttons[i];
  if(inside(x,y,r.x,r.y,r.w,r.h)) {
   settings_feedback_active=true;settings_body_draw();toast_draw();present(0,CONTENT_H);return;
  }
 }
}
static void settings_draw(void) {
 rect(0,0,W,CONTENT_H,P.bg);
 settings_body_draw();settings_footer_dirty=false;
}
static bool settings_metrics_changed(const mix_view_t *a,const mix_view_t *b) {
 if(settings_view==SETTINGS_DASHBOARD) {
  return a->linux_online!=b->linux_online||
   a->linux_fan_rpm!=b->linux_fan_rpm||a->linux_fan_pwm!=b->linux_fan_pwm||
   a->linux_fan_mode!=b->linux_fan_mode||
   a->linux_cpu_mhz!=b->linux_cpu_mhz||
   a->linux_mem_used_kib!=b->linux_mem_used_kib||a->linux_mem_total_kib!=b->linux_mem_total_kib||
   (a->linux_uptime_s/60u)!=(b->linux_uptime_s/60u)||
   a->wifi_reported!=b->wifi_reported||a->wifi_connected!=b->wifi_connected||
   strcmp(a->wifi_ssid,b->wifi_ssid)||strcmp(a->host_ip,b->host_ip)||
   a->usb_valid!=b->usb_valid||a->battery_valid!=b->battery_valid||
   (isfinite(a->usb_v)!=isfinite(b->usb_v))||(isfinite(a->usb_v)&&fabsf(a->usb_v-b->usb_v)>=0.03f)||
   (isfinite(a->usb_a)!=isfinite(b->usb_a))||(isfinite(a->usb_a)&&fabsf(a->usb_a-b->usb_a)>=0.03f)||
   (isfinite(a->battery_v)!=isfinite(b->battery_v))||(isfinite(a->battery_v)&&fabsf(a->battery_v-b->battery_v)>=0.03f)||
   (isfinite(a->battery_a)!=isfinite(b->battery_a))||(isfinite(a->battery_a)&&fabsf(a->battery_a-b->battery_a)>=0.03f)||
   (isfinite(a->linux_temp)!=isfinite(b->linux_temp))||
   (isfinite(a->linux_temp)&&fabsf(a->linux_temp-b->linux_temp)>=0.05f)||
   (isfinite(a->linux_cpu)!=isfinite(b->linux_cpu))||
   (isfinite(a->linux_cpu)&&fabsf(a->linux_cpu-b->linux_cpu)>=0.5f);
 }
 if(settings_view==SETTINGS_MENU)return false;
 switch(section) {
 case SEC_ABOUT:return a->firmware_on_trial!=b->firmware_on_trial;
 case SEC_APPEARANCE:return false;
 case SEC_DISPLAY:return a->brightness!=b->brightness;
 case SEC_INPUT:return false;
 case SEC_NETWORK:return a->linux_online!=b->linux_online||a->wifi_reported!=b->wifi_reported||
  a->wifi_connected!=b->wifi_connected||strcmp(a->wifi_ssid,b->wifi_ssid)||strcmp(a->host_ip,b->host_ip);
 case SEC_POWER:return true; /* sensor/history refresh, at most once a second */
 case SEC_FAN:return a->linux_online!=b->linux_online||a->linux_fan_rpm!=b->linux_fan_rpm||
  a->linux_fan_pwm!=b->linux_fan_pwm||a->linux_fan_mode!=b->linux_fan_mode||
  (isfinite(a->linux_temp)!=isfinite(b->linux_temp))||
  (isfinite(a->linux_temp)&&fabsf(a->linux_temp-b->linux_temp)>=0.1f);
 case SEC_DEVICE:return a->sensors_checked!=b->sensors_checked||a->sensors_present!=b->sensors_present||
  a->headphone_valid!=b->headphone_valid||a->headphone_inserted!=b->headphone_inserted||
  a->keyboard_online!=b->keyboard_online||a->keyboard_overflows!=b->keyboard_overflows||
  a->free_psram!=b->free_psram||a->audio_ready!=b->audio_ready||a->mic_l!=b->mic_l||a->mic_r!=b->mic_r||
  a->linux_online!=b->linux_online||a->linux_cpu!=b->linux_cpu||a->linux_temp!=b->linux_temp||
  a->linux_uptime_s!=b->linux_uptime_s||
  a->linux_mem_used_kib!=b->linux_mem_used_kib||a->linux_mem_total_kib!=b->linux_mem_total_kib||
  a->job_running!=b->job_running||a->job_percent!=b->job_percent||a->firmware_on_trial!=b->firmware_on_trial||
  strcmp(a->host_ip,b->host_ip);
 default:return false;
 }
}

static uint16_t ansi(mix_color_t c,bool foreground) {
 static const uint16_t basic[]={0x0000,0xc986,0x4d4c,0xe5e9,0x541c,0xb2b8,0x4df9,0xce79,0x73ae,0xf9ac,0x87b3,0xff50,0x8d7f,0xed1f,0x87ff,0xffff};
 if(MIX_COLOR_IS_RGB(c))return RGB(MIX_COLOR_R(c),MIX_COLOR_G(c),MIX_COLOR_B(c));
 if(!MIX_COLOR_IS_INDEX(c))return foreground?P.text:P.bg;
 if(c<16)return basic[c];
 if(c<232){int n=(int)c-16,r=n/36,g=n/6%6,b=n%6;return RGB(r?55+r*40:0,g?55+g*40:0,b?55+b*40:0);}
 if(c<255){int n=8+((int)c-232)*10;return RGB(n,n,n);}
 return foreground?P.text:P.bg;
}
static void cell_glyph(int x,int y,int w,int h,int size,uint32_t cp,uint16_t fg,bool bold) {
 if(cp==0||cp==' ')return;
 if(!ttf_font_ready()){fallback_char(x+1,y+(h-14)/2,2,cp,fg);return;}
 ttf_draw_cell(fb,W,H,x,y,w,h,size,fg,cp,bold);
}
static void terminal_row_draw(int row) {
 const geometry_t *g=geom();
 int ox=term_ox(),y=term_oy()+row*g->ch;
 rect(0,y,W,g->ch,P.bg);
 const mix_cell_t *cells=mix_terminal_row(row);
 if(!cells)return;
 for(int col=0;col<g->cols;col++) {
  mix_cell_t c=cells[col];
  if(!c.width)continue;
  int w=(c.width==2&&col<g->cols-1)?g->cw*2:g->cw;
  uint16_t fg=ansi(c.fg,true),bg=ansi(c.bg,false);
  if(c.flags&MIX_ATTR_INVERSE){uint16_t t=fg;fg=bg;bg=t;}
  /* SGR DIM is a visual attribute, not just parser state. Blend the
   * foreground toward this cell's background while keeping antialiasing. */
  if(c.flags&MIX_ATTR_DIM)fg=blend565(bg,fg,160);
  rect(ox+col*g->cw,y,w,g->ch,bg);
  cell_glyph(ox+col*g->cw,y,w,g->ch,g->font,c.codepoint,fg,(c.flags&MIX_ATTR_BOLD)!=0);
  if(c.flags&MIX_ATTR_UNDERLINE)rect(ox+col*g->cw,y+g->ch-3,w,1,fg);
 }
 if(mix_terminal_cursor_visible()&&!mix_terminal_scroll_offset()&&row==mix_terminal_cursor_y())
  rect(ox+clamp(mix_terminal_cursor_x(),0,g->cols-1)*g->cw,y+g->ch-2,g->cw,2,P.accent);
}
/* ---------- modal ---------- */
static int modal_hit(int x,int y) {
 if(!inside(x,y,0,MODAL_BUTTON_Y,W,MODAL_BUTTON_H))return -1;
 if(inside(x,y,MODAL_CANCEL_X,MODAL_BUTTON_Y,MODAL_CANCEL_W,MODAL_BUTTON_H))return 0;
 if(inside(x,y,MODAL_ACCEPT_X,MODAL_BUTTON_Y,MODAL_ACCEPT_W,MODAL_BUTTON_H))return 1;
 return -1;
}
static void modal_button(int index,int x,int w,const char *en,const char *zh) {
 /* M3 dialog actions are text buttons, not filled primary buttons. The
  * surface-container-high stays visible under both actions at rest. */
 if(modal_pressed==index&&touch_down&&modal_touch_kind==modal)
  roundbox(x,MODAL_BUTTON_Y+10,w,MODAL_BUTTON_H-20,50,blend565(P.raised,P.accent,26));
 text_mid_fit(x+w/2,MODAL_BUTTON_Y+(MODAL_BUTTON_H-MIX_TYPE_LABEL_L)/2,
              w-40,MIX_TYPE_LABEL_L,P.accent,tr(en,zh));
}
static void modal_body(const char *value) {
 /* Word wrap Latin text, and allow a break between CJK glyphs. All strings
  * are local and bounded; no terminal text can alter dialog contents. */
 const char *p=value;int y=MODAL_Y+MODAL_PAD+MIX_TYPE_HEADLINE_S+36;
 for(int row=0;row<4&&*p;row++,y+=45) {
  char linebuf[256];size_t n=0,last_space=0;const char *start=p;
  while(*p&&*p!='\n') {
   int bytes=1;
   while(p[bytes]&&((uint8_t)p[bytes]&0xc0)==0x80)bytes++;
   if(n+(size_t)bytes>=sizeof(linebuf))break;
   memcpy(linebuf+n,p,(size_t)bytes);linebuf[n+bytes]=0;
   if(text_width(MIX_TYPE_BODY_M,linebuf)>MODAL_W-2*MODAL_PAD)break;
   if(*p==' ')last_space=n+1;
   n+=(size_t)bytes;p+=bytes;
  }
  if(*p&&*p!='\n'&&last_space){n=last_space-1;p=start+last_space;}
  linebuf[n]=0;text(MODAL_X+MODAL_PAD,y,MIX_TYPE_BODY_M,P.muted,linebuf);
  if(*p=='\n')p++;
  while(*p==' ')p++;
 }
}
static void modal_draw(void) {
 /* draw_all restores the unmodified page first, so scrim never compounds. */
 for(int i=0;i<W*H;i++)fb[i]=blend565(fb[i],0,MODAL_SCRIM_ALPHA);
 roundbox(MODAL_X,MODAL_Y,MODAL_W,MODAL_H,MIX_RADIUS_XL,P.raised);
 const char *en="Clear stuck keys?",*zh="解除按键卡住？";
 const char *body_en="Release every key before confirming.\nStops repeats; keeps text and settings.";
 const char *body_zh="松开全部按键后，键盘输入才会恢复。\n清除重复按键状态，保留文字与设置。";
 if(modal==MIX_ACTION_JOB_START||modal==MIX_ACTION_JOB_CANCEL) {
  en=modal==MIX_ACTION_JOB_START?"Communication test":"Cancel the test?";
  zh=modal==MIX_ACTION_JOB_START?"运行通信任务测试？":"取消通信任务测试？";
  body_en="SHA-256 demo checks task progress over USB.\nNo system repair, updates or disk checks.";
  body_zh="SHA-256 演示验证 USB 通信与任务进度。\n不会修复系统、更新软件或检查磁盘。";
 } else if(modal==MIX_ACTION_NET_FORGET) {
  en="Forget this network?";zh="忘记此网络？";
  body_en="The saved Wi-Fi credentials will be removed.\nEnter the password again to reconnect.";
  body_zh="将删除此网络已保存的连接信息。\n再次连接时，需要重新输入密码。";
 }
 text(MODAL_X+MODAL_PAD,MODAL_Y+MODAL_PAD,MIX_TYPE_HEADLINE_S,P.text,tr(en,zh));
 modal_body(tr(body_en,body_zh));
 modal_button(0,MODAL_CANCEL_X,MODAL_CANCEL_W,"Cancel","取消");
 const char *action_en=modal==MIX_ACTION_JOB_START?"Run":modal==MIX_ACTION_NET_FORGET?"Forget":"Confirm";
 const char *action_zh=modal==MIX_ACTION_JOB_START?"运行":modal==MIX_ACTION_NET_FORGET?"忘记":"确认";
 modal_button(1,MODAL_ACCEPT_X,MODAL_ACCEPT_W,action_en,action_zh);
}
static void resolve_modal(bool accept) {
 int a=modal;modal=0;modal_pressed=-1;repaint=true;
 if(accept)queue((mix_action_kind_t)a);
}
void mix_ui_feedback(mix_ui_feedback_t kind,int value) {
 if(kind<MIX_UI_VOLUME||kind>MIX_UI_KEYBOARD_LIGHT)return;
 toast.kind=kind;toast.value=value;toast.active=true;toast.dirty=true;toast.at=ui_clock_ms();
 if(kind==MIX_UI_VOLUME&&value>=0)volume_percent=clamp(value,0,100);
}
static void toast_draw(void) {
 if(!toast.active)return;
 if(!toast.shown){toast.at=ui_clock_ms();toast.shown=true;}
 char b[80];
 const char *name=toast.kind==MIX_UI_VOLUME?tr("Volume","音量"):
                  toast.kind==MIX_UI_BRIGHTNESS?tr("Brightness","亮度"):tr("Keyboard light","键盘背光");
 if(toast.value<0)snprintf(b,sizeof(b),"%s  %s",name,tr("Unavailable","不可用"));
 else if(toast.kind==MIX_UI_KEYBOARD_LIGHT)snprintf(b,sizeof(b),"%s  %d / 8",name,clamp(toast.value,0,8));
 else snprintf(b,sizeof(b),"%s  %d%%",name,clamp(toast.value,0,100));
 roundbox(192,TOAST_Y,640,TOAST_H,24,P.raised);
 /* Keep meaningful icons available with the already-installed font. */
 int cx=238,cy=TOAST_Y+48;
 if(toast.kind==MIX_UI_VOLUME) {
  roundbox(cx-22,cy-9,14,18,3,P.accent);
  for(int dx=0;dx<15;dx++)rect(cx-9+dx,cy-9-dx,1,18+2*dx,P.accent);
  for(int dy=-17;dy<=17;dy++) {
   int inset=abs(dy)/4;
   rect(cx+20-inset,cy+dy,3,1,P.accent);
  }
 } else if(toast.kind==MIX_UI_BRIGHTNESS) {
  roundbox(cx-12,cy-12,24,24,12,P.accent);
  rect(cx-2,cy-27,4,9,P.accent);rect(cx-2,cy+18,4,9,P.accent);
  rect(cx-27,cy-2,9,4,P.accent);rect(cx+18,cy-2,9,4,P.accent);
  for(int sx=-1;sx<=1;sx+=2)for(int sy=-1;sy<=1;sy+=2)
   line(cx+sx*15,cy+sy*15,cx+sx*21,cy+sy*21,P.accent);
 } else {
  roundbox(cx-27,cy-18,54,36,6,P.accent);
  roundbox(cx-23,cy-14,46,28,3,P.raised);
  for(int row=0;row<2;row++)for(int col=0;col<5;col++)rect(cx-19+col*8,cy-10+row*8,5,5,P.accent);
  rect(cx-14,cy+7,28,4,P.accent);
 }
 text(280,TOAST_Y+16,30,P.text,b);
 roundbox(280,TOAST_Y+72,512,8,4,P.card);
 if(toast.value>=0) {
  int max=toast.kind==MIX_UI_KEYBOARD_LIGHT?8:100;
  int length=clamp(toast.value,0,max)*512/max;
  if(length)roundbox(280,TOAST_Y+72,length,8,4,P.accent);
 }
}

static void terminal_draw(void) {
 rect(0,0,W,CONTENT_H,P.bg);
 if(!mix_ui_terminal_visible()) {
  text_mid_fit(W/2,240,944,SET_BODY,P.muted,tr(view.app_error[0]?view.app_error:view.linux_online?"Waiting for shell":"Linux offline",view.app_error[0]?view.app_error:view.linux_online?"等待维护终端":"Linux 离线"));
  return;
 }
 for(int r=0;r<geom()->rows;r++)terminal_row_draw(r);
 last_cursor_x=mix_terminal_cursor_x();last_cursor_y=mix_terminal_cursor_y();
 last_cursor_visible=mix_terminal_cursor_visible();last_scroll_offset=mix_terminal_scroll_offset();
}
static void draw_all(void) {
 draw_offset_y=0;draw_limit_y=CONTENT_H;draw_clip_y0=0;
 if(page==PAGE_TERMINAL)terminal_draw();else settings_draw();
 status_bar();if(modal)modal_draw();else toast_draw();
}
void mix_ui_display_resume(void) {
 last_cursor_x=last_cursor_y=last_scroll_offset=-1;
 mix_terminal_invalidate();first_frame_presented=false;repaint=true;
}
size_t mix_ui_performance(char *out,size_t capacity) {
 if(!out||!capacity)return 0;
 int n=snprintf(out,capacity,"{\"frames\":%lu,\"draw_max_us\":%lu,\"present_max_us\":%lu}",
  (unsigned long)render_frames,(unsigned long)render_max_us,(unsigned long)present_max_us);
 return n<0?0:(size_t)n<capacity?(size_t)n:capacity-1;
}
bool mix_ui_needs_fast_tick(void) {
 if(repaint||settings_body_dirty||settings_footer_dirty||toast.dirty||term_recent)return true;
 if(page==PAGE_SETTINGS&&!modal&&settings_view==SETTINGS_DASHBOARD&&
    !notice_visible&&!toast.active&&!settings_feedback_active&&
    !view.maintenance_busy&&!view.ota_state&&first_frame_presented) {
  uint32_t step_ms=fan_step_ms();
  if(step_ms&&(uint32_t)(ui_ms-fan_anim_ms)+22u>=step_ms)return true;
 }
 return false;
}
/* See mix_ui.h: deliberately unsynchronised with the drawing path. */
const uint16_t *mix_ui_framebuffer(size_t *bytes, uint16_t *width, uint16_t *height) {
 if(bytes)*bytes=(size_t)W*H*sizeof(uint16_t);
 if(width)*width=W;
 if(height)*height=H;
 return fb;
}
esp_err_t mix_ui_init(esp_lcd_panel_handle_t p) {
 if(!p)return ESP_ERR_INVALID_ARG;
 if(fb)return ESP_ERR_INVALID_STATE;
 fb=heap_caps_malloc((size_t)W*H*sizeof(uint16_t),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
 if(!fb)return ESP_ERR_NO_MEM;
 esp_err_t ready=mix_present_init(p);
 if(ready!=ESP_OK){free(fb);fb=NULL;return ready;}
 load_prefs();
 if(!ttf_font_ready()){language=0;snprintf(notice,sizeof(notice),"Font unavailable: reduced ASCII fallback");}
 mix_terminal_resize(geom()->cols,geom()->rows);
 repaint=true;return ESP_OK;
}
void mix_ui_tick(const mix_view_t *v,uint32_t now) {
 if(!fb||!v)return;
 ui_ms=now;
 if(net_pass_expire) {
  net_pass_expire=false;memset(net_pass,0,sizeof(net_pass));net_pass_len=0;net_reveal=false;
  if(page==PAGE_SETTINGS&&section==SEC_NETWORK&&net_view)settings_body_dirty=true;
 }
 if(page==PAGE_SETTINGS&&settings_view==SETTINGS_DETAIL&&section==SEC_NETWORK&&network_content_changed()) {
  settings_body_dirty=true;settings_tap_active=false;
 }
 if(test_dirty){test_dirty=false;settings_body_dirty=true;}
 if(notice_visible&&(uint32_t)(now-notice_at)>=NOTICE_MS){notice_visible=false;settings_body_dirty=true;}
 if(toast.active&&toast.shown&&(uint32_t)(now-toast.at)>=1500){toast.active=toast.shown=toast.dirty=false;repaint=true;}
 if(term_recent&&(uint32_t)(now-term_present_ms)>=TERM_FAST_MS)term_recent=false;
 if(v->terminal_exit_serial!=seen_terminal_exit) {
  seen_terminal_exit=v->terminal_exit_serial;
  if(page==PAGE_TERMINAL&&v->terminal_exit_app==MIX_APP_SHELL&&!v->terminal_open&&v->linux_online)
   mix_ui_show_settings();
 }
 bool session=view.terminal_open!=v->terminal_open||view.linux_online!=v->linux_online||
  view.running_app!=v->running_app||view.app_closing!=v->app_closing||
  view.maintenance_busy!=v->maintenance_busy||view.ota_state!=v->ota_state||strcmp(view.app_error,v->app_error);
 if(session) {
  if(page==PAGE_TERMINAL||modal)repaint=true;
  settings_footer_dirty=true;
  if(settings_view==SETTINGS_DASHBOARD||(settings_view==SETTINGS_DETAIL&&(section==SEC_NETWORK||section==SEC_DEVICE||section==SEC_FAN)))
   settings_body_dirty=true;
  settings_tap_active=false;
 }
 bool sample=!have_view||(uint32_t)(now-view_ms)>=1000;
 if(sample) {
  bool changed=!have_view||memcmp(&view,v,sizeof(view))!=0;
  if(page==PAGE_SETTINGS&&settings_metrics_changed(&view,v))settings_body_dirty=true;
  if(changed){if(page==PAGE_SETTINGS)settings_footer_dirty=true;else term_footer_dirty=true;}
  view=*v;view_ms=now;have_view=true;
 } else {
  view.terminal_open=v->terminal_open;view.linux_online=v->linux_online;view.running_app=v->running_app;
  view.app_closing=v->app_closing;view.maintenance_busy=v->maintenance_busy;
  view.ota_state=v->ota_state;view.ota_percent=v->ota_percent;
  snprintf(view.app_error,sizeof(view.app_error),"%s",v->app_error);
 }
 if(repaint) {
  int64_t began=esp_timer_get_time();draw_all();uint32_t spent=elapsed_us(began);
  if(spent>render_max_us)render_max_us=spent;
  repaint=false;present(0,H);render_frames++;fan_anim_ms=now;
  if(last_draw_error==ESP_OK&&mix_ui_terminal_visible())mix_terminal_clean();
  term_footer_dirty=false;settings_footer_dirty=false;
  if(toast.active)toast.dirty=false;
  return;
 }
 if(page==PAGE_SETTINGS&&!modal) {
  if(settings_body_dirty&&(uint32_t)(now-settings_frame_ms)>=TERM_FRAME_MS) {
   uint32_t step_ms=settings_view==SETTINGS_DASHBOARD?fan_step_ms():0;
   if(step_ms&&(uint32_t)(now-fan_anim_ms)>=step_ms) {
    fan_breath_step=(uint8_t)((fan_breath_step+1u)%DASH_FAN_BREATH_STEPS);fan_anim_ms=now;
   }
   settings_body_draw();toast_draw();
   mix_present_rect_t areas[2]={{0,0,W,CONTENT_H},{0,STATUS_Y,W,H}};
   unsigned count=1;if(settings_footer_dirty){status_bar();count=2;}
   present_batch(areas,count);settings_footer_dirty=false;
  } else if(!settings_body_dirty&&settings_footer_dirty){status_bar();present(STATUS_Y,H);settings_footer_dirty=false;}
  else if(settings_view==SETTINGS_DASHBOARD&&!notice_visible&&!toast.active&&!settings_feedback_active&&
          !view.maintenance_busy&&!view.ota_state&&first_frame_presented) {
   uint32_t step_ms=fan_step_ms();
   if(step_ms&&(uint32_t)(now-fan_anim_ms)>=step_ms) {
    fan_breath_step=(uint8_t)((fan_breath_step+1u)%DASH_FAN_BREATH_STEPS);fan_anim_ms=now;
    draw_clip_y0=0;draw_limit_y=CONTENT_H;draw_offset_y=0;
    dashboard_fan_rotor_draw();
    mix_present_rect_t dirty={DASH_FAN_DIRTY_X0,DASH_FAN_DIRTY_Y0,DASH_FAN_DIRTY_X1,DASH_FAN_DIRTY_Y1};
    present_deferred_batch(&dirty,1);
   }
  }
 }
 if(mix_ui_terminal_visible()&&((uint32_t)(now-term_ms)>=TERM_FRAME_MS||term_footer_dirty)) {
  const geometry_t *g=geom();
  int oy=term_oy(),offset=mix_terminal_scroll_offset();
  int cx=mix_terminal_cursor_x(),cy=mix_terminal_cursor_y();
  bool cv=mix_terminal_cursor_visible();
  bool moved=cx!=last_cursor_x||cy!=last_cursor_y||cv!=last_cursor_visible;
  bool footer=term_footer_dirty||offset!=last_scroll_offset;
  /* Reserve one descriptor each for footer and a newly changed toast. Keep
   * sparse row runs separate; if they exceed the bound only the final run
   * expands across gaps. All changes still share ONE frame acknowledgement. */
  mix_present_rect_t areas[MIX_PRESENT_MAX_RECTS];
  unsigned count=0;
  bool rows=false;
  for(int r=0;r<g->rows;r++) {
   if(mix_terminal_dirty(r)||(moved&&(r==cy||r==last_cursor_y))) {
    terminal_row_draw(r);rows=true;
    int y0=oy+r*g->ch,y1=y0+g->ch;
    if(count&&(areas[count-1].y1==y0||count==MIX_PRESENT_MAX_RECTS-2))areas[count-1].y1=y1;
    else areas[count++]=(mix_present_rect_t){0,y0,W,y1};
   }
  }
  bool toast_changed=toast.active&&toast.dirty;
  if(rows||toast_changed)toast_draw();
  if(toast_changed)areas[count++]=(mix_present_rect_t){192,TOAST_Y,832,TOAST_Y+TOAST_H};
  if(footer){status_bar();areas[count++]=(mix_present_rect_t){0,STATUS_Y,W,H};}
  if(count) {
   term_ms=now;
   /* Deferred mirroring copies each changed region once per frame. */
   present_deferred_batch(areas,count);
   if(last_draw_error==ESP_OK) {
    mix_terminal_clean();term_footer_dirty=false;
    if(toast_changed)toast.dirty=false;
    last_cursor_x=cx;last_cursor_y=cy;last_cursor_visible=cv;last_scroll_offset=offset;
    if(rows){term_recent=true;term_present_ms=ui_clock_ms();}
   }
  }
 }
 if(toast.active&&toast.dirty&&!modal) {
  toast_draw();present_rect(192,TOAST_Y,832,TOAST_Y+TOAST_H);toast.dirty=false;
 }
}
static void set_geometry(int index) {
 if(index<0||index>=GEOMETRY_COUNT||index==geometry)return;
 geometry=(uint8_t)index;
 if(!mix_terminal_resize(geometries[index].cols,geometries[index].rows)) {
  mix_ui_notice("Terminal geometry rejected");return;
 }
 last_cursor_x=last_cursor_y=-1;last_scroll_offset=-1;
 save_prefs();queue(MIX_ACTION_TERM_GEOMETRY);repaint=true;
}
static void select_network(int index) {
 const mix_net_entry_t *list=NULL;
 int count=mix_link_net_list(&list);
 if(index<0||index>=count)return;
 snprintf(net_ssid,sizeof(net_ssid),"%s",list[index].ssid);
 net_view=1;net_reveal=false;
 memset(net_pass,0,sizeof(net_pass));net_pass_len=0;
 repaint=true;
}
static void open_terminal(void) {
 if(!view.linux_online||view.maintenance_busy||view.ota_state)return;
 page=PAGE_TERMINAL;modal=0;settings_tap_active=false;settings_feedback_active=false;
 memset(net_pass,0,sizeof(net_pass));net_pass_len=0;net_reveal=false;net_view=0;
 mix_terminal_invalidate();queue(MIX_ACTION_TERMINAL_OPEN);repaint=true;
}
void mix_ui_show_settings(void) {
 /* Main owns display/session policy. Returning here never requests STOP. */
 page=PAGE_SETTINGS;modal=0;modal_pressed=-1;nav_pressed=-1;
 settings_tap_active=settings_feedback_active=false;drag_y=-1;drag_rest=0;
 touch_block_until_up=touch_block_until_up||touch_down;
 memset(actions,0,sizeof(actions));action_read=action_write=0;
 memset(net_ssid,0,sizeof(net_ssid));net_pass_expire=false;
 toast.active=toast.shown=toast.dirty=false;touch_test=test_dirty=false;
 notice_visible=false;
 term_recent=term_footer_dirty=false;settings_body_dirty=settings_footer_dirty=false;
 dashboard_open();first_frame_presented=false;repaint=true;
}
void mix_ui_touch_cancel(void) {
 touch_block_until_up=true;settings_tap_active=settings_feedback_active=false;
 modal_pressed=-1;nav_pressed=-1;drag_y=-1;repaint=true;
}
static void settings_hit(int x,int y) {
 if(settings_view==SETTINGS_DASHBOARD) {
  if(inside(x,y,DASH_MORE_X,DASH_MORE_Y,DASH_MORE_W,DASH_MORE_H))settings_menu_open();
  return;
 }
 if(settings_view==SETTINGS_MENU) {
  for(int i=0;i<8;i++) {
   int col=i%2,row=i/2;
   int rx=SET_TILE_X0+col*(SET_TILE_W+SET_TILE_GAP_X);
   int ry=SET_TILE_Y0+row*(SET_TILE_H+SET_TILE_GAP_Y);
   if(inside(x,y,rx,ry,SET_TILE_W,SET_TILE_H)){go_section(settings_category(i));return;}
  }
  return;
 }
 switch(section) {
 case SEC_APPEARANCE:
  for(int i=0;i<MIX_THEME_COUNT;i++) {
   int col=i%SET_THEME_COLS,row=i/SET_THEME_COLS;
   int rx=SET_THEME_X0+col*(SET_THEME_W+SET_THEME_GAP_X),ry=SET_THEME_Y0+row*(SET_THEME_H+SET_THEME_GAP_Y);
   if(inside(x,y,rx,ry,SET_THEME_W,SET_THEME_H)){theme=(uint8_t)i;save_prefs();repaint=true;return;}
  }
  break;
 case SEC_DISPLAY:
  if(inside(x,y,64,174,300,UI_BUTTON_H)){queue(MIX_ACTION_BRIGHT_DOWN);return;}
  if(inside(x,y,388,174,300,UI_BUTTON_H)){queue(MIX_ACTION_BRIGHT_UP);return;}
  if(inside(x,y,64,382,300,UI_BUTTON_H)){language=0;save_prefs();repaint=true;return;}
  if(inside(x,y,388,382,300,UI_BUTTON_H)){
   if(!ttf_font_ready()){mix_ui_notice("Chinese needs a valid font partition");return;}
   language=1;save_prefs();repaint=true;return;
  }
  break;
 case SEC_INPUT:
  if(inside(x,y,64,164,300,UI_BUTTON_H)){queue(MIX_ACTION_VOLUME_DOWN);return;}
  if(inside(x,y,388,164,300,UI_BUTTON_H)){queue(MIX_ACTION_VOLUME_UP);return;}
  if(inside(x,y,64,368,624,UI_BUTTON_H)){queue(MIX_ACTION_KBD_BACKLIGHT);return;}
  if(inside(x,y,64,510,300,UI_BUTTON_H)){set_geometry(0);return;}
  if(inside(x,y,388,510,300,UI_BUTTON_H)){set_geometry(1);return;}
  break;
 case SEC_NETWORK:
  if(net_view){
   if(inside(x,y,800,300,160,UI_BUTTON_H)){net_reveal=!net_reveal;repaint=true;return;}
   if(inside(x,y,64,434,300,UI_BUTTON_H)){if(!mix_link_net_busy())queue(MIX_ACTION_NET_CONNECT);return;}
   if(inside(x,y,388,434,300,UI_BUTTON_H)){modal=MIX_ACTION_NET_FORGET;repaint=true;return;}
  } else {
   if(inside(x,y,716,88,240,UI_BUTTON_H)){if(!mix_link_net_busy())queue(MIX_ACTION_NET_SCAN);return;}
   const mix_net_entry_t *list=NULL;int count=mix_link_net_list(&list);
   int limit=network_page_limit(count);net_scroll=clamp(net_scroll,0,limit);
   int rows=count-net_scroll;if(rows>SET_NETWORK_ROWS)rows=SET_NETWORK_ROWS;if(rows<0)rows=0;
   for(int i=0;i<rows;i++)if(inside(x,y,SET_PAGE_X,212+i*84,SET_PAGE_W,68)){select_network(net_scroll+i);return;}
   if(inside(x,y,64,486,300,UI_BUTTON_H)){net_scroll=clamp(net_scroll-SET_NETWORK_ROWS,0,limit);repaint=true;return;}
   if(inside(x,y,388,486,300,UI_BUTTON_H)){net_scroll=clamp(net_scroll+SET_NETWORK_ROWS,0,limit);repaint=true;return;}
  }
  break;

 case SEC_DEVICE:
  for(int i=0;i<3;i++)if(inside(x,y,32+i*324,DEVICE_TAB_Y,i==2?312:300,UI_BUTTON_H)) {
   if(device_page!=i){device_page=(uint8_t)i;touch_test=false;test_dirty=false;repaint=true;}
   return;
  }
  if(device_page==0) {
   if(inside(x,y,64,DEVICE_ACTION_Y,300,UI_BUTTON_H)){touch_test=!touch_test;test_dirty=true;repaint=true;return;}
   if(inside(x,y,388,DEVICE_ACTION_Y,360,UI_BUTTON_H)){modal=MIX_ACTION_INPUT_RESET;repaint=true;return;}
  } else if(device_page==2) {
   if(inside(x,y,64,DEVICE_ACTION_Y,424,UI_BUTTON_H)){modal=view.job_running?MIX_ACTION_JOB_CANCEL:MIX_ACTION_JOB_START;repaint=true;return;}
   if(inside(x,y,512,DEVICE_ACTION_Y,448,UI_BUTTON_H)){open_terminal();return;}
  }
  break;
 case SEC_FAN:
  for(int i=0;i<4;i++) {
   int col=i%2,row=i/2;
   int rx=FAN_CARD_X0+col*(FAN_CARD_W+FAN_CARD_GAP_X);
   int ry=FAN_CARD_Y0+row*(FAN_CARD_H+FAN_CARD_GAP_Y);
   if(inside(x,y,rx,ry,FAN_CARD_W,FAN_CARD_H)) {
    queue_value(MIX_ACTION_FAN_MODE,i);
    if(view.linux_online){view.linux_fan_mode=(int8_t)i;settings_body_dirty=true;}
    return;
   }
  }
  break;
 default:break;
 }

}

void mix_ui_touch(int x,int y,bool down) {
 bool press=down&&!touch_down,release=!down&&touch_down;
 touch_down=down;tx=x;ty=y;
 if(touch_block_until_up){if(!down)touch_block_until_up=false;return;}
 if(settings_tap_active&&(!inside(x,y,0,0,W,CONTENT_H)||abs(x-settings_tap_x)>12||abs(y-settings_tap_y)>12)) {
  settings_tap_active=false;settings_feedback_clear();
 }
 if(modal_pressed>=0&&(modal_touch_kind!=modal||abs(x-modal_touch_x)>12||abs(y-modal_touch_y)>12||modal_hit(x,y)!=modal_pressed)) {
  modal_pressed=-1;repaint=true;
 }
 if(view.maintenance_busy||view.ota_state){settings_tap_active=false;modal_pressed=-1;nav_pressed=-1;drag_y=-1;return;}
 if(nav_pressed!=-1) {
  if(down&&(!inside(x,y,0,STATUS_Y,360,STATUS_H)||x/120!=nav_pressed))nav_pressed=-2;
  if(release) {
   int chosen=nav_pressed;nav_pressed=-1;
   if(chosen>=0&&inside(x,y,chosen*120,STATUS_Y,120,STATUS_H)) {
    if(chosen==0)navigation_back();
    else if(chosen==1)mix_ui_show_settings();
    else if(!modal)queue(MIX_ACTION_DISPLAY_TOGGLE);
   }
  }
  return;
 }
 if(y>=STATUS_Y){drag_y=-1;if(press&&inside(x,y,0,STATUS_Y,360,STATUS_H))nav_pressed=x/120;return;}
 if(modal) {
  if(press){modal_pressed=modal_hit(x,y);modal_touch_x=x;modal_touch_y=y;modal_touch_kind=modal;repaint=true;}
  if(release){int chosen=modal_pressed;modal_pressed=-1;repaint=true;if(chosen>=0&&modal_touch_kind==modal&&modal_hit(x,y)==chosen)resolve_modal(chosen==1);}
  return;
 }
 if(page==PAGE_TERMINAL) {
  if(release||!inside(x,y,0,0,W,CONTENT_H)){drag_y=-1;return;}
  if(down&&mix_ui_terminal_visible()) {
   if(drag_y<0){drag_y=y;drag_rest=0;}
   else {int travel=y-drag_y+drag_rest,lines=travel/geom()->ch;
    if(lines){mix_terminal_scroll(lines);repaint=true;}
    drag_rest=travel-lines*geom()->ch;drag_y=y;}
  }
  return;
 }
 if(!inside(x,y,0,0,W,CONTENT_H))return;
 if(settings_view==SETTINGS_DETAIL&&section==SEC_DEVICE&&touch_test)test_dirty=true;
 if(notice_visible&&press&&y<NOTICE_H){notice_visible=false;settings_body_dirty=true;touch_block_until_up=true;return;}
 if(press){settings_tap_active=true;settings_tap_x=x;settings_tap_y=y;settings_feedback_press(x,y);}
 if(release&&settings_tap_active){settings_tap_active=false;settings_feedback_clear();settings_hit(settings_tap_x,settings_tap_y);}
}
/* Passphrase editing. Only printable ASCII is accepted: a Wi-Fi passphrase is
 * defined over exactly that range, so anything else is a keyboard artefact. */
static void passphrase_key(const uint8_t *bytes,size_t len) {
 if(len==1&&(bytes[0]=='\r'||bytes[0]=='\n')) {
  if(!mix_link_net_busy())queue(MIX_ACTION_NET_CONNECT);
  return;
 }
 if(len==1&&bytes[0]==27) {navigation_back();return;}
 if(len==1&&(bytes[0]==0x7f||bytes[0]=='\b')) {
  if(net_pass_len){net_pass[--net_pass_len]=0;repaint=true;}
  return;
 }
 bool changed=false;
 for(size_t i=0;i<len;i++) {
  uint8_t b=bytes[i];
  if(b<0x20||b>0x7e)continue;
  if(net_pass_len>=sizeof(net_pass)-1){mix_ui_notice("Passphrase is full");break;}
  net_pass[net_pass_len++]=(char)b;net_pass[net_pass_len]=0;changed=true;
 }
 if(changed)repaint=true;
}
void mix_ui_key(const uint8_t *bytes,size_t len) {
 if(!bytes||!len||view.maintenance_busy||view.ota_state)return;
 if(modal){if(len==1&&(bytes[0]=='\r'||bytes[0]=='\n'))resolve_modal(true);else if(len==1&&bytes[0]==27)resolve_modal(false);return;}
 if(page==PAGE_TERMINAL)return; /* Parent forwards shell input. */
 if(settings_view==SETTINGS_DETAIL&&section==SEC_NETWORK&&net_view){passphrase_key(bytes,len);return;}
 if(settings_view==SETTINGS_DASHBOARD&&len==1&&(bytes[0]=='\r'||bytes[0]=='\n'||bytes[0]==' ')){settings_menu_open();return;}
 if(settings_view==SETTINGS_MENU&&len==1&&bytes[0]>='1'&&bytes[0]<='8')go_section(settings_category(bytes[0]-'1'));
 if(len==1&&bytes[0]==27)navigation_back();
}
static void navigation_back(void) {
 if(view.maintenance_busy||view.ota_state)return;
 if(modal){resolve_modal(false);return;}
 if(page==PAGE_TERMINAL){queue(MIX_ACTION_TERMINAL_CLOSE);page=PAGE_SETTINGS;settings_menu_open();return;}
 if(net_view){net_view=0;settings_tap_active=false;memset(net_pass,0,sizeof(net_pass));net_pass_len=0;net_reveal=false;repaint=true;return;}
 if(settings_view==SETTINGS_DETAIL){settings_menu_open();return;}
 if(settings_view==SETTINGS_MENU)dashboard_open();
}
void mix_ui_volume(int percent) {
 volume_percent=clamp(percent,0,100);
 if(page==PAGE_SETTINGS&&settings_view==SETTINGS_DETAIL&&section==SEC_INPUT&&!modal)settings_body_dirty=true;
}
/* Notices are firmware-authored UTF-8, not terminal data. Whole code points are
 * preserved so Chinese messages render; controls and malformed bytes become
 * spaces, and the buffer is never truncated in the middle of a sequence. */
void mix_ui_notice(const char *utf8) {
 if(!utf8)return;
 size_t out=0;
 for(size_t i=0;utf8[i];) {
  uint8_t b=(uint8_t)utf8[i];
  size_t len=b<0x80?1:(b>=0xc2&&b<=0xdf)?2:(b>=0xe0&&b<=0xef)?3:(b>=0xf0&&b<=0xf4)?4:0;
  for(size_t k=1;k<len;k++) if(((uint8_t)utf8[i+k]&0xc0)!=0x80) {len=0;break;}
  if(!len||(len==1&&(b<32||b==127))) {
   if(out+1>=sizeof(notice))break;
   notice[out++]=' ';i++;continue;
  }
  if(out+len>=sizeof(notice))break;
  memcpy(notice+out,utf8+i,len);out+=len;i+=len;
 }
 notice[out]=0;
 notice_visible=out!=0;notice_at=ui_clock_ms();
 if(page==PAGE_SETTINGS&&!modal)settings_body_dirty=true;
}
bool mix_ui_take_action(mix_action_t *out) {
 if(!out||action_read==action_write)return false;
 *out=actions[action_read];action_read=(action_read+1)%8;
 if(out->kind==MIX_ACTION_NET_CONNECT||out->kind==MIX_ACTION_NET_FORGET)net_pass_expire=true;
 return true;
}
bool mix_ui_terminal_visible(void) {
 return page==PAGE_TERMINAL&&!modal&&!touch_block_until_up&&view.linux_online&&
  view.terminal_open&&view.running_app==MIX_APP_SHELL&&!view.app_closing&&
  !view.maintenance_busy&&!view.ota_state;
}
const char *mix_ui_net_ssid(void){return net_ssid;}
const char *mix_ui_net_passphrase(void){return net_pass;}
