// 电源/电量传感器迷你驱动（从 main.c 抽出）：
//   INA219 ×2（U4 VBAT @0x40 / U20 VBUS @0x41，10mΩ 采样电阻）
//   CW2015 电量计（U27 @0x62，常连 ESP 总线）
//   STC3117 电量计（U53 @0x70，⚠️ 在 MUX U71 后面，仅 MUX=ESP 侧可达）
#pragma once

#include <stdbool.h>
#include "esp_err.h"
#include "driver/i2c_master.h"

esp_err_t ina219_read(i2c_master_dev_handle_t dev, float *bus_v, float *cur_a);
esp_err_t cw2015_read(i2c_master_dev_handle_t dev, float *v, int *soc);
esp_err_t cw2015_wake(i2c_master_dev_handle_t dev);
esp_err_t stc3117_read(i2c_master_dev_handle_t dev, float *v, float *soc);
// 当电量计 SOC 不可读时，按单节锂电池电压给出明确的估算值（非校准值）。
int battery_soc_from_voltage(float voltage);
// 按 STMicroelectronics STC3117 规格书（小端 16-bit 寄存器）初始化并运行电量计：
// 保留合法的板载 CC_CNF/VM_CNF 标定值；若寄存器为零、越界或发生 POR/BATFAIL，
// 按 TypixDeck 604070 单节锂电（BOARD_BATT_CAPACITY_MAH, 10mΩ）恢复默认配置，
// 强制清除 VMODE（混合库仑模式）并在冷启动时补偿负载 OCV 压降。
esp_err_t stc3117_ensure_running(i2c_master_dev_handle_t dev);
// 单次 10 字节突发读（0x00..0x09）兼健康检查与瞬时重试，避免每秒多次分散 I2C 事务。
esp_err_t stc3117_poll(i2c_master_dev_handle_t dev, float load_current_a,
                       bool usb_plugged, float *v, float *soc);
// 用电池电压拒绝“正常电压下冻结的原始 0%”，允许安全回退。
bool stc3117_soc_is_plausible(float gauge_voltage, float soc);
