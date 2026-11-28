#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#define MIX_APPS_MAX 128
#define MIX_APP_ICON_SIZE 64
#define MIX_APP_ICON_BYTES (MIX_APP_ICON_SIZE*MIX_APP_ICON_SIZE*3)
#define MIX_APP_ICON_PAGE 12
#define MIX_APP_ID_MAX 32
#define MIX_APP_TITLE_MAX 64
#define MIX_APP_ICON_MAX 7
#define MIX_APP_MODE_TERMINAL 0
#define MIX_APP_MODE_LINUX_DISPLAY 1
typedef struct {
    char id[MIX_APP_ID_MAX+1];
    char title[MIX_APP_TITLE_MAX+1];
    uint16_t cols,rows;
    uint8_t mode,icon;
} mix_app_entry_t;
typedef enum {
    MIX_APPS_IDLE, MIX_APPS_LOADING, MIX_APPS_READY, MIX_APPS_OFFLINE, MIX_APPS_ERROR
} mix_apps_state_t;
/* Main-task snapshot. A list is published atomically only after all entries
 * with matching request/generation have been validated. The last complete list
 * remains readable in OFFLINE/LOADING/ERROR, including across link epochs.
 * It is display-only until online + READY; opening an old snapshot is refused. */
int mix_link_app_list(const mix_app_entry_t **out,uint32_t *generation);
mix_apps_state_t mix_link_apps_state(void);
const char *mix_link_apps_message(void);
bool mix_link_apps_refresh(void);
/* Main-task catalog cache: original RGB565 little-endian + alpha8 pixels.
 * Visited icons allocate 12 KiB each in PSRAM, up to 128 (1.5 MiB).
 * Completed pixels and explicit unavailable replies survive page/view changes,
 * refreshes and link epochs. Complete catalogs remap them by stable application
 * ID plus every entry metadata field; new/changed/deleted entries invalidate only
 * their own cache. No native-artwork revision exists in the wire metadata.
 * Never trust paths over USB. Watch at most twelve icons, even on a retained
 * OFFLINE/LOADING snapshot (downloads still require online + READY). Count=0
 * cancels downloads, retaining hits; transient failures retry on the next watch.
 * Refresh/reset/publication cancels the watch; reapply the visible page watch
 * after publication (calling it each UI tick is idempotent). Pixel pointers may
 * be freed at publication when their entry changes or disappears.
 * Partial icons are never published; completion/remapping increments revision. */
void mix_link_icon_watch(uint32_t generation,unsigned first,unsigned count);
const uint8_t *mix_link_icon_pixels(uint32_t generation,unsigned index);
uint32_t mix_link_icon_revision(void);
bool mix_link_open_registered(unsigned index,uint32_t generation);
bool mix_link_app_busy(void);
/* Stop is retried until a matching terminal acknowledgement or epoch loss. */
void mix_link_stop_app(void);
/* wanted: verified compositor OPENED received, safe to begin MUX handoff.
 * ready: post-MUX DISPLAY_CLAIMED received, including Linux input readiness.
 * Never wait for ready before claimed(true); that would deadlock the handshake.
 * claimed(true) is called once AFTER physical MUX readback, false on failure. */
bool mix_link_display_ready(void);
bool mix_link_display_wanted(void);
void mix_link_display_claimed(bool success);
void mix_link_display_release(void);
/* One bounded mix_input key, same active epoch/session; never arbitrary evdev. */
bool mix_link_display_input(const uint8_t *bytes,size_t len);
/* Shared device settings, percentages only. Host writes fixed LCD/audio paths;
 * replies are applied on the main task and never from the USB callback. */
void mix_link_set_controls(uint8_t brightness_percent,uint8_t volume_percent);
bool mix_link_take_controls(uint8_t *brightness_percent,uint8_t *volume_percent);
/* Cooling fan strategy selection (0=Silent, 1=Balanced, 2=Turbo, 3=Max). */
void mix_link_set_fan_mode(uint8_t mode);
