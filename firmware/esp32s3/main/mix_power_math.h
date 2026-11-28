#pragma once
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Nominal internal impedance of TypixDeck 604070 cell + path (150 mOhm). */
#define MIX_BATT_RI_OHM          0.150f
#define MIX_SOC_STC_FAIL_LIMIT   5u
#define MIX_SOC_GLITCH_DELTA     8.0f
#define MIX_SOC_GLITCH_CONFIRM   3u
#define MIX_SOC_MAX_SLEW_PER_S   1.5f
#define MIX_SOC_OCV_EMA_ALPHA    0.15f
#define MIX_SOC_CW_EMA_ALPHA     0.25f

typedef enum {
    MIX_SOC_SRC_NONE = 0,
    MIX_SOC_SRC_STC3117 = 1,
    MIX_SOC_SRC_CW2015 = 2,
    MIX_SOC_SRC_VOLTAGE = 3
} mix_soc_src_t;

typedef struct {
    bool valid;
    mix_soc_src_t source;
    float soc;
    float last_stc_soc;
    bool has_stc_soc;
    uint8_t stc_fail_streak;
    float glitch_candidate;
    uint8_t glitch_streak;
    float cw_ema;
    bool has_cw_ema;
    float ocv_ema;
    bool has_ocv_ema;
    float last_vbat;
    bool has_vbat;
} mix_soc_filter_t;

/* Actual monotonic elapsed time; reject stale segments instead of inventing charge. */
static inline float mix_integrate_mah(float prev_ma,float now_ma,int64_t elapsed_us) {
    if(elapsed_us<=0 || elapsed_us>60000000)return 0;
    if(prev_ma<0)prev_ma=0;if(now_ma<0)now_ma=0;
    return (prev_ma+now_ma)*0.5f*((float)elapsed_us/3600000000.0f);
}

static inline float mix_soc_from_voltage_curve(float voltage) {
    static const float v[] = {3.20f, 3.35f, 3.50f, 3.60f, 3.70f, 3.78f, 3.86f, 3.95f, 4.05f, 4.15f, 4.20f};
    static const float p[] = {0.0f,  5.0f,  12.0f, 20.0f, 35.0f, 50.0f, 65.0f, 78.0f, 88.0f, 96.0f, 100.0f};
    if (!isfinite(voltage) || voltage < v[0] - 0.05f || voltage > 4.25f) return NAN;
    if (voltage <= v[0]) return 0.0f;
    for (size_t i = 1; i < sizeof(v) / sizeof(v[0]); ++i) {
        if (voltage <= v[i]) {
            float f = (voltage - v[i - 1]) / (v[i] - v[i - 1]);
            return p[i - 1] + f * (p[i] - p[i - 1]);
        }
    }
    return 100.0f;
}

static inline float mix_soc_compensated_ocv(float vbat, float current_a, bool usb_plugged) {
    if (!isfinite(vbat)) return NAN;
    if (!usb_plugged && isfinite(current_a) && current_a > 0.03f) {
        float load = current_a > 3.0f ? 3.0f : current_a;
        float ocv = vbat + load * MIX_BATT_RI_OHM;
        return ocv > 4.20f ? 4.20f : ocv;
    }
    return vbat;
}

/* Stabilize battery SOC across STC3117 (behind I2C MUX), CW2015, and INA219
 * voltage fallback: debounce transient STC3117 faults, hold STC3117 across
 * MUX=Pi intervals, reject single-sample >8% glitches, compensate/filter
 * voltage fallback against load sag, and slew-limit display transitions. */
static inline bool mix_soc_filter_step(
    mix_soc_filter_t *f,
    bool mux_esp_side,
    bool stc_valid, float stc_soc,
    bool cw_valid, float cw_soc,
    bool vbat_valid, float vbat, float current_a, bool usb_plugged,
    float *out_soc)
{
    if (!f || !out_soc) return false;
    bool hot_swap = false;
    if (vbat_valid && isfinite(vbat) && vbat >= 2.50f && vbat <= 4.50f) {
        if (f->has_vbat && fabsf(vbat - f->last_vbat) > 0.65f) {
            hot_swap = true;
            f->has_ocv_ema = false;
            f->has_cw_ema = false;
            f->glitch_streak = 0;
        }
        f->last_vbat = vbat;
        f->has_vbat = true;
        float ocv = mix_soc_compensated_ocv(vbat, current_a, usb_plugged);
        if (isfinite(ocv)) {
            f->ocv_ema = f->has_ocv_ema
                ? (f->ocv_ema + MIX_SOC_OCV_EMA_ALPHA * (ocv - f->ocv_ema))
                : ocv;
            f->has_ocv_ema = true;
        }
    }
    if (cw_valid && isfinite(cw_soc) && cw_soc >= 0.0f && cw_soc <= 100.0f) {
        f->cw_ema = f->has_cw_ema
            ? (f->cw_ema + MIX_SOC_CW_EMA_ALPHA * (cw_soc - f->cw_ema))
            : cw_soc;
        f->has_cw_ema = true;
    }

    bool have_target = false;
    float target = 0.0f;
    mix_soc_src_t target_src = MIX_SOC_SRC_NONE;

    if (mux_esp_side && stc_valid && isfinite(stc_soc)) {
        float s = stc_soc < 0.0f ? 0.0f : (stc_soc > 100.0f ? 100.0f : stc_soc);
        f->stc_fail_streak = 0;
        if (!hot_swap && f->has_stc_soc && fabsf(s - f->last_stc_soc) > MIX_SOC_GLITCH_DELTA) {
            if (f->glitch_streak > 0 && fabsf(s - f->glitch_candidate) <= 4.0f) {
                f->glitch_streak++;
            } else {
                f->glitch_candidate = s;
                f->glitch_streak = 1;
            }
            if (f->glitch_streak >= MIX_SOC_GLITCH_CONFIRM) {
                f->last_stc_soc = s;
                f->glitch_streak = 0;
            }
        } else {
            f->last_stc_soc = s;
            f->has_stc_soc = true;
            f->glitch_streak = 0;
        }
        target = f->last_stc_soc;
        target_src = MIX_SOC_SRC_STC3117;
        have_target = true;
    } else if (!mux_esp_side) {
        if (f->has_stc_soc && f->source == MIX_SOC_SRC_STC3117) {
            target = f->last_stc_soc;
            target_src = MIX_SOC_SRC_STC3117;
            have_target = true;
        }
    } else {
        if (f->stc_fail_streak < 255u) f->stc_fail_streak++;
        if (f->has_stc_soc && f->source == MIX_SOC_SRC_STC3117 &&
            f->stc_fail_streak < MIX_SOC_STC_FAIL_LIMIT) {
            target = f->last_stc_soc;
            target_src = MIX_SOC_SRC_STC3117;
            have_target = true;
        }
    }

    if (!have_target) {
        if (cw_valid && f->has_cw_ema) {
            target = f->cw_ema;
            target_src = MIX_SOC_SRC_CW2015;
            have_target = true;
        } else if (f->has_ocv_ema) {
            float v_soc = mix_soc_from_voltage_curve(f->ocv_ema);
            if (isfinite(v_soc)) {
                target = v_soc;
                target_src = MIX_SOC_SRC_VOLTAGE;
                have_target = true;
            }
        }
    }

    if (!have_target) {
        if (f->valid) {
            *out_soc = f->soc;
            return true;
        }
        return false;
    }

    if (!f->valid || hot_swap) {
        f->soc = target;
        f->valid = true;
    } else {
        float diff = target - f->soc;
        if (diff > MIX_SOC_MAX_SLEW_PER_S) diff = MIX_SOC_MAX_SLEW_PER_S;
        else if (diff < -MIX_SOC_MAX_SLEW_PER_S) diff = -MIX_SOC_MAX_SLEW_PER_S;
        f->soc += diff;
    }
    if (f->soc < 0.0f) f->soc = 0.0f;
    if (f->soc > 100.0f) f->soc = 100.0f;
    f->source = target_src;
    *out_soc = f->soc;
    return true;
}
