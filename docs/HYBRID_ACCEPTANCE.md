# 混合显示：集成与硬件验收

初始实现阶段只进行源码修改、主机测试和离线编译，没有连接 CM4／CM5 或刷写设备。随后在 2026-09-24 收到用户“刷入 .22”的授权，开始通过 SSH 核验 `192.168.1.22` 的 ESP32 应用 A/B 更新条件；本次设备操作另记于下文。不修改 Linux 启动目标、授权规则或服务配置，不刷写 bootloader、分区表或键盘固件。

## 两条显示路径

- 翻译、笔记和受审终端应用：Linux PTY → USB 协议 → ESP32 终端渲染。
- 受审图形应用：Linux Weston DRM → Linux DPI 输出 → 板上 MUX → LCD。ESP32 不接收 Linux 桌面截图，也不运行 Linux 应用。
- 首页、应用中心和设置由 ESP32 绘制；睡眠时立即熄屏，无锁屏画面或解锁手势，再按实体键直接回首页。Linux 图形会话结束后必须恢复 ESP32 RGB 引脚、重置／重新探测 GT911，并完整重绘本地界面。
- 键盘沿用屏蔽 USB HID 报告的现有 QMK 固件。仅 CLAIMED 后，ESP32 按当前会话转发有界按键编码，Linux 的 `hybrid_input.py` 使用固定 uinput 键盘提供输入；权限缺失时拒绝图形启动。必须由操作者为独立无桌面席位配置 `/dev/uinput`，不自动授予权限。

### 显示握手

1. ESP32 发送包含清单 generation、应用 ID、几何尺寸和新 session 的 OPEN。
2. Linux 启动固定 DRM 合成器，验证其 Wayland 连接、进程身份与当前输出模式，准备成功后回复 OPENED。
3. `mix_link_display_wanted()` 此时为真。ESP32 将全部 RGB 信号引脚置为输入高阻，切换 AW9523 P0_0 到 Linux，并校验读回值。
4. 物理切换成功后发送 CLAIM。Linux 验证输入席位并启动固定应用，回复 CLAIMED；`mix_link_display_ready()` 此时才为真。
5. 返回时发送 RELEASE，等待匹配 session／generation／ID 的 RELEASED，随后恢复 ESP32。锁屏与离线允许立即恢复本地显示；它们不会把本地切屏误记为 Linux 进程已关闭。

关闭请求会重试，只有匹配终态确认才能清空会话。超时会撤销整个 USB epoch，取消自动恢复，不在旧应用状态不明时启动新应用。

## 0720 板 RGB 引脚门控

`firmware/esp32s3/main/mix_rgb_owner.c` 使用 IDF GPIO 输出使能控制关闭 20 根 RGB 引脚的输出；恢复时重新连接 GPIO matrix 的 LCD 信号，最后恢复 PCLK，并请求 RGB 驱动在帧边界重新同步。面板和两个帧缓冲只创建一次。

此路径保留内部 DMA 和回调运行，**不声称关闭了 ESP32 RGB DMA 或测得任何节电数值**。它不会重新执行 LCD SPI 初始化，不访问 GPIO47／48（启动时 LCD SPI、运行时 I2S），不重置音频，也不启用 AW9523 P0_7 的中断。

主机引脚替身测试可以验证引脚集合、恢复顺序及错误分支，无法证明实板的电压、时序或 MUX 隔离效果。更换板型或 ESP-IDF 版本后必须重新审查门控实现。

## 部署前配置

Linux 前置条件和权限步骤见 `linux/HYBRID_LINUX.md`。CM4／CM5 配置均不猜测 CDC 编号或复制其他设备的 USB 身份。图形后端默认未配置，需要操作者确认实际 DRM connector、DPI 模式、seatd 权限、键盘与触控设备，再显式启用。

当前只提供 `weston-flower` 的固定图形启动映射。新增应用需要审查源码中的固定 argv 映射及进程生命周期；安装任意 `.desktop` 文件不会获得执行权限。未知图标使用固件内置通用图标，不传输图标路径或图片。

AI 启停授权仅针对固定的两个服务，保留 `mixosd` 和 NetworkManager。没有整个主机 `poweroff` 路径。打开翻译或笔记时，由受限 helper 按本地 profile 异步启动所需服务；CM4 不启动 LiteRT。失败会提示 AI 不可用，但不关闭基础笔记。解锁本身不盲目启动服务，服务进程 active 也不等于模型已经就绪。

## 本地验证记录（2026-09-24）

- `py -3 -m unittest discover -s tests -v`：运行 1475 项，报告 10 个失败、5 个错误、45 项跳过。失败／错误均为历史 bootloader 参考产物或字体恢复证据的固定 SHA-256 校验；本次未修改那些产物或放宽校验，因此全量检查仍不是全绿。
- WSL Linux 下 `python3 -m unittest discover -s tests -p 'test_hybrid*.py' -v`：76 项全部通过，包括真实 PTY／进程组清理、C 链路 ASan／UBSan、图形键盘编码和 AI 按需服务。
- 分别补跑：原 Linux 71 项、C／Python 跨语言协议 2 项、UI 22 项、显示归属故障注入 6 项、RGB 引脚门控 1 项、应用兼容 136 项、部署入口 11 项均通过。原生 CTest 2 项通过。
- ESP-IDF 5.4.2 在独立的 `build/hybrid-firmware` 目录构建成功，`CONFIG_MIX_RGB_SCANOUT_HOOK=1`。镜像大小 `0xe6610` 字节，最小应用分区余量 54%。Make 报告 Windows／WSL 时间偏差警告；构建成功不代表可直接部署或已经完成硬件验收。
- 原离线 JavaScript 预览的 19 组回归通过；它仍是历史模拟界面，不能替代真实 C 固件 UI 或混合显示的视觉验收。

## 2026-09-24：`.22` 应用 OTA 部署记录

- 通过现有 SSH 密钥和严格 host key 校验连接 `pi@192.168.1.22`，主机名 `typixdeck`，架构 `aarch64`。设备路径为 `/dev/serial/by-id/usb-TypixDeck_TypixDeck_UAC+CDC_TD0720-if03`。
- 更新前实时查询：运行／启动槽均为 `ota_1`，状态 `VALID`，boot ID `3484630888`，保护位 `0`；事务日志绑定镜像长度 `924544`，SHA-256 `394a73d0879141af79cc8946352ce3b8bbfc013063af2c5fe8e10c1abbd9a671`，ELF 摘要 `10e58492a3227912e9d1a5739918ceeb9251ebc22d2e6160360bb1d99a525c93`，与 `fixed-settings-rgb565-20260922-2000` 包一致。此次查询不是独立完整 Flash 读回。检查后 `mixosd.service` 恢复 active。
- 根据用户最终要求修正同一个最左侧方块键：Linux 持屏／切屏期间返回 ESP 蜂窝应用列表；ESP 持屏时锁屏，锁定后仍允许该键切换锁屏亮暗。GPIO0／BOOT 保留为附加入口。显示归属与按键故障注入 6 项通过。
- 正式构建及来源校验通过，生成 `build/releases/hybrid-square-lock-20260924-0500`：943664 bytes，SHA-256 `abfa45a82d57d55bff2c94c336fc014bd992c8fbfbe02648787163bedb8da0fe`，ELF `5a701c635aae905cf3e6b68e3d50018c578dce34eaddd58a82254facaf57f66d`。本轮显示／UI／控制／键盘／发布／OTA 相关回归共 125 项通过。
- 远端包检查与 dry-run 通过，应用 OTA 任务 `fb91e13f9451420a91cb615eeaacab3f` 完成：`complete`、`exit_code=0`、持久结果已确认。运行／启动槽均为 `ota_0`，boot ID `2189672303`，状态 VALID；完整文件／ELF／长度核验匹配，维护健康确认完成，6.039 秒内 4 个新鲜心跳；服务 restored/active。原 B 槽保留，未使用解除基线保护参数。
- 后续 SCP 取回凭证及额外 live inspect 遇到 SSH 超时，ping 3 次全丢包、SSH 重试仍超时，原因未确定。已将先前两次收到的成功结果保存于 `build/deploy/hybrid-square-lock-20260924-0500/observed-result.json`，并在同目录 `deployment.md` 区分更新成功与后续复查受阻。没有重复刷写或重启主机。
- Linux 混合后端尚未同步部署，CM5／CM4 图形、触控、音频和功耗验收仍待执行。

## 2026-09-24：直接唤醒首页与 Linux 列表修复

本节记录当天后续变更，不覆盖上一版已刷入的历史凭证。

- 13:23 再次 live inspect 已恢复连接：仍为 boot ID `2189672303`、`ota_0 VALID`、相同 ELF，`mixosd.service` active。之前的 SSH 超时没有触发重复刷写。
- 列表故障根因是 `.22` 安装的旧后端不支持 APP 通道 7 和 `APP_LIST_REQUEST`，新固件的列表请求被旧协议丢弃。实际存在 `notes`、`translate` 两个固定启动器，不能把该问题误判为空应用列表。
- 经用户授权，在原位置仅替换七个后端 Python 模块。旧模块及权限备份于 `/var/lib/mixos-hybrid-repair/host-home-20260924-1355`，未修改服务定义、profile、权限规则、启动目标或应用数据。13:56 服务恢复运行，安装前后均以原服务用户 `pi` 完成目录检查。
- 随后对实际安装的七个文件完成 SHA-256 核对，用实际安装代码编码／解码列表响应，确认两项 `notes`／`translate`。服务 `active/running`、`NRestarts=0`、`ExecMainStatus=0`。此验证不是实体屏幕已经显示两项的证据。
- 设备实际为 Raspberry Pi Compute Module 5 Rev 1.0；仍没有擅自添加 CM5 profile、Weston 输出或 uinput／AI 服务授权。任意已安装桌面软件不会因此获得执行权限。
- 最新 UI 需求为删除滑动解锁页面，实体键睡眠后再次按键直达首页，保留 30／60 秒睡眠策略但不自动恢复旧会话。Linux 入口使用社区 Material Design Icons 的 Linux 企鹅，来源和品牌许可限制见 `LINUX_ICON.md`。
- 新版本已于约 15:07 完成应用 OTA，包 `home-direct-wake-20260924-1502`，943440 bytes，SHA-256 `696426e342a7f35448beeef7d380f22227a74b3a5b3cb62b4cc2ccc7031dc2a5`，ELF `0b0e01718131d3be1396645278a41f807b89d50fa4c316e5a51e9cca3a4a3170`。运行／启动 `ota_1 VALID`，新 boot ID `3573820257`，原 A 槽保留；完整文件核验、维护健康确认和 6.007 秒内 4 个新鲜心跳均通过，服务 restored/active。随后独立查询仍为同一新启动身份，后端两项列表校验通过，NRestarts=0。
- 本轮针对性回归 323 项通过，真实字体 7,141 帧像素检查无布局问题／缺字。全量独立编译因慢主动终止，最终采用 `build/hybrid-firmware` 增量构建与新独立凭证；发布校验保持严格。完整过程和远端原始 OTA 回执位于 `build/deploy/home-direct-wake-20260924/deployment.md` 与 `ota-result.json`。这证明应用更新成功，不替代下面的实机验收。

## 分阶段硬件验收（尚未执行）

### 1. CM5，无 AI

- 独立记录设备身份、固件运行／启动分区、已知稳定镜像及恢复方法。
- 核对 Linux DRM connector 确实对应板上 DPI LCD，而非其他显示器；核对模式、极性、触控与键盘枚举。
- 验证首页 → 应用中心 → 图形应用 → 方块返回，重复切换；用示波器确认 ESP 输出高阻、MUX 顺序、PCLK 恢复与 GPIO47／48 I2S 连续性。
- 注入启动失败、输入设备缺失、合成器退出、USB 断线、AW 写入／读回失败；确认本地回退、错误提示以及不会同时运行新旧应用。
- 检查 Linux 持屏期间 ESP 不轮询 GT911、不提交本地画面，恢复后触控需要重新初始化。

### 2. CM5，睡眠与后端

- 实体键睡眠立即挡住 Linux 内容、熄背光、阻断终端／网络／普通按键；再次按键直接回四选项首页，触摸与滑动均不能唤醒。接触跨越唤醒时须先真实抬起，防止触摸穿透。
- 分别测试 30／60 秒设置、临界时刻唤醒和反复睡眠。睡眠期间按延迟停止旧终端；唤醒无条件取消旧应用和自动恢复意图。旧会话关闭确认到来前，首页可显示但不能启动新应用。
- 验证恢复背光前确实提交新首页完整帧，旧应用画面不可短暂曝光；关闭中再次睡眠／唤醒不能丢失确认屏障或恢复旧会话。
- 模拟应用卸载、清单改变、异常退出、链路 epoch 改变、维护操作和手动返回，确认旧会话不会自动启动。
- 确认应用／合成器进程组完全停止，固定 AI 服务不再活动，通信与网络保留；权限不足时显示失败而非虚构休眠成功。
- 使用外部测量记录电流、温度和恢复时间。主机测试通过不能替代功耗测量。

### 3. CM4

- 使用 CM4 独立 profile，重新核对串口、USB 音频／键盘、内存、zram 与显示权限。
- 首先验证本地 UI、笔记、设置和非 AI 图形示例。保持 LiteRT 禁用，再单独评估兼容的 AI 后端。

完整混合架构验收与单独授权的 ESP32 应用部署分别记录；刷入成功不等于上述硬件验收通过。历史发布证据和哈希记录不应因当前源码变化而被更新或替换。
