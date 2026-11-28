#include "mix_input.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>
static uint8_t edges[1024][4];
static unsigned count, actions[MIX_KEY_GAME + 1];
static bool reset_display;
static void receive(int action, const uint8_t *bytes, size_t len, void *ctx) {
    assert(ctx == (void *)123);
    assert(action >= 0 && action <= MIX_KEY_GAME);
    ++actions[action];
    if (action == MIX_KEY_GAME) {
        assert(len == 4 && bytes[0] == MIX_GAME_PREFIX && count < 1024);
        memcpy(edges[count++], bytes, 4);
    }
    if (reset_display && action == MIX_KEY_DISPLAY) mix_input_reset();
}
static void ev(unsigned r, unsigned c, bool down) { mix_input_event((uint8_t)r, (uint8_t)c, down, 100); }
static void expect(unsigned i, unsigned r, unsigned c, unsigned down) {
    assert(i < count && edges[i][1] == r && edges[i][2] == c && edges[i][3] == down);
}
static void fresh(void) {
    mix_input_set_game_mode(false);
    mix_input_init(receive, (void *)123);
    count = 0; memset(actions, 0, sizeof(actions)); reset_display = false;
    mix_input_set_game_mode(true);
    assert(count == 1); expect(0, 255, 0, 0);
    /* Simulates keyboard driver's proven atomic all-up snapshot. */
    mix_input_init(receive, (void *)123);
    assert(count == 2); expect(1, 255, 0, 1);
    count = 0;
}
int main(void) {
    fresh();
    ev(2,2,true); ev(4,9,true); ev(5,1,true); ev(5,3,true);
    ev(2,2,true); mix_input_tick(999999);
    assert(count == 4); expect(0,2,2,1); expect(1,4,9,1); expect(2,5,1,1); expect(3,5,3,1);
    ev(2,2,false); ev(5,1,false); ev(4,9,false); ev(5,3,false);
    assert(count == 8); expect(4,2,2,0); expect(7,5,3,0);
    assert(!actions[MIX_KEY_TEXT] && !actions[MIX_KEY_IME_TOGGLE]);
    /* Both shifts, every Space contact, Fn and Sym preserve true edges. */
    fresh(); ev(4,0,true); ev(4,10,true);
    for (unsigned c=3;c<=7;++c) ev(5,c,true);
    ev(4,0,false); ev(4,10,false);
    for (unsigned c=3;c<=7;++c) ev(5,c,false);
    assert(count == 14 && !actions[MIX_KEY_IME_TOGGLE]);
    ev(3,0,true); ev(5,0,true); ev(1,0,true); ev(3,0,false); ev(5,0,false); ev(1,0,false);
    assert(count == 20); expect(19,1,0,0);
    fresh(); ev(3,0,true);
    for (unsigned c=3;c<=7;++c) ev(5,c,true);
    mix_input_tick(999999);
    assert(actions[MIX_KEY_BACKLIGHT] == 1);
    ev(3,0,false);
    for (unsigned c=3;c<=7;++c) ev(5,c,false);
    assert(count == 12 && !actions[MIX_KEY_TEXT]);
    /* All screen controls stay local. */
    fresh(); const unsigned cols[] = {1,2,3,7,8,9};
    for (unsigned i=0;i<6;++i) { ev(0,cols[i],true); ev(0,cols[i],false); }
    assert(count == 0 && actions[MIX_KEY_DISPLAY] == 1 && actions[MIX_KEY_VOLUME_UP] == 1 &&
           actions[MIX_KEY_VOLUME_DOWN] == 1 && actions[MIX_KEY_BRIGHT_UP] == 1 &&
           actions[MIX_KEY_BRIGHT_DOWN] == 1 && actions[MIX_KEY_BACKLIGHT] == 1);
    /* Reset clears before any subsequent edge; never replay held keys. */
    fresh(); ev(2,2,true); mix_input_reset(); expect(1,255,0,0);
    ev(3,1,true); ev(3,1,false); mix_input_tick(999999); assert(count == 2);
    ev(2,2,false); expect(2,255,0,1); ev(2,2,true); expect(3,2,2,1);
    fresh(); ev(2,2,true); reset_display = true; ev(0,1,true);
    expect(1,255,0,0); ev(2,2,false); assert(count == 2);
    ev(0,1,false); expect(2,255,0,1);
    /* Reconnect reset + driver reinit retains mode, arms without inheriting. */
    fresh(); ev(4,9,true); mix_input_reset(); mix_input_init(receive, (void *)123);
    assert(count == 3); expect(1,255,0,0); expect(2,255,0,1);
    ev(4,9,false); assert(count == 3); ev(4,9,true); expect(3,4,9,1);
    /* Leaving game restores logical input only after release barrier. */
    mix_input_set_game_mode(false); expect(4,255,0,0);
    ev(2,1,true); ev(2,1,false); ev(4,9,false); assert(count == 5);
    ev(2,1,true); assert(actions[MIX_KEY_TEXT] == 1);
    fresh();
    for (unsigned r=0;r<256;++r) for(unsigned c=0;c<256;++c)
        if (r>=6 || c>=11 || (r==0 && !(0x038eU & (1U << c)))) {
            ev(r,c,true); ev(r,c,false);
        }
    assert(count == 0);
    mix_input_set_game_mode(false);
    puts("game input: multi-key edges, all-up rearm, local controls, IME isolation passed");
    return 0;
}
