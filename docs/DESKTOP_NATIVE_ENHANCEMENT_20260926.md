# 2026-09-26 桌面与原生界面增强：实现和验收记录

> 后续用户反馈修复已于20:29刷入 `feedback-fix-20260926-2028`。最新修复、部署回执和验收边界见 [反馈修复记录](FEEDBACK_FIX_20260926.md)。下文保留18:27版本的历史事实，不代表最新浏览器或原生布局。

## 发布状态

2026-09-26 18:27，`desktop-native-enhancement-20260926-1805` 已实际刷入并获得设备持久化回执：job `c350f92472ae4cbe904d69e169f6fcb0`，state complete，firmware confirmed，actual_file_verified=true，image_state=2（VALID），运行 ota_0，boot_id=3230908128，mixosd restored/active。应用大小 965104 字节，SHA-256 `0914960a93de41654a104632f412a705049f84dc2e82937bcc26133b93f7162a`；ELF SHA-256 `6d8a861efa95d9dc206ed4ba1bd8e2969c7d2e8e542c58db148b907a80c67dba`。本地回执 `build/deploy/mixos-ota-20260926-102509-52688d33.json`，远程包 `/home/pi/mixos-ota-20260926-102509-52688d33`。刷写通过不等于各项物理屏幕/手势已验收。

原可用基线 `native-hold-editor-20260926-1515`（应用 SHA-256 `347097de164dae41d26bf3085c70eaa3bc5e054f27d72e4e06a95247e4c30872`）及发布包保留，未覆盖。

本轮设备备份：`/home/pi/typix-before-desktop-enhancement-20260926-1556/installed.tar.gz`，SHA-256 `26dbbf775eee74d7b5f24156d581abecda6f3303792ef5431ba274f208a5d34a`。首次备份因可选应用目录不存在而退出，保留其失败产物；以上是修正后成功完成的独立备份。

## 已复现的 Chromium 故障

在实际 CM5、已安装的生产 `DisplaySupervisor` 上复现：Chromium 151 在两倍缩放的 512×384 逻辑输出上提交 532×384 的全屏窗口，Weston 报 xdg_surface geometry 大于 configured fullscreen state，Chromium 以 SIGTRAP（status=-5）退出，阶段 mapping。

修复候选对精确受信 Chromium 入口使用 desktop-shell 普通窗口，并指定 Chromium 自身缩放 1.75、窗口参数 512×340。没有降低全局屏幕缩放，没有关闭 Chromium 沙箱，没有放宽首帧或输出验证。实机候选诊断得到窗口 geometry 500×298、首帧完成、约 1.573 秒 READY，清理完成，mixosd 保持运行。诊断没有 CLAIM 物理 LCD／触摸，不等于已完成物理屏幕验收。

## 已部署的 Linux 改动

- 触摸板位移输入倍率为 0.45；累积小数位移以保留微调，取消或新手势清除余量，点击和双指右键不变。
- 原生 Doom 选择 [Chocolate Doom](https://github.com/chocolate-doom/chocolate-doom)，搭配 [Freedoom](https://github.com/freedoom/freedoom) 自由游戏内容。没有下载商业 Doom WAD。
- 模拟器按用户确认选择 [RetroArch](https://github.com/libretro/RetroArch)，已安装 NES、SNES、GB/GBC、GBA 的发行版核心。没有下载商业 ROM 或 BIOS。
- GUI 中文输入选择 Fcitx5＋Rime；GTK3/4、Qt5、SDL 和 Chromium Wayland 分别配置对应入口。参考 [Fcitx 官方 Weston 文档](https://fcitx-im.org/wiki/Using_Fcitx_5_on_Wayland)。使用简体朙月拼音，Ctrl+空格或 Shift+空格切换。每个受管理图形会话的 XDG 数据目录内保存其词库，不复用 ESP 原生笔记的 term-ime 用户词库。
- 固定目录入口 `mixos-desktop` 启动 Weston 多窗口桌面，包含顶部启动栏、文件管理器和应用窗口。它不是另一个嵌套合成器，也不是把应用中心重新命名为桌面。退出初始文件管理器仍保留桌面，方块键退出整场图形会话。
- `tools/stage_desktop_extras.py` 只安装固定应用元数据、桌面启动器、RetroArch 配置及 Weston 输入法／桌面配置。逐文件备份和失败恢复，不修改启动分区、供电、系统默认启动目标或现有设备 profile。

修改已实际部署至 Linux 守护进程。校验 32 个已安装源文件摘要全部一致，在 CM5 上运行原生视口与触摸板隔离测试 33 项通过。已安装生产 supervisor 的 Chromium 诊断在约 2.586 秒进入 READY，cleanup verified，服务保持 active（当时 PID 66222）。仍未 CLAIM 物理 LCD／触摸。

## 软件包与配置安装结果

最初 APT 在线下载 39 个新包、约 239 MB，多次网络超时；未升级或移除现有包。后改为独立分块下载，全部文件按 APT 元数据的 SHA-256 和长度完整验证。18:26 日志明确报告 `ALL_RANGE_DOWNLOADS_COMPLETE`。此时刷写 worker 正按流程暂停 mixosd，包安装 worker 的 active 前置检查因此退出，尚未开始 dpkg 安装。这是可恢复的前置检查失败，不能记为安装成功，也不能抢先手工重启刷写中的服务。

18:27 OTA 已完成且 mixosd restored/active。18:29:44，从已校验缓存成功安装全部 39 个固定版本软件包：0 升级、0 删除。`dpkg --audit` 为空，`apt-get check` 通过，独立安装任务 Result=success / ExecMainStatus=0，mixosd active/running、PID 88363、NRestarts=0。主要版本为 Chocolate Doom 3.1.0、Freedoom 0.13.0、RetroArch 1.20.0、Fcitx5 5.1.12、Fcitx5-Rime 5.1.10。四个模拟器核心的实际 .so、info 和 assets 路径均已检查。完整39包版本与安装日志保存在 `.tools/desktop-packages-final-verification.log` 和 `.tools/desktop-packages-install-journal.log`。

固定 extras 已安装，逐次修复都有独立备份。最终回执 `/var/lib/mixos-hybrid-repair/extras-20260926-pi-profile/result.json`。实测发现并修复了 Windows CRLF 导致解释器收到 `-I\r`、桌面退出 status=2 的问题；发布阶段统一文本为 LF，并增加显式 CRLF 输入测试。修正两个不存在的桌面图标路径及 RetroArch 的实际资源目录 `/usr/share/libretro/assets`。

桌面初始 PCManFM 默认窗口 640×517 超出逻辑屏幕；确认 Raspberry Pi 上游实现忽略这里的 XDG_CONFIG_HOME，使用 HOME/.config。现只为独立 `mixos-desktop` profile 创建首次默认尺寸，不覆盖已有用户设置；实测最终窗口 500×337，约 1.119 秒 READY。

实机生产启动诊断：Doom 约 1.707 秒、RetroArch 约 1.408 秒、最终 Chromium 约 1.996 秒进入 READY，具备窗口配置、有效 buffer、commit 和 frame 回调证据；每次清理均 verified，未 CLAIM 物理 LCD/触摸。图形输入法用真实 GTK3 空白输入框、Fcitx/Rime 和 uinput 验证：等待初始化后 Shift+Space 的状态由1变2，当前引擎 rime，nihao+Space 提交了 `你好`。初次过早注入曾得到英文字母，已保留失败事实；后续等待输入法就绪后的真实输入通过，不能将安装成功本身替代输入验证。

## 锁屏后关机／再启动的决定

现有 30／60 秒策略关闭受管理应用、Weston 会话及固定 AI 服务，Linux 内核、mixosd 和网络保持运行。图形会话的 cgroup.freeze 不等于系统 suspend。设备 `/sys/power/state` 当前读取为空，没有可用系统挂起模式的证据。

板级源码存在 AW9523 P0_2→Q4→CN1.99、P0_4→GPIO26、P0_5→GPIO19 等连线注释，但没有取得当前 CM5＋0720 实板完整电路及关机完成／再开机验证。源码还记录过 P0_2 瞬间被驱低导致 CM 无法启动的问题；当前初始化与恢复机制刻意让该脚保持高阻。

因此本候选保留服务级省电，没有发送 poweroff，没有改变 PMIC／复位引脚。不能将此说成“Linux 真正关机”。进一步实现需要：核对 CM5 引脚真实语义和电压、证明 CM 关闭后 ESP／按键／扩展器仍供电、建立文件系统卸载后的关机完成信号、验证可控的冷启动动作，以及处理关机中亮屏、ESP 重启、USB 重连和启动失败。普通 USB CDC 消息无法启动已经关机的 Linux。

## 已刷入的原生界面

- 实时翻译：每张卡片显示原文和较小译文，中文来源左侧、英文来源右侧，每页最多两条；长文本续页完整保留。复用应用中心上一页/下一页按钮，底部仅保留小字录音提示。按住实体 Space 为中文，Enter 为暂定英文键；屏幕不切换录音语言。本次会话历史最多保留既有20轮，新录音/新对话跟随最新页，同条流式更新不会把正在翻看的旧页强行跳走。
- 笔记：文件标题有独立底色及分隔线，右上只显示中文/EN胶囊；已保存、录音、识别及错误进入共享底栏。保留既有逐字自动保存、Shift+Space原生Rime候选和Alt+Space听写。正文点按按实际字体字宽定位光标，拖动/取消不误触，候选区优先；过期视口令牌不会移动新文档光标。
- 设置：普通按钮不再受全局弹窗尺寸影响；“通信 SHA256 任务测试”用于通信/任务链路诊断，“释放卡住按键”用于清除残留按键状态，不是系统重置。弹窗及命中区独立。
- 左下第三个按钮改为 Material `swap_horiz`。确认进入 Linux 桌面后，等待旧会话停止及新的有效目录，再走原有准备/切屏流程；桌面内按方块回 ESP Home。普通 Linux 应用按方块仍回应用中心。

## 游戏键盘

原图形键盘发送完整的单次按下/松开，适用于文字输入，但不适合 SDL 游戏的持续按键轮询。本轮新增仅在精确受信 `mixos-doom` 和 `retroarch` 入口启用的物理矩阵边沿消息；仍使用现有 DISPLAY_INPUT 会话身份屏障。

支持多键持续按住、对应释放、Fn/Sym 固定映射、多 Space 触点和双 Shift 引用计数。锁屏、STOP、传输失败、重连与模式切换均清除并要求全部松开后重新启用。没有任意 evdev 代码入口，没有模拟定时脉冲；保留系统控制组合键限制，普通应用和原生录音输入路径不变。

## 编译与刷写候选

最终匹配源码的构建及本地发布检查通过：`build/releases/desktop-native-enhancement-20260926-1805`。1755 包上传失败发生在 apply 前；1805 初次分块上传也在 apply 前遇到新 SSH 连接超时，均未开始刷写。随后使用固定主机密钥验证的单一 Paramiko 连接，保持原有发布验证、Linux 持久化 worker、status 和回执语义，仅替换 SSH/SCP 传输。该单次 apply 已成功，回执见本文发布状态。

回归复测：关键视口/输入/显示/图标/启动错误/时钟等 155 passed、6 个 Windows 平台跳过；另一组原生界面/会话/触摸/显示所有权等 265 passed、13 项平台或可选真实素材跳过。WSL 串行补验 desktop extras 最终 9/9、time sync 17/17。完整测试套件早期运行曾有失败，不能宣称全套通过：其中新增夹具错误已修复并复测，历史恢复引导证据 7 项及旧字体源摘要 1 项未更改或弱化。

期间本机 WSL 发生 `E_UNEXPECTED`，普通 Linux 命令也失败。通过交互询问取得用户明确授权后执行 WSL shutdown/restart，恢复后稳定构建成功；未关闭手持设备。

最终复验（18:53）：37 个已安装源文件摘要全部匹配，实际 CM5 隔离测试33项通过；最终 RetroArch 配置首帧约1.181秒，GUI Shift+Space→Rime→“你好”重复通过，清理完成。机器可读观察记录为 `build/deploy/desktop-native-enhancement-20260926-1805-observed.json`。

## 验收边界

本地单测、窗口候选首帧诊断、实际部署、物理屏幕／按键验收、持续游戏操作和真实中文输入是不同层次。只有分别取得证据才能标为通过；软件包开始下载或生成固件文件均不等于完成安装或刷入。
