#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "mix_apps.h"
#define MIX_PRODUCT_NAME "TypixOS"
#define MIX_VERSION "1.0.0"
#define MIX_SSID_MAX 32
typedef enum { MIX_APP_SHELL=0, MIX_APP_COUNT, MIX_APP_DYNAMIC=0x40 } mix_app_t;
typedef struct {
    bool battery_valid, usb_valid, soc_valid, calibration_verified;
    float battery_v, battery_a, usb_v, usb_a, soc, capacity_mah, runtime_hours;
    bool linux_online, terminal_open, keyboard_online;
    bool headphone_valid, headphone_inserted, audio_ready;
    float mic_l, mic_r;
    float linux_cpu, linux_temp;
    uint32_t linux_mem_used_kib, linux_mem_total_kib, linux_uptime_s;
    /* Host CPU frequency (<=0 unknown) and cooling fan telemetry (<0 unknown; 0 RPM = stopped). */
    int32_t linux_cpu_mhz, linux_fan_rpm;
    int16_t linux_fan_pwm;
    int8_t linux_fan_mode; /* -1 unknown, 0=Silent, 1=Balanced, 2=Turbo, 3=Max */
    uint32_t keyboard_overflows, free_psram;
    int brightness, job_percent;
    bool job_running;
    /* True while a host-authorized maintenance operation owns the link: either
     * the legacy ROM download grant or an A/B image transfer. Local input and
     * the terminal stay out of the way until it clears. */
    bool maintenance_busy;
    /* mix_ota_state_t as a plain byte, so the UI needs no OTA header. */
    uint8_t ota_state;
    int ota_percent;
    /* True while this build is on trial and can still be rolled back. */
    bool firmware_on_trial;
    uint16_t sensors_present, sensors_checked;
    /* Reported by the Linux host, not measured locally. wifi_signal is -1 when
     * the host did not report one; an unknown value is never shown as zero.
     * wifi_rx_bps is receive bytes per second, valid only after two valid
     * host kernel samples for the current connected interface. */
    bool wifi_reported, wifi_connected, wifi_speed_valid;
    int wifi_signal;
    float wifi_rx_bps;
    char wifi_ssid[MIX_SSID_MAX + 1];
    char host_ip[40];
    /* Wall clock from the host. The device has no running RTC of its own, so
     * zero means the status bar has no time to show. */
    uint32_t host_time_s;
    int16_t host_tz_offset_min;
    /* Which application owns the open session, valid only while terminal_open. */
    uint8_t running_app;
    /* Stable host application ID. Legacy sessions also publish their reviewed
     * names; dynamic terminal sessions use this instead of the generic 0x40
     * running_app value so input policy follows the actual TUI. */
    char running_app_id[MIX_APP_ID_MAX + 1];
    /* Local-only monotonic event: a matching, opened PTY exited with status 0.
     * Distinguishes app-root Back from link loss, rejected OPEN, or a crash. */
    uint32_t terminal_exit_serial;
    uint8_t terminal_exit_app;
    /* app_busy includes opening, RUNNING, closing, and queued replacement.
     * A usable terminal has app_busy=true AND terminal_open=true. Only
     * !app_busy proves a close barrier cleared. app_closing gates input. */
    bool app_busy, app_closing, linux_display;
    /* Persistent outcome for the last launch, cleared only by a new launch.
     * A STOP acknowledgement must not hide the cause behind an endless wait. */
    char app_error[96];
    uint32_t app_generation;
    uint8_t app_mode;
} mix_view_t;
typedef enum {
    MIX_ACTION_TERMINAL_OPEN=1, MIX_ACTION_TERMINAL_CLOSE=2,
    MIX_ACTION_BRIGHT_UP=3, MIX_ACTION_BRIGHT_DOWN=4, MIX_ACTION_KBD_BACKLIGHT=5,
    MIX_ACTION_JOB_START=6, MIX_ACTION_JOB_CANCEL=7, MIX_ACTION_INPUT_RESET=8,
    MIX_ACTION_NET_SCAN=10, MIX_ACTION_NET_CONNECT=11, MIX_ACTION_NET_FORGET=12,
    MIX_ACTION_VOLUME_UP=13, MIX_ACTION_VOLUME_DOWN=14,
    MIX_ACTION_TERM_GEOMETRY=15,
    /* Main owns Linux/ESP display selection. No confirmation or STOP intent. */
    MIX_ACTION_DISPLAY_TOGGLE=20,
    MIX_ACTION_FAN_MODE=21
} mix_action_kind_t;
typedef struct { mix_action_kind_t kind; int value; } mix_action_t;
