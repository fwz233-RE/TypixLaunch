# TypixLaunch

TypixLaunch 是面向 TypixDeck 掌上设备的双源显示、固件与 Linux 桌面协同系统（取代此前已废弃的 MixOS 本地 AI／笔记终端方案）。设备开机默认进入树莓派 Linux 图形桌面（`labwc-pi`／Wayland DRM 直接输出），通过硬件 MUX 随时一键切换至 ESP32-S3 本地概览仪表盘与硬件设置，并保留后台 Linux 会话不断开。

固件外显产品名为 **TypixOS 1.0.0**；`mixosd`、`/opt/mixos`、`MIXOS_*`、`X-MixOS-*` 及构建产物名 `mixos_esp32s3` 作为内部兼容标识保留。

## 页面预览

> 以下截图由当前固件 UI 渲染引擎（`firmware/esp32s3/main/mix_ui.c` + FreeType，1024×768 RGB565）按实机分辨率直接输出。

| 设备概览仪表盘（1:1 30 mm 散热风扇） | 散热风扇 4 档温控 |
| :---: | :---: |
| ![设备概览仪表盘](docs/images/dashboard.png) | ![散热风扇 4 档温控](docs/images/fan-control.png) |
| **设置中心（8 项固定分区）** | **12 套深浅主题（纸白森林示例）** |
| ![设置中心](docs/images/settings-menu.png) | ![12 套主题切换](docs/images/themes.png) |
| **电源监控与库仑自学习** | **本地维护终端（80×27 ANSI）** |
| ![电源与电池监控](docs/images/power.png) | ![本地维护终端](docs/images/terminal.png) |

## 核心功能

- **Linux 默认桌面与保活切屏**：CM5／CM4 直接通过 DPI DRM 输出原生 Wayland 桌面（Raspberry Pi Desktop `labwc-pi`，并兼容 Weston 图形应用），支持 `YIELD`／`CLAIM` 无销毁切屏，切换至 ESP32 界面时后台桌面会话保持运行。
- **ESP32-S3 本地仪表盘与设置**：
  - 概览页采用 1:1 实体比例 30 mm 散热风扇呼吸动画、实时转速／PWM 条、SoC 温度、CPU 频率与负载、内存、供电功耗、网络与运行时间卡片。
  - 固定设置页覆盖 12 套主题、亮度／中英双语、音量／键盘背光／终端字号、Wi-Fi 扫描连接、电源与库仑自学习电池估算、硬件／传感器状态、4 档散热风扇模式与版本信息。
- **4 档温控散热风扇**：Linux 侧 `hybrid_fan.py` 与 ESP32 双向同步转速、PWM 占空比与温控策略（静音／标准／狂暴／极限）。
- **混合输入与触摸板模式**：配套 STM32 QMK 键盘固件禁用普通 USB HID 上报，改走 `KEYBOARD_V1` I²C 协议向 ESP32-S3 提供按键事件（不兼容原厂 I²C v0 / USB HID 键盘固件）；Linux 持有屏幕时自动路由键鼠输入，并支持触控屏触摸板模式与双指右键。
- **USB 音频与维护终端**：ESP32-S3 提供 USB UAC 音频（双麦录音与扬声器／耳机自动切换），并保留基于 USB CDC 的维护 Shell 终端。
- **A/B 事务化 USB OTA 更新**：支持 ESP32-S3 双槽应用在线更新、镜像哈希校验、重启后健康挑战确认与自动回滚，日常更新无需按 BOOT 键。

## 系统组成

- **Linux 主机（CM5／CM4）**：运行 `mixosd` 守护进程、图形桌面会话管理、触摸与键盘输入桥接、风扇控制及主机指标采集。
- **ESP32-S3**：负责本地仪表盘与设置界面、RGB 扫描隔离与 MUX 显示归属切换、电源／电池采样、USB 通信与音频编解码。
- **STM32 键盘控制器**：运行配套定制 QMK 固件，扫描 6×11 物理键盘矩阵并禁用普通 USB HID 上报，通过 400 kHz I²C（`0x1F`）向 ESP32-S3 推送带序列号与 CRC16 的 `KEYBOARD_V1` 按键事件并受控调节键盘背光；首次部署需同步刷入配套 STM32 固件。

本项目面向 TypixDeck 硬件设计；移植到其他板卡前须独立核对引脚、MUX、分区表与 USB 身份。

## 项目结构

- `firmware/`：ESP32-S3 固件（含预构建 `0x210000` 字体分区子集 `firmware/esp32s3/fonts/MiSans-Normal-gb2312.ttf`）与 STM32 QMK 键盘固件。
- `linux/`：`mixosd` 主机服务、Wayland／RPD 桌面会话、触摸板、风扇控制与 udev／systemd 配置。
- `protocol/`：USB 通信、键盘事件、混合显示应用与 OTA v2 协议规范。
- `tools/`：交叉构建、发布打包、USB OTA 部署、字体／图标生成与离线检查工具。
- `tests/`：主机侧 C／Python 单元测试、故障注入与 UI 渲染验证。
- `assets/`：受管矢量图标与原始字体来源（`assets/fonts/MiSans-Normal.ttf`、`MaterialSymbolsRounded.ttf` 及许可文件；大型本地开机动画素材已通过 `.gitignore` 排除）。
- `docs/`：架构、构建、部署、OTA 与硬件说明文档。

## 快速导航

从[文档导航](docs/README.md)开始，或直接查阅：

- [构建指南](docs/BUILD.md)与[开发环境](docs/HOST_TOOLS.md)
- [系统结构与接口](docs/IMPLEMENTATION.md)与[Linux 主机服务](docs/linux.md)
- [混合应用部署前置条件](linux/HYBRID_LINUX.md)与[应用协议](protocol/HYBRID_APP.md)
- [ESP32 日常 OTA 更新](docs/ESP_OTA.md)与[测试指南](docs/TESTING.md)
- [混合显示与分阶段验收](docs/HYBRID_ACCEPTANCE.md)

## 许可证

本仓库自有代码采用 **MIT License**，见 [LICENSE](LICENSE)。上游派生固件（`TypixDeck-esp32s3-firmware` MIT、`TypixDeck-keyboard-firmware`／QMK GPL-2.0-or-later）、ESP-IDF 组件、图标与字体均保留各自许可证与版权声明，详见 [来源、版本与授权](docs/SOURCES.md)。
