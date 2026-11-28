# 2026-09-27：启动设置、设备状态与现成 Linux 桌面

## 09:15 之后的实际状态

- ESP32 当前仍运行已确认的固件。本轮桌面工作没有刷写固件、改变 ESP 启动偏好、写入启动分区或操作实体 LCD/MUX/Goodix 归属。
- 目标设备的只读检查确认 Phosh/Phoc、Weston、PCManFM、xwayland 和 seatd 已安装；`rpd-wayland-core`、`labwc`、`wf-panel-pi`、`lxsession` 等 Raspberry Pi 官方桌面组件尚未安装。
- 已核对 `apt-get --simulate --no-install-recommends install rpd-wayland-core`：计划安装 25 个官方/必要包，包括 `rpd-wayland-core`、`labwc`、`wf-panel-pi`、`lxsession`、`kanshi`、`swaylock`、`swayidle`、`rpd-common` 和 `wfplug-*`；模拟没有删除包，也没有实际安装或下载。
- 已核对官方包提供的 Raspberry Pi Wayland 会话：`/usr/bin/labwc-pi`、`/etc/xdg/labwc/autostart`、`/etc/xdg/labwc/environment`、`/etc/xdg/labwc/rc.xml` 和 `rpd-labwc.desktop`。顶部面板、PCManFM 桌面和 LXSession 由官方 labwc autostart 负责，不再使用 Phoc、Phosh 或私有会话启动器。
- 本地候选暂存为 `build/deploy/rpd-labwc-20260927-r3/`。主机清单包含 `hybrid_rpd.py`，不包含旧的 Phosh 集成模块；`mixos-desktop.desktop` 的精确入口为 `/usr/bin/labwc-pi`。
- `.tools/deploy_rpd_desktop.py` 已准备为一次受控切换：先停止并核验 `mixosd` 已完全静止，安装官方 `rpd-wayland-core`，备份并替换受管主机文件，删除旧 Phosh 接入文件，恢复 `mixosd`；失败时恢复主机文件，保留官方 RPD 包，并写入 `/var/lib/mixos-hybrid-repair/rpd-20260927-r3/` 回执。它不写固件，也不改变 ESP 启动偏好。
- 部署尚未执行。当前 Windows 会话中 `MIXOS_SSH_PASSWORD` 不存在；SSH 密钥登录仍可用，但目标机 `sudo -n` 明确需要密码。因此没有绕过授权、没有使用不受控提权，也没有安装软件包或删除设备文件。

以下为此前 Phosh/Phoc 兼容性调查的历史背景；它解释了为什么切换到官方 Raspberry Pi 桌面，不表示旧桌面仍是当前选项。

## Raspberry Pi 官方 Linux 桌面切换

当前方案使用 Raspberry Pi 官方 `labwc-pi` 会话。`labwc` 是 Wayland 合成器，`wf-panel-pi` 是 Raspberry Pi 顶部面板，`pcmanfm-pi` 提供桌面/文件管理器，`lxsession` 负责 XDG 自动启动。受管显示监督器只接受精确的 `mixos-desktop` 与 `/usr/bin/labwc-pi` 启动向量；普通应用仍使用现有 Weston 路径。

RPD（Raspberry Pi Desktop，树莓派官方桌面组件）首帧证据要求同时满足：真实 `DPI-1` 输出、1024×768 模式、`zwlr_layer_shell_v1` 的 `panel` surface、configure/ack、非空 buffer attach、commit、output enter 和 frame callback。进程、Wayland socket 或 `READY` 文本单独存在都不能通过。主机模块还核验 `labwc` 进程位于受管 cgroup，并校验官方 autostart 和 root-owned 配置。

本地已覆盖官方面板首帧、缺失帧拒绝、Wayland 时间戳与 `{Default Queue}` 前缀、协议错误、输出身份、进程身份、显示监督器启动环境、停止顺序和主机暂存清单。设备安装后的真实 `labwc-pi` 启动、顶部面板首帧、PCManFM/LXSession 实际进程以及实体触摸验收仍待授权部署后进行。

### 旧 Phosh/Phoc 调查结论

设备原有 Phoc 与系统 wlroots 存在二进制接口不匹配：无客户端时的 headless 测试即可复现栈破坏。此前发现的 `/usr/local/lib/phosh-compat/.../libwlroots-0.18.so` 只能使旧 Phoc 隔离测试继续运行，但它不是当前方案的一部分；代码、测试和主机暂存已移除旧的 Phosh 会话接入。Phosh/Phoc 软件包是否在 RPD 真实首帧确认后清理，仍需根据 `apt` 反向依赖逐项核对，不能直接 purge 共享组件。

只读设备清单和前序调查证据仍保留在 `build/deploy/desktop-selection-20260927/`，用于追溯，不作为当前桌面已部署的证明。

## ESP32 设置改动

- 外显名称保持 TypixOS 1.0.0。
- 设置首页保持两列四行；第六项为合并后的“设备状态”，最底行左侧为“启动设置”，右侧为“版本信息”。
- “设备状态”内分“硬件 / 传感器 / 运行状态”三个固定子页，保留键盘、PSRAM、耳机、双声道音量、全部 16 个检测位和 Linux CPU/内存/温度/运行时间/IP。触摸测试、解除按键卡住、通信测试与命令行入口仍可使用。所有内容位于 648 像素高的正文区内，操作触摸区保持 120 像素高。
- “启动设置”可选择“ESP 主页”或“Linux 桌面”。只有用户保存成功才改变选中项，偏好保存在 NVS 的 `mixui/boot`；缺失、损坏或读取失败均默认 ESP。
- 自动进入只在真正通电复位且非试运行固件时启用。软件重启、OTA、看门狗、掉电异常等不自动进入桌面。保存选项只影响下次通电，不立即关闭当前应用。
- 自动启动使用既有 `mixos-desktop` 受信入口与完整显示交接流程；不驱动主机电源脚，不用 UI 直接切换屏幕归属。冷启动等待 Linux 有上限，首个可见界面保留取消时间，用户触摸、普通按键、导航或锁屏可取消；失败返回 ESP，不循环重开。
- 真字体检查额外发现电源页的说明文字被下面的延时按钮覆盖 6 像素，将两个按钮及其点击区下移 12 像素；没有改变 30/60 秒的功能。

## ESP32 实际部署（用户授权继续刷入后）

- 已将 `build/releases/typixos-startup-settings-20260927/` 通过应用层 USB OTA 刷入 `ota_1`，未改 bootloader、分区、字体或键盘固件。
- Job：`30d9be515f4a47d6a334dab85dc3d53b`；回执：`build/deploy/mixos-ota-20260926-181123-796fe969.json`。
- 实际镜像 SHA-256：`1e0d045dc2a8b86ed5150761b06008e7327f56529ce20097c91d7e72f71faf76`；ELF：`d148289019c32e50ec35a19ee5b81b2361521d6718669aaca455f3bfc02ebca2`。
- 结果 `complete/confirmed`、`image_state=2 (VALID)`；运行槽和启动槽均为 `ota_1`，4 次心跳跨越 6.25 秒，实际文件校验通过。
- 更新前运行中的 `mixosd` 已由任务恢复为 active，随后再次只读确认 active/running、NRestarts=0。
- 目标机现有触摸板模块 40 项测试通过；五个顶栏专用图标均保持 24×24，配置引用正确。真人触摸和真正断电重启不能用这些自动检查代替。

## 验证记录

- 已完成的 Raspberry Pi 桌面相关 11 个 Linux 测试模块回归为 **293 项通过**，覆盖官方 `LayerEvidence` 首帧、输出/进程身份、labwc 启动环境、Weston 应用兼容路径、停止清理、主机暂存清单、应用目录和输入边界；执行只在 Windows/WSL 本地进行，不代表设备已安装或已通过实体屏幕验收。
- 旧 Phosh/Phoc 集成测试已替换为 RPD 契约测试，源码和测试不再要求旧会话文件。其余全项目回归仍受无关的可选语音依赖和既有集成测试限制；设备授权部署后的真实 `labwc-pi` 首帧、顶部面板、PCManFM/LXSession 进程和实体输入检查仍待完成。
- 生产 C 界面 + 真实 FreeType + 现有字体渲染：设置菜单、三张设备子页、两个启动选项、等待主机、正在进入桌面共 8 类状态，覆盖中英双语 × 12 主题，共 192 个新增场景。最终严格布局检查为布局问题 0、缺字 0，生成 50 张 PNG；原有固定页触摸矩阵保留 7141 帧、384 次往返与 211 次失效检查。记录：`build/startup-settings-ui-final-20260927/summary.json`。
- 固件主机逻辑测试共 91 项通过：界面 34、显示归属 7、显示协议 8、应用启动协议 9、本地控制 33；包含启动偏好、损坏/失败回退、通电限定、用户取消、超时和试运行保护。
- 稳定源码的 ESP32 增量交叉构建与来源验证已通过，镜像为 974160 字节，A/B 单槽仍有约 52% 空间。已在 `build/releases/typixos-startup-settings-20260927/` 生成候选包并通过离线 `inspect --dry-run`；SHA-256 为 `1e0d045dc2a8b86ed5150761b06008e7327f56529ce20097c91d7e72f71faf76`。桌面切换不需要重新刷写该固件，当前仅待 RPD 主机部署与真实显示验证。
