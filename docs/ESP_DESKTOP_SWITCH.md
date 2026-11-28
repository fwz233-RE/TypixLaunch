# ESP 桌面切换与弹窗回归说明

## 桌面入口与安全边界

底栏第三个按钮采用固定来源的 Google Material Symbols Rounded `swap_horiz`，保留原来的 120×120 点击区域。点击仅弹出本地确认；拒绝、返回或 Escape 不启动应用。确认文案提示先保存内容，因为切换会关闭当前应用，返回 ESP 也会结束 Linux 桌面会话。

确认后先清除待发 OPEN 和旧确认意图，通过既有可靠 STOP 等待当前会话退出；STOP 消费且最新 `app_busy` 清除前，不启动下一应用。随后刷新应用目录，只匹配 `id == mixos-desktop` 且 `mode == LINUX_DISPLAY` 的条目。刷新请求必须由传输层实际接受；仅消费动作或保留旧 READY 缓存不能触发桌面启动。

提交的动作只携带当前目录索引和 generation（目录版本号）。`main.c` 继续调用 `mix_link_open_registered()`，沿用 APP_OPEN 的身份校验、显示就绪、显示信号切换器 MUX 的验证、CLAIM 确认和失败回收；UI 不传命令字符串、不调用 shell、不直接切 MUX。Linux 端可信目录身份和完整桌面配置由另外的实现提供；没有该身份时显示不可用，不退回任意程序。

目录缺项、错误模式、断线、零版本号和刷新拒绝均不打开桌面；等待超过 35 秒后取消。锁定、维护、OTA、Home/Back 等取消后，不保留自动重开意图。等待 STOP 确认期间，完成的 Back/Home 触摸或 Escape 只能撤销后续桌面启动，不能绕过关闭确认。主页应用卡仍隔离；从旧页面一直按住的触摸必须先松开，不能激活新目标。

实体方形键从 `mixos-desktop` 返回时先 STOP，保留既有 RELEASE、MUX 回收、RGB 扫描恢复、触摸恢复及新完整帧后点亮的顺序，最终选择 ESP Home。其他图形应用原有返回应用中心的目的地保持不变。ESP 自身持有屏幕时方形键的原有睡眠/唤醒语义不变。

## 设置弹窗尺寸问题

原 `button()` 根据全局 `modal` 状态选择 44 像素高度和较小字号。完整重绘先绘制背景页再绘制弹窗，因此背景按钮也套用了弹窗样式，看起来变窄；问题主要是高度、字号改变，传入宽度没有改变。

普通按钮现在固定使用页面尺寸和字号，弹窗使用独立样式。共享代码中的弹窗绘制与点击判断共用 `MODAL_BUTTON_Y` / `MODAL_BUTTON_H`，弹窗按钮保持 120 像素触摸高度。确认、拒绝后完整恢复背景页，不临时修改全局 modal 状态来绘图。

`test_desktop_switch_ui_host.h` 在真实 UI C 代码、平台桩和 framebuffer 上验证 12 个主题、两种语言的运行任务/取消任务/输入重置确认：弹窗覆盖区外像素不变，接受和拒绝后整个 framebuffer 与打开前相同。

“运行维护”已改名为“通信任务测试”，确认框说明它是固定 SHA-256 演示，仅测试 USB 通信与进度上报，不是系统修复、更新或磁盘检查。“重置输入”已改名为“解除按键卡住”，明确提示松开全部按键；它只清除本地重复键/按住状态，等待所有按键释放后恢复输入，不清空文字、笔记或设置。

电源页把 30/60 秒称为“停止任务延时”，并显示“锁屏后仅停止 Linux 应用与 AI；Linux 保持开机”。现有延时与安全关闭实现保持不变。

## 电源结论：保留服务级节能，不启用实际关机

设备 `/sys/power/state` 为空为本次任务提供的前提，本次没有 SSH 或设备读取来重新验证。该前提不能支持直接采用内核 suspend，也不意味着 USB 可以唤醒已关机的 CM5。

现有 `POWER_SET` 30/60 秒流程关闭应用并停止固定 AI 服务；`cgroup.freeze` 仅冻结应用进程组，`POWER_STATE.suspended` 也不是整机休眠证明。USB CDC 依赖 Linux 运行，无法作为停止后的冷启动路径。

硬件代码证据：

- `firmware/esp32s3/main/aw9523.h` 的 P0_2 注释指向 Q4/R210→`PI_GLOBAL_EN(CN1.99)`，但明确要求始终输入 Hi-Z；P0_3 为 EXTRST，P0_4/P0_5 注释为 GPIO26/GPIO19 关机/掉电通知，均为输入。
- `aw9523.c` 的 `s_expected_cfg0=0xFE` 只允许 P0_0 显示 MUX 输出。初始化、期望状态校验和恢复保持此约束；不能追加一次电源脚写入就认为完成了电源控制。
- `aw9523_init()` 记录过先写 OUTPUT、后写 CONFIG 导致 P0_2 低脉冲、CM 启动被打断且 PMIC 不自启的历史故障；当前 CONFIG-before-OUTPUT 顺序必须保留。
- 板级注释的旧 GLOBAL_EN 名称不能替代 CM5 实际引脚语义和 Q4 极性验证。原始 0720 网表未在探索中取得，不能把源码注释视为已经完成线路验收。

实施真实关机前需要证明：实际 CM5 引脚与 Q4 线路；CM5 关闭后 ESP、AW9523、键盘仍有电；USB/GPIO 不背馈；Linux 已安全退出的独立硬件握手；可重复的 ESP→CM5 启动时序；ESP 重启、OTA、I²C 恢复、断线和超时均不会误切电源；具备人工恢复办法。完成这些证据前保留 Hi-Z 和现有服务级节能，不发送 poweroff、不驱动上述电源脚。

## 本地针对测试

使用现有 Python、主机 C 编译器与平台桩；无需安装依赖、SSH、刷机或全量固件构建。

- `py -3.12 -B -m unittest discover -s tests -p test_preview_ui.py -v`
- `py -3.12 -B -m unittest discover -s tests -p test_display_ownership.py -v`
- `py -3.12 -B -m unittest discover -s tests -p test_hybrid_link.py -v`
- `py -3.12 -B -m unittest discover -s tests -p test_launcher_link.py -v`
- `py -3.12 -B -m unittest discover -s tests -p test_mix_local_controls.py -v`
- 设置 `MIXOS_TEST_MATERIAL_ICONS=1` 后运行 `test_material_nav_icons.py`，校验官方字体、码点、A8/PNG/头文件、许可证、确定性生成及原字体未修改。

主机测试验证逻辑和像素，不证明真实桌面已部署、硬件切换已电气验收或关机后能重新启动。

2026-09-26 本次实际运行：`test_preview_ui` 29/30 通过；`test_display_ownership` 7/7、`test_voice_routing` 1/1、`test_mix_local_controls` 33/33、`test_hybrid_link` 8/8、`test_launcher_link` 9/9、启用真实字体的 `test_material_nav_icons` 16/16 均通过。去重后共 104 项，103 项通过。唯一失败是严格 C 语法检查在并行修改的 `native_draw()` 中遇到 `if(other_height>height)height=other_height;count=2;` 的 `-Werror=misleading-indentation`，属于本项约定不修改的原生应用绘制区域，需该区域修复后重跑语法检查。导航生成器 `--check` 和相关文件 `git diff --check` 通过。

### 2026-09-26 本地回归结果

- `test_preview_ui.py`：29 项中 28 项通过；新增桌面流程、弹窗像素和点击边界、旧导航/设置/应用中心场景均通过。
- 唯一失败为严格 C 语法检查：共享 `mix_ui.c` 的 `native_draw()` 中 `if(other_height>height)height=other_height;count=2;` 触发 `-Werror=misleading-indentation`。该行位于并行实现的翻译绘制区域，本次按边界保留，需对应实现将无条件 `count=2;` 独立成行后复验。
- `test_display_ownership`、`test_hybrid_link`、`test_launcher_link`、`test_mix_local_controls` 合计 57 项通过，无跳过。
- 启用真实字体来源的 `test_material_nav_icons.py`：16 项通过，无跳过；原有三图标摘要保持不变，新增 swap_horiz 1824 字节。
- 本次没有 SSH、依赖安装、刷机、完整固件构建或实际关机。
