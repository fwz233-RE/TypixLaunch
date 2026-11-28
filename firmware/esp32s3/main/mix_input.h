#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
enum mix_key_action {
    MIX_KEY_TEXT = 0, MIX_KEY_DISPLAY = 1,
    MIX_KEY_BRIGHT_UP = 2,
    MIX_KEY_BRIGHT_DOWN = 3, MIX_KEY_VOLUME_UP = 4,
    MIX_KEY_VOLUME_DOWN = 5, MIX_KEY_BACKLIGHT = 6,
    /* Local, one-shot IME action; the owner routes MIX_IME_TOGGLE_SEQUENCE
     * only to an appropriate text input. */
    MIX_KEY_IME_TOGGLE = 7,
    /* Managed-game-only physical matrix edge; never ordinary text/evdev. */
    MIX_KEY_GAME = 9
};
/* CSI u: Unicode Space (32), Shift modifier (2). Not ordinary text or Ctrl+A. */
#define MIX_IME_TOGGLE_SEQUENCE "\033[32;2u"
typedef void (*mix_key_cb)(int action, const uint8_t *bytes, size_t len, void *ctx);
void mix_input_init(mix_key_cb cb, void *ctx);
void mix_input_event(uint8_t row, uint8_t col, bool down, uint32_t now_ms);
void mix_input_tick(uint32_t now_ms);
/* Four-byte wire payload: F2,row,col,down (0/1). F2,FF,0,0 clears and
 * disarms; F2,FF,0,1 arms ONLY after the keyboard's atomic all-up boundary.
 * The mode survives mix_input_init's reconnect/all-up reinitialization. */
#define MIX_GAME_PREFIX 0xf2
void mix_input_set_game_mode(bool enabled);
// Preserve physical down knowledge, clear repeat, suppress until all released.
void mix_input_reset(void);
