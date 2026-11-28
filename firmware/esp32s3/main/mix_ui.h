#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_lcd_panel_ops.h"
#include "mix_view.h"

/* Main-task-only API. Parent owns display selection, power, input sampling,
 * transport and hardware. Exactly one 1024x768 RGB565 PSRAM framebuffer.
 * Call key only for local input; query terminal_visible before forwarding to
 * the maintenance shell. Settings and local confirmations isolate PTY input. */
esp_err_t mix_ui_init(esp_lcd_panel_handle_t panel);
void mix_ui_tick(const mix_view_t *view, uint32_t now_ms);
bool mix_ui_needs_fast_tick(void);
/* Read-only bounded JSON timing data from actual renders/presents. */
size_t mix_ui_performance(char *out, size_t capacity);
/* False until a full submission succeeds, and after any failed submission.
 * Display resume invalidates health until the next full repaint succeeds. */
bool mix_ui_draw_healthy(void);
esp_err_t mix_ui_last_draw_error(void);
/* Return to root settings, cancel local contacts/dialogs/password entry and
 * queued UI intent, then require a full repaint. Sends no STOP or CLOSE. */
void mix_ui_show_settings(void);
void mix_ui_display_resume(void);
/* Only validated hardware frames reach touch. Failed reads use cancel. */
void mix_ui_touch(int x, int y, bool down);
void mix_ui_touch_cancel(void);
void mix_ui_key(const uint8_t *bytes, size_t len);
typedef enum { MIX_UI_VOLUME, MIX_UI_BRIGHTNESS, MIX_UI_KEYBOARD_LIGHT } mix_ui_feedback_t;
void mix_ui_feedback(mix_ui_feedback_t kind, int value);
/* Bounded firmware-authored UTF-8; controls become spaces. */
void mix_ui_notice(const char *utf8);
void mix_ui_volume(int percent);
bool mix_ui_take_action(mix_action_t *out);
bool mix_ui_terminal_visible(void);
/* Diagnostic capture may tear; it must never stall rendering. NULL before init. */
const uint16_t *mix_ui_framebuffer(size_t *bytes, uint16_t *width, uint16_t *height);
/* Valid while draining NET_CONNECT/NET_FORGET. Passphrase is wiped next tick. */
const char *mix_ui_net_ssid(void);
const char *mix_ui_net_passphrase(void);
