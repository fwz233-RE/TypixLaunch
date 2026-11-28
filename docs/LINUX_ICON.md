# Linux 首页入口：Google 官方终端图标

2026-09-24，用户确认“与其他首页图标同一个谷歌官方图标库优先”，选择 **Material Symbols Rounded 的 `terminal`**。本次以该官方终端图形替换原来的社区企鹅，Linux 入口的名称和功能不变。

## 来源一致性

首页实时翻译、笔记、设置分别使用 Google Material Symbols 的 `translate`（U+E8E2）、`edit_note`（U+E745）、`settings`（U+E8B8）。Linux 入口现在使用同一份官方 Rounded 字体中的 `terminal`（U+EB8E），不是手绘、仿制或来源不同的 Material 风格图标。

- 官方浏览入口：<https://fonts.google.com/icons?selected=Material+Symbols+Rounded:terminal:FILL@0;wght@400;GRAD@0;opsz@24>。
- 官方仓库：<https://github.com/google/material-design-icons>。
- 固定提交：`40a7a292a79d9394157e1ea24f83d52d5e17c556`，与现有游戏、导航图标一致。
- 官方原始字体：<https://raw.githubusercontent.com/google/material-design-icons/40a7a292a79d9394157e1ea24f83d52d5e17c556/variablefont/MaterialSymbolsRounded%5BFILL,GRAD,opsz,wght%5D.ttf>。
- 本地只读字体：`build/icons/MaterialSymbolsRounded.ttf`。
- 字体 SHA-256：`f1472f172c0fc4a922be22972e4752ccc54fe795ed82564ab6f6b097782f2dbc`。
- 字体版本：Material Symbols Rounded 2.969，Copyright 2026 Google LLC. All Rights Reserved.
- 许可：Apache-2.0，<https://raw.githubusercontent.com/google/material-design-icons/40a7a292a79d9394157e1ea24f83d52d5e17c556/LICENSE>。
- 许可 SHA-256：`58d1e17ffe5109a7ae296caafcadfdbe6a7d176f0bc4ab01e12a689b0499d8bd`。

核对了该固定提交和上游 master 的官方 Rounded codepoints 文件：当次各列出 4284 个名称，均未找到 `linux`、`penguin` 或 `tux`，但包括上述四个首页图标。不能因为第三方库名含 Material 就把其企鹅称为 Google 官方图标，也不能把 `flutter_dash` 当成 Linux 企鹅。本次替换方案经过用户确认。

## 同样的生成参数

- `FILL=0`、`wght=400`、`GRAD=0`、`opsz=24`。
- **70px em**，与 `CARD_ICON_SIZE=MIX_DP(28)` 及其他首页图标一致。
- 固定字体变量轴、保留 hinting、按既有流程将 UPEM 从 960 换算到 1000，保持 em 比例，再由 Pillow/FreeType BASIC 生成 A8 覆盖率。
- 仅裁掉外部透明空白，不手描、不修改轮廓、不二值化、不进行位图缩放。
- 构建时校验真实 cmap 中 U+EB8E 对应 `terminal`，校验字体和许可固定哈希。

输出保留接口 `MIX_LINUX_ICON_SIZE`、`MIX_LINUX_ICON_WIDTH`、`MIX_LINUX_ICON_HEIGHT` 和 `mix_linux_icon_alpha`。本次实际 cmap glyph ID 为 **1684**，墨迹尺寸为 **60×48**，共 **2880 字节 A8**；A8 SHA-256 为 `93162d6353d8d687becedb711cbf5b29a8896e4ce5c9b4c2bc1db11338104650`。WIDTH/HEIGHT 是实际墨迹边界，不等于字号。`launcher_icon()` 按原始 A8 尺寸居中绘制；编译期断言要求其 em 字号与其他首页图标相同。A8 随 ESP 应用编译，不需要重写字体分区，也不依赖设备旧字体是否包含 `terminal`。

## 文件与检查

- 生成工具：`tools/build_linux_icon.py`。
- 应用资源：`firmware/esp32s3/main/mix_linux_icon.h`。
- 生成记录、A8、预览和许可：`build/icons/material-linux-icon/`。
- 单元回归：`tests/test_linux_icon.py`。
- 生产 UI 像素回归：`tests/test_preview_ui.py` 和 `tests/ui_feedback_real_harness.c`。

使用 `py -3 -B tools/build_linux_icon.py --check` 进行离线只读重生成核验；使用 `py -3 -B -m unittest discover -s tests -p test_linux_icon.py -v` 运行资源测试。生成器记录自身及复用的光栅化实现摘要，不修改原始字体、其他图标资源或其许可。

## 本次验证结果

- `test_linux_icon.py`：21 项全通过，无跳过；生成器 `--check` 通过，实际字体与资源逐字节一致。
- 按项目配置 `MIXOS_HOST_CC=clang`、`MIXOS_WSL_DISTRO=Ubuntu-22.04`，`test_preview_ui.py` 23 项全通过。
- 真实生产 UI + FreeType 截图：`build/linux-google-terminal-ui/home-zh.png`，18 张图片；ASan/UBSan 开启，7141 帧、384 次往返，布局问题 0、缺字 0。
- 未指定 Clang 的初次主机运行使用 GCC，触发现有 `center_key()` 同行 if 语句的 `-Wmisleading-indentation`；本次没有为图标任务修改该无关逻辑，按项目记录的 Clang 配置重跑全部通过。
- 此轮没有构建或发布新的 ESP 固件包，没有连接设备刷机。

## 旧资源与设备状态

原企鹅确实来自 Pictogrammers 社区 MDI 7.4.47 的现成 SVG，不是手绘，但与 Google 官方库来源不同，且存在品牌图标许可例外。旧 `assets/icons/mdi-linux/` 原始文件保留作历史来源记录，不再用于生成当前 Linux 首页图标。

**本次修改与主机预览不等于设备已更新。** 之前刷入设备的 ESP 应用仍显示旧企鹅；用户本轮选择的是新资源方案，没有再次执行刷机。后续若确认刷入，应只更新 ESP 应用分区，保留现有 bootloader、分区表、字体、键盘及 Linux 桌面部署。
