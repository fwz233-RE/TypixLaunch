# ESP 混合架构 UI 实现

## 范围与接口

实现位于 `firmware/esp32s3/main/mix_ui.c`、`mix_ui.h`，使用 `mix_apps.h` 的只读应用目录接口与 `mix_view.h` 的动作／状态定义。UI 不直接启动 Linux 命令，不控制 LCD 多路复用器、背光或 Linux 电源，不增加帧缓冲。启动仍为未锁定、亮屏的主页。

主页第三张卡片为 **Linux 应用 / Linux apps**，进入 `PAGE_APP_CENTER`。旧数值 2 保留为 `MIX_APP_CENTER`，兼容别名 `MIX_APP_AGENT` 不再作为应用启动请求发送。

第三张卡片使用 `mix_linux_icon.h` 中 Google 官方 Material Symbols Rounded 的 `terminal`（U+EB8E），与实时翻译、笔记和设置来自同一个官方图标库。固定轴为 FILL0/wght400/GRAD0/opsz24，按相同 70px em 生成 A8，再由 `icon_alpha()` 原尺寸居中绘制，不手绘、不缩放、不依赖设备字体中的新码点。编译期断言约束其字号与其他首页图标一致。其他卡片绘制路径不变，来源及 Apache-2.0 许可见 `docs/LINUX_ICON.md`。

## 应用中心

- 最多读取 `MIX_APPS_MAX`（128）项，按 4×3 矩形网格排列，每页最多 12 项；页面左上角不再重复绘制“Linux 应用”，底部栏标题保留，网格位置不变。
- 上一页／下一页按钮之间居中显示页码圆点，直径 12 像素、中心间距 24 像素，当前页使用主题强调色，其余使用次要文字色。单页显示一个高亮圆点，128 项最多显示 11 个圆点；空目录及加载／离线／错误状态不显示圆点。圆点不响应触摸，原右上角数字分页移除。
- 本地复制显示条目与同次读取的 generation；仅在重绘目录内容时一起更新。尚未重绘的新目录不会改变用户当前选择所携带的 generation。
- 触摸在有效抬起时执行；移动超过 12 像素、触摸取消、列表替换均取消原接触。矩形单元格之间的间隙不响应触摸。
- 键盘：方向键移动焦点，Tab 顺序切换 12 项，1–9 选焦点，Enter／空格打开，PageUp／PageDown 或 `[`／`]` 翻页，Escape 返回主页。翻页后焦点回到本页首项；每次进入应用中心自动请求刷新，翻页、重绘和 R 不另行刷新。
- 加载、空目录、离线、错误各自显示明确状态。刷新只排入 `MIX_ACTION_APPS_REFRESH`。
- 打开只排入一次 `MIX_ACTION_REGISTERED_OPEN`：`value` 为目录全局索引，`generation` 为显示快照的代际编号。通信层负责拒绝过期编号。

## 设置页面

设置主页左上角不再重复显示“设置”，八个分类卡片与触摸位置保持不变。各设置子页保留原标题，主页和子页均保留底部状态／导航栏。

## 动态应用与返回

`PAGE_APP` + `MIX_APP_DYNAMIC` 保存所选条目的标题、模式、尺寸及 generation。

终端模式按所选尺寸绘制，限制在现有终端最大网格内。仅当终端属于动态应用、generation 匹配、Linux 在线、`terminal_open=true`、`app_closing=false`、模式为终端且没有 Linux 显示请求时允许输入与终端绘制。`app_busy` 包含开启、正常运行、关闭及排队替换，因此正常运行终端仍为 `app_busy=true`，不能用它拒绝终端就绪或绘制；仅关闭屏障使用 `!app_busy` 确认会话完全结束。

Linux 显示模式始终绘制等待界面，不绘制或清理终端行。实际 LCD 所有权切换由主循环负责。

动态应用的返回、Home 和 `mix_ui_app_center()` 请求一次 `MIX_ACTION_APP_STOP`；传入本地 UI 的 Escape／Ctrl+Q 也可取消等待页。已经直接交给终端的普通按键仍由应用处理。UI 保持应用等待页，直到主循环已取走 STOP 动作且后续状态为 `!view.app_busy`，才返回应用中心；不会再发送旧式 `TERMINAL_CLOSE`。动作队列满时保留停止意图，在可排队后发送，发送后不重复。

应用中心的 Home 返回主页。翻译和笔记仍保留原 `APP_BACK` 层级返回，主循环按既有约定向笔记发送 Ctrl+Q，向翻译发送 Escape；没有替换成动态应用停止策略。

## 实体键睡眠与首页唤醒

- 首次实体锁屏键：`locked=true`、`display_awake=false`，取消原页面意图并选中四选项 `PAGE_HOME`，不为正在运行的应用新增 STOP；通信层继续执行既有 30／60 秒终端延迟关闭策略。
- 第二次实体键：`locked=false`、`display_awake=true`，建立关闭屏障并排入一次 `MIX_ACTION_APP_STOP`（已有待完成 STOP 时复用），直接完整绘制首页。不存在锁屏页面、MixOS 锁屏图案、上滑解锁、触摸唤醒或锁屏反馈动画；旧会话不会成为唤醒目标。
- 清空旧动作、确认框、密码、SSID、显示密码状态和反馈提示，取消接触、启动及淡入淡出动画。锁定期间触摸不唤醒，跨睡眠／唤醒的持续接触必须先收到真实抬起，再接收新手势；通信失败的接触隔离状态不被实体键清除。
- 锁定时只允许 `MIX_ACTION_APP_STOP` 排入／取出。清除旧 OPEN 等动作，但保留此前已请求的关闭：未取走的 STOP／显式终端关闭合并成一次 STOP，已取走的可靠 STOP 保留等待状态，队列满时的停止意图继续重试。普通睡眠本身不创建关闭屏障；唤醒或保留既有关闭时，必须 STOP 已取走且收到新 `!app_busy` 才解除首页输入屏障，旧 `terminal_open=false` 或 `app_closing=false` 本身不足以解除。
- 暗屏不绘制页面、状态栏或终端，不运行快速刷新。保留真实提交健康状态；如果首次提交尚未成功或此前绘图失败，暗屏 tick 只提交全黑整帧恢复健康，失败继续报告真实错误。唤醒时使全帧健康失效，直到首页完整提交成功，主循环再开放背光，避免暴露旧应用帧。
- 电源设置仍提供 30／60 秒偏好，默认 30；保存为 `mixui/lock_delay`。`mix_ui_locked_since()` 不因触摸变化，支持计时回绕；电源休眠／唤醒由主循环和通信层执行，应用恢复必须取消。

## 主循环需要的接点

1. 分派 `APPS_REFRESH` 到 `mix_link_apps_refresh()`。
2. 分派 `REGISTERED_OPEN` 到 `mix_link_open_registered((unsigned)a.value, a.generation)`。
3. 分派 `APP_STOP` 到通信层可靠停止流程；Linux 持有 LCD 时可由显示所有权流程衔接 STOP／RELEASE，但不可丢弃 UI 的停止意图。
4. 每次及时传入 `app_busy`、`app_closing`、`linux_display`、`app_mode`、`app_generation`，不要仅按一秒遥测周期更新它们。
5. Linux 画面中的物理方形键调用 `mix_ui_app_center()`；在 UI 侧调用 `mix_ui_home_toggle()`。
6. LCD 返回 ESP 后调用 `mix_ui_display_resume()`，再调用 tick。此函数只取消借用画布、标记终端脏行及全屏重绘，不进行硬件操作；主循环负责允许 ESP 重新提交画面。
7. 根据 `mix_ui_locked()`、`mix_ui_display_awake()`、`mix_ui_locked_since()` 与延时 getter 维护硬件及 Linux 电源状态。UI 不直接调用 `mix_link_set_locked()`。首次锁定保留通信层的终端延迟关闭；唤醒按“保持背光关闭 → `mix_link_stop_app()` → `mix_ui_lock_key()` → 同步通信层锁定状态”的顺序，在协议解锁前清除原 session 的自动恢复和排队启动意图，不能在首页后台重新 OPEN。UI 随后发出的 STOP 必须可幂等处理。
8. 转发终端键盘数据前查询 `mix_ui_terminal_visible()`，锁定、等待、模式不符或 generation 不匹配时均为 false。
9. 即使暗屏或正在交还 LCD，也必须执行 UI 发出的 `APP_STOP` 对所有 session 的可靠关闭／取消恢复语义；不能仅取走后丢弃。分派后立即更新 `view.app_busy`，避免把旧空闲快照误认作关闭 ACK。唤醒首页只改变画面，不绕过此屏障。
10. 背光仅在新的首页全帧成功后亮起。暗屏无页面绘制是正常状态；显示所有权恢复时可保持背光关闭等待唤醒提交，不应要求锁屏动画制造帧。

## 主机验证

使用 Windows Python 启动器与 clang：

`py -3 -m unittest discover -s tests -p test_preview_ui.py -v`

测试直接编译真实 UI／终端 C 代码，替身仅覆盖面板、时钟、NVS、字形及通信状态。Windows 使用 `tests/_support.py` 经 WSL 编译运行，避免因为 Windows PATH 缺少 clang 而跳过真实 C 测试；可设 `MIXOS_WSL_DISTRO=Ubuntu-22.04`、`MIXOS_HOST_CC=clang`。

覆盖 0–128 项目录、每页 12 项、最多 11 个圆点的实际像素、高亮与边界，空目录／单页／多页、目录缩小后的页码夹取、指示点触摸无动作，以及 12 主题／中英双语的重复标题移除、子页标题与底部栏保留。原有测试继续覆盖 generation 竞争、动态终端和 Linux 显示隔离、STOP 排队／取走／ACK 各阶段及满队列停止意图跨睡眠保留、锁定秘密清除、睡眠触摸及跨唤醒接触隔离、四个应用过渡阶段取消、首页直接唤醒、旧 OPEN 丢弃、重复锁定不重复 STOP、30／60 秒偏好及普通睡眠不提前新增 STOP、计时回绕、暗屏首帧及失败恢复、唤醒首帧失败重试、MUX 返回重绘，以及原设置／终端回归。Linux 入口覆盖 12 主题、中英双语与按下状态的原尺寸 A8 像素比对，以及传入不同尺寸和字体不可用时仍无缩放、无字体依赖。静态测试同时断言锁屏画面与手势状态机符号已移除。

本轮在 WSL Ubuntu-22.04 使用 `python3 -m unittest discover -s tests -p test_preview_ui.py -v` 验证，主机 UI 套件 **27 项全部通过**。动态应用原本普通返回的 OPEN→STOP 顺序、满队列重试及 `!app_busy` ACK 屏障继续覆盖；睡眠流程另行验证首页可见但关闭完成前不可启动应用。

测试不会修改设备、控制 LCD 硬件或刷写固件。真实字体工具 `tests/render_ui_feedback_r6.py` 验证当前生产源码的睡眠零绘制／首页唤醒和八个固定设置页，不再生成锁屏截图；主机像素测试不等于实体 LCD 验证。
