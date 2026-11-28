#include "sensors.h"

#include <math.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_check.h"
#include "esp_log.h"
#include "mix_i2c.h"
#include "mix_power_math.h"

static const char *TAG = "SENSORS";

// ---------------------------------------------------------------------------
// INA219（寄存器级，POR 默认配置 0x399F：32V 量程 / 12bit 连续采样）
// bus voltage LSB=4mV（寄存器右移 3 位），shunt voltage LSB=10µV，I=Vshunt/10mΩ
// ---------------------------------------------------------------------------
#define INA219_REG_SHUNT_V 0x01
#define INA219_REG_BUS_V   0x02
#define INA219_SHUNT_OHM   0.010f

esp_err_t ina219_read(i2c_master_dev_handle_t dev, float *bus_v, float *cur_a)
{
    uint16_t raw;
    ESP_RETURN_ON_ERROR(mix_i2c_read_u16be(dev, INA219_REG_BUS_V, &raw), TAG, "bus_v");
    *bus_v = (float)(raw >> 3) * 0.004f;
    ESP_RETURN_ON_ERROR(mix_i2c_read_u16be(dev, INA219_REG_SHUNT_V, &raw), TAG, "shunt_v");
    *cur_a = (int16_t)raw * 0.00001f / INA219_SHUNT_OHM;
    return ESP_OK;
}

// CW2015：VCELL 14bit LSB 305µV，SOC 整数 %
esp_err_t cw2015_read(i2c_master_dev_handle_t dev, float *v, int *soc)
{
    uint8_t b[2];
    ESP_RETURN_ON_ERROR(mix_i2c_read(dev, 0x02, b, 2, I2C_XFER_TIMEOUT_MS), TAG, "cw vcell");
    *v = (float)((((uint16_t)b[0] & 0x3F) << 8) | b[1]) * 305e-6f;
    ESP_RETURN_ON_ERROR(mix_i2c_read(dev, 0x04, b, 2, I2C_XFER_TIMEOUT_MS), TAG, "cw soc");
    *soc = b[0];
    return ESP_OK;
}

// CW2015 POR 后可能在 sleep，写 MODE(0x0A)=0x00 唤醒
esp_err_t cw2015_wake(i2c_master_dev_handle_t dev)
{
    return mix_i2c_write_u8(dev, 0x0A, 0x00);
}

// ---------------------------------------------------------------------------
// STC3117：V LSB 2.20mV，SOC LSB 1/512%，所有 16-bit 寄存器均为小端（LSB 在低地址）
//
// STC3117 在 POR/BATFAIL 后处于 standby（GG_RUN=0），读数会停在初次转换值。
// 硬件规格（TypixDeck 604070 3.7V Li-ion, BOARD_BATT_CAPACITY_MAH, R_SENSE=10mΩ,
// R_i≈150mΩ）对应 ST 规格书标定公式：
//   CC_CNF = (R_SENSE_mOhm * C_nom_mAh) / 49.556
//   VM_CNF = (R_i_mOhm * C_nom_mAh) / 977.78
// 仅当寄存器为零或越界（例如旧版大端误写导致的字节序错位值）时才恢复该默认标定。
// ---------------------------------------------------------------------------
#define STC3117_REG_MODE       0x00
#define STC3117_REG_CTRL       0x01
#define STC3117_REG_SOC        0x02
#define STC3117_REG_COUNTER    0x04
#define STC3117_REG_CURRENT    0x06
#define STC3117_REG_VOLTAGE    0x08
#define STC3117_REG_OCV        0x0D
#define STC3117_REG_CC_CNF     0x0F
#define STC3117_REG_VM_CNF     0x11
#define STC3117_VMODE          (1 << 0)   // 0=混合库仑模式，1=仅电压省电模式
#define STC3117_GG_RUN         (1 << 4)   // 1=运行
#define STC3117_FORCE_CC       (1 << 5)
#define STC3117_FORCE_VM       (1 << 6)
#define STC3117_CTRL_BATFAIL   (1 << 3)
#define STC3117_CTRL_PORDET    (1 << 4)
#define STC3117_ZERO_SOC_VOLTAGE 3.25f   // 高于此值时原始 0% 通常是冻结/无效值
#define STC3117_DEFAULT_CC_CNF ((uint16_t)((10.0f * (float)BOARD_BATT_CAPACITY_MAH) / 49.556f + 0.5f))
#define STC3117_DEFAULT_VM_CNF ((uint16_t)((150.0f * (float)BOARD_BATT_CAPACITY_MAH) / 977.78f + 0.5f))
#define STC3117_CNF_MIN        50u
#define STC3117_CNF_MAX        2000u

static bool s_stc_configured;
static bool s_stc_first_sample_logged;

static bool stc3117_cnf_sane(uint16_t cc_cnf, uint16_t vm_cnf)
{
    return cc_cnf >= STC3117_CNF_MIN && cc_cnf <= STC3117_CNF_MAX &&
           vm_cnf >= STC3117_CNF_MIN && vm_cnf <= STC3117_CNF_MAX;
}

static bool stc3117_mode_running_mixed(uint8_t mode)
{
    return (mode & STC3117_GG_RUN) != 0 &&
           (mode & (STC3117_VMODE | STC3117_FORCE_CC | STC3117_FORCE_VM)) == 0;
}

/* Caller must hold mix_i2c_lock(). Configures STC3117 into mixed coulomb mode
 * (VMODE=0, GG_RUN=1), preserves sane CC_CNF/VM_CNF, and on cold reset/POR
 * seeds REG_OCV with a load-compensated OCV estimate so heavy boot current
 * does not initialize SOC artificially low. */
static esp_err_t stc3117_init_locked(i2c_master_dev_handle_t dev,
                                     uint8_t mode, uint8_t ctrl,
                                     uint16_t raw_soc, uint16_t raw_v,
                                     float load_current_a, bool usb_plugged,
                                     bool *did_reset)
{
    if (did_reset) *did_reset = false;
    uint16_t cc_cnf = 0, vm_cnf = 0;
    ESP_RETURN_ON_ERROR(mix_i2c_read_u16le(dev, STC3117_REG_CC_CNF, &cc_cnf), TAG, "stc cc_cnf");
    ESP_RETURN_ON_ERROR(mix_i2c_read_u16le(dev, STC3117_REG_VM_CNF, &vm_cnf), TAG, "stc vm_cnf");
    bool cnf_valid = stc3117_cnf_sane(cc_cnf, vm_cnf);
    bool mode_ok = stc3117_mode_running_mixed(mode);
    bool por_or_fail = (ctrl & (STC3117_CTRL_PORDET | STC3117_CTRL_BATFAIL)) != 0;

    if (mode_ok && cnf_valid && !por_or_fail) {
        s_stc_configured = true;
        return ESP_OK;
    }

    ESP_LOGI(TAG, "STC3117 init: MODE=0x%02X CTRL=0x%02X SOC_RAW=0x%04X CC_CNF=%u VM_CNF=%u",
             mode, ctrl, raw_soc, (unsigned)cc_cnf, (unsigned)vm_cnf);

    if (!cnf_valid) {
        cc_cnf = STC3117_DEFAULT_CC_CNF;
        vm_cnf = STC3117_DEFAULT_VM_CNF;
        ESP_LOGI(TAG, "STC3117 应用板载标定参数: CC_CNF=%u VM_CNF=%u (%d mAh)",
                 (unsigned)cc_cnf, (unsigned)vm_cnf, BOARD_BATT_CAPACITY_MAH);
    }

    // Stop the gauge before changing algorithm parameters, as required by the
    // ST reference driver. Always clear VMODE so coulomb counting runs in mixed
    // mode instead of voltage-only power-saving mode.
    uint8_t stopped_mode = (uint8_t)(mode & ~(STC3117_VMODE | STC3117_GG_RUN |
                                              STC3117_FORCE_CC | STC3117_FORCE_VM));
    ESP_RETURN_ON_ERROR(mix_i2c_write_u8(dev, STC3117_REG_MODE, stopped_mode), TAG, "stc stop");
    ESP_RETURN_ON_ERROR(mix_i2c_write_u16le(dev, STC3117_REG_VM_CNF, vm_cnf), TAG, "stc vm_cnf write");
    ESP_RETURN_ON_ERROR(mix_i2c_write_u16le(dev, STC3117_REG_CC_CNF, cc_cnf), TAG, "stc cc_cnf write");

    bool warm_preserve = cnf_valid && !por_or_fail && raw_soc > 0u && raw_soc <= 53760u;
    if (warm_preserve) {
        ESP_RETURN_ON_ERROR(mix_i2c_write_u16le(dev, STC3117_REG_SOC, raw_soc), TAG, "stc soc preserve");
        // CTRL=0x01 clears status flags without triggering GG_RST.
        ESP_RETURN_ON_ERROR(mix_i2c_write_u8(dev, STC3117_REG_CTRL, 0x01), TAG, "stc ctrl warm");
    } else {
        // Cold start / POR / corrupted calibration: reset conversion counter and
        // seed REG_OCV using live load-compensated battery voltage so CM5+fan
        // boot current does not pull initial SOC down into the teens.
        ESP_RETURN_ON_ERROR(mix_i2c_write_u8(dev, STC3117_REG_CTRL, 0x03), TAG, "stc ctrl reset");
        float base_v = (raw_v != 0u) ? ((float)(int16_t)raw_v * 2.20e-3f) : NAN;
        if (!isfinite(base_v) || base_v < 2.50f || base_v > 4.50f) {
            uint16_t raw_ocv = 0;
            if (mix_i2c_read_u16le(dev, STC3117_REG_OCV, &raw_ocv) == ESP_OK && raw_ocv > 0u) {
                base_v = (float)raw_ocv * 0.55e-3f;
            }
        }
        float ocv_v = mix_soc_compensated_ocv(base_v, load_current_a, usb_plugged);
        if (isfinite(ocv_v) && ocv_v >= 3.00f && ocv_v <= 4.25f) {
            if (ocv_v > 4.20f) ocv_v = 4.20f;
            uint16_t ocv_raw = (uint16_t)lroundf(ocv_v / 0.55e-3f);
            if (mix_i2c_write_u16le(dev, STC3117_REG_OCV, ocv_raw) == ESP_OK) {
                ESP_LOGI(TAG, "STC3117 冷启动 OCV 补偿: V=%.3fV I=%.2fA -> OCV=%.3fV (raw=%u)",
                         base_v, isfinite(load_current_a) ? load_current_a : 0.0f,
                         ocv_v, (unsigned)ocv_raw);
            }
        }
        if (did_reset) *did_reset = true;
    }

    ESP_RETURN_ON_ERROR(mix_i2c_write_u8(dev, STC3117_REG_MODE,
                                         (uint8_t)(stopped_mode | STC3117_GG_RUN)),
                        TAG, "stc run");

    uint8_t verify = 0;
    ESP_RETURN_ON_ERROR(mix_i2c_read_u8(dev, STC3117_REG_MODE, &verify), TAG, "stc mode verify");
    if (!stc3117_mode_running_mixed(verify)) {
        ESP_LOGE(TAG, "STC3117 启动后 MODE=0x%02X，未能进入混合运行态", verify);
        return ESP_ERR_INVALID_STATE;
    }
    s_stc_configured = true;
    ESP_LOGI(TAG, "STC3117 已启动连续库仑计数: MODE=0x%02X CC_CNF=%u VM_CNF=%u",
             verify, (unsigned)cc_cnf, (unsigned)vm_cnf);
    return ESP_OK;
}

esp_err_t stc3117_ensure_running(i2c_master_dev_handle_t dev)
{
    if (!dev) return ESP_ERR_INVALID_ARG;
    mix_i2c_lock();
    uint8_t raw[10] = {0};
    esp_err_t err = mix_i2c_read(dev, STC3117_REG_MODE, raw, sizeof(raw), I2C_XFER_TIMEOUT_MS);
    if (err == ESP_OK) {
        uint16_t raw_soc = (uint16_t)raw[2] | ((uint16_t)raw[3] << 8);
        uint16_t raw_v = (uint16_t)raw[8] | ((uint16_t)raw[9] << 8);
        err = stc3117_init_locked(dev, raw[0], raw[1], raw_soc, raw_v, NAN, false, NULL);
    } else {
        ESP_LOGE(TAG, "stc mode burst: %s", esp_err_to_name(err));
    }
    mix_i2c_unlock();
    return err;
}

esp_err_t stc3117_poll(i2c_master_dev_handle_t dev, float load_current_a,
                       bool usb_plugged, float *v, float *soc)
{
    if (!dev || !v || !soc) return ESP_ERR_INVALID_ARG;

    uint8_t raw[10] = {0};
    mix_i2c_lock();
    esp_err_t err = mix_i2c_read(dev, STC3117_REG_MODE, raw, sizeof(raw), I2C_XFER_TIMEOUT_MS);
    if (err != ESP_OK) {
        mix_i2c_unlock();
        vTaskDelay(pdMS_TO_TICKS(5));
        mix_i2c_lock();
        err = mix_i2c_read(dev, STC3117_REG_MODE, raw, sizeof(raw), I2C_XFER_TIMEOUT_MS);
    }
    if (err != ESP_OK) {
        mix_i2c_unlock();
        return err;
    }

    uint8_t mode = raw[0];
    uint8_t ctrl = raw[1];
    uint16_t raw_soc = (uint16_t)raw[2] | ((uint16_t)raw[3] << 8);
    uint16_t counter = (uint16_t)raw[4] | ((uint16_t)raw[5] << 8);
    int16_t raw_cur = (int16_t)((uint16_t)raw[6] | ((uint16_t)raw[7] << 8));
    uint16_t raw_v = (uint16_t)raw[8] | ((uint16_t)raw[9] << 8);

    bool mode_ok = stc3117_mode_running_mixed(mode);
    bool por_or_fail = (ctrl & (STC3117_CTRL_PORDET | STC3117_CTRL_BATFAIL)) != 0;
    if (!s_stc_configured || !mode_ok || por_or_fail) {
        bool did_reset = false;
        err = stc3117_init_locked(dev, mode, ctrl, raw_soc, raw_v,
                                  load_current_a, usb_plugged, &did_reset);
        mix_i2c_unlock();
        if (err != ESP_OK) return err;
        if (did_reset) {
            /* Skip the first ~500 ms post-reset conversion window where SOC
             * can momentarily read 0% before the first ADC conversion finishes. */
            return ESP_ERR_INVALID_STATE;
        }
    } else {
        mix_i2c_unlock();
    }

    if (counter == 0u && raw_soc == 0u) {
        return ESP_ERR_INVALID_STATE;
    }

    *v = (float)(int16_t)raw_v * 2.20e-3f;
    float pct = (float)raw_soc / 512.0f;
    if (pct > 100.0f && pct <= 105.0f) pct = 100.0f;
    *soc = pct;

    if (!s_stc_first_sample_logged) {
        ESP_LOGI(TAG, "STC3117 sample: MODE=0x%02X CTRL=0x%02X CNT=%u V=%.3fV I=%.0fmA SOC=%.2f%%",
                 mode, ctrl, (unsigned)counter, *v, (float)raw_cur * 0.588f, *soc);
        s_stc_first_sample_logged = true;
    }
    return ESP_OK;
}

esp_err_t stc3117_read(i2c_master_dev_handle_t dev, float *v, float *soc)
{
    if (!dev || !v || !soc) return ESP_ERR_INVALID_ARG;
    uint16_t raw_v = 0, raw_soc = 0;
    ESP_RETURN_ON_ERROR(mix_i2c_read_u16le(dev, STC3117_REG_VOLTAGE, &raw_v), TAG, "stc v");
    ESP_RETURN_ON_ERROR(mix_i2c_read_u16le(dev, STC3117_REG_SOC, &raw_soc), TAG, "stc soc");
    *v = (float)(int16_t)raw_v * 2.20e-3f;
    float pct = (float)raw_soc / 512.0f;
    if (pct > 100.0f && pct <= 105.0f) pct = 100.0f;
    *soc = pct;
    if (!s_stc_first_sample_logged) {
        ESP_LOGI(TAG, "STC3117 sample: V_RAW=0x%04X V=%.3fV SOC_RAW=0x%04X SOC=%.3f%%",
                 raw_v, *v, raw_soc, *soc);
        s_stc_first_sample_logged = true;
    }
    return ESP_OK;
}

bool stc3117_soc_is_plausible(float gauge_voltage, float soc)
{
    return isfinite(gauge_voltage) && isfinite(soc) &&
           gauge_voltage >= 2.50f && gauge_voltage <= 4.50f &&
           soc >= 0.0f && soc <= 105.0f &&
           !(soc <= 0.0f && gauge_voltage >= STC3117_ZERO_SOC_VOLTAGE);
}

int battery_soc_from_voltage(float voltage)
{
    float s = mix_soc_from_voltage_curve(voltage);
    return isfinite(s) ? (int)lroundf(s) : -1;
}
