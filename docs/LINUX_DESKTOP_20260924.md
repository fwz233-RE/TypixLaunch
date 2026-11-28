# 2026-09-24 真实 Linux 图形入口部署

## 用户需求与修正

Linux 应用列表应列实际桌面终端、浏览器、文件管理器等，点击后由 Linux 接管屏幕与输入。首页已有的笔记/翻译不是这个入口的替代品。旧生产目录自动注入 notes/translate，并以 terminal mode=0 发送，导致仍在 ESP 终端界面显示；旧 graphical backend 也未在目标机配置。

本次只改 Linux 主机服务、图形会话和必要授权，未再次刷写 ESP、bootloader、分区表、字体或键盘。15:07 已部署的 ESP 应用版本保持不变。

## 已实际部署

- 目标：pi@192.168.1.22，typixdeck，CM5 Rev 1.0，Debian 13，kernel 6.18.44-dwc2fix+。
- 约 16:49（UTC+8）部署完成。包：`build/deploy/linux-desktop-20260924/stage-v2`；远端 `/home/pi/mixos-desktop-stage-v2`。
- 原件备份：`/var/lib/mixos-hybrid-repair/desktop-20260924-v2`。
- 实际安装回执和独立哈希检查：`build/deploy/linux-desktop-20260924/deployment-receipt-v2.json`，由目标机导出并 SCP 取回。
- 13 个已安装 daemon 模块和 6 个配置文件的 SHA256 全部与回执相符。
- live generation：3796992686。
- 实际菜单五项、全部 mode=1：Chromium、Foot、LXTerminal、Mousepad、PCManFM。没有 notes、translate 或 weston-flower。
- mixosd active/running，ExecMainStatus=0，NRestarts=0，Delegate=yes，NoNewPrivileges=no；进程仍为普通 pi 用户。
- 首页旧 notes/translate/shell 解析入口保留。

首次 v1 安装因 uinput 只有静态 `/dev` 节点、内核模块尚未加载，无法触发对应 udev sysfs 事件而失败。安装器自动恢复全部文件和服务；v2 的原件哈希证实恢复到此前生产版本。修正为加载固定 `uinput` 模块并使用 owner-only static-node udev 规则后部署成功。没有为了通过检查而绕过权限或放宽退出屏障。

## 图形、输入与关闭

- Weston 14.0.2，原生 DRM + pixman + kiosk；稳定 DPI 路径指向 drm-rp1-dpi，DPI-1，1024×768。未改内核、设备树、输出时序或 boot target。
- 通过独立 D-Bus、专用 XDG 配置目录隔离图形会话。Chromium 使用独立持久 profile，Wayland 模式，未关闭沙箱。
- Foot 启动真实 `/bin/sh`；LXTerminal 加 `--no-remote --command=/bin/sh`；PCManFM 使用专用 profile；Mousepad 加 `--disable-server`。
- OPEN 在 Linux 侧准备真实窗口，要求 configure/ack、非空 buffer、commit 和 compositor frame callback，再冻结整个受管进程控制组并回复 OPENED。
- CLAIM 仅在 ESP 交出硬件后解冻并绑定已确认的 GT911；再次校验对应 LCD、键盘及触摸能力后才回复 CLAIMED。
- 触摸 bind/unbind 均为非阻塞子进程。root 授权仅允许两个固定 helper 命令，并有 root timeout；不允许任意路径、I2C 扫描、MUX/GPIO 操作。
- 退出先完成触摸解绑，再用 cgroup.kill 结束包括 setsid shell、浏览器、D-Bus 后代在内的本次会话，确认 populated=0/目录移除后才回复成功。
- 特权操作超时会保留不确定状态，不能通过重新读取“无驱动”假装清理完成。USB 重连仍保留同一 supervisor 和屏障。
- /dev/uinput 仅普通服务用户 pi 可写；未更改 STM32 HID 行为。

## 实机证据

1. 五个程序分别在实际 Weston/DPI-1 上生成原生 Wayland 顶层窗口。完整参数、configure/attach/commit 证据及无后代残留的清理记录见 `build/deploy/linux-desktop-20260924/smoke_apps_results.md`。
2. 对实际已安装 `DisplaySupervisor` 的委托服务冒烟测试成功：Foot 在 0.450817 秒到 ready；收到服务器 frame done；会话已冻结；解冻后的 DPI-1 1024×768 + keyboard 探针通过；虚拟键盘真实存在；退出回 idle 且会话 cgroup 已移除。见 `smoke-supervisor-result.json`。
3. 固定触摸 helper 的免密授权和幂等 unbind 成功（当时没有图形应用占用）；随后服务仍健康。未测试在 Linux 实际持有 MUX 时的 bind。

## 回归测试

- Windows：`test_hybrid*.py` 166 项通过（4 项平台跳过）；`test_desktop_catalog.py` 31 项通过（2 项平台跳过）。
- WSL Ubuntu：上述 166 + 31 项全部通过，无跳过。
- 旧 Linux 主机协议：`test_linux.py` 71 项通过（3 项平台跳过）。
- 期间一次并行跑两套共用 C 构建目录的测试出现 Text file busy；已改串行重跑通过。
- 目录符号链接测试先前 Windows mock 不覆盖 Linux dir_fd 读取，已改成 Linux 真实符号链接并重跑通过；未放宽生产检查。

## 尚未完成的实物验收

本次 SSH 冒烟没有切换 MUX、没有打开串口伪造 ESP 请求，也没有物理观察屏幕。因此不能把窗口生成证据等同于“点击已经成功切屏”。

需要在设备上退出旧列表、重新进入 Linux，点击 Foot 或 LXTerminal：

1. 验证屏幕确实从 ESP 切到原生 Linux 终端，且键盘可输入。
2. 验证 GT911 触摸真实可用；日志应出现 Linux display and keyboard/touch claimed。
3. 验证最左方块键返回 ESP Linux 应用列表，无残留进程、无卡住黑屏。
4. 分别启动浏览器、文件管理器和编辑器，检查返回与再次进入。

在这四项完成前，完整硬件交接验收状态为 pending，不声明全部功能完成。
