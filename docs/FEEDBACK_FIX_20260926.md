# 2026-09-26 反馈修复与实际刷写

## 发布结果

新发布包 `build/releases/feedback-fix-20260926-2028` 已单次 OTA 刷入。2026-09-26 20:29（UTC+8）获得持久化完成回执：

- job：`9aafbcfc54f443678059235445a28f36`。
- state：`complete`；firmware：`confirmed`；image_state：2（VALID）。
- running/boot slot：`ota_1`；boot_id：407378225。
- 应用：967600 字节；SHA-256 `e9d76d45000ccfb028dda8a4d6fc308e1344b6ca0b4a4df123e0599ca24a326a`。
- ELF SHA-256：`e6be810d491e905e194db1d58807d72651ab7f37d09437bb60f2339fc77b9d3a`。
- actual_file_verified：true；设备健康确认通过；mixosd restored/active。
- 本地权威回执：`build/deploy/mixos-ota-20260926-122729-d61ab31d.json`。
- 远程发布目录：`/home/pi/mixos-ota-20260926-122729-d61ab31d`。

本次只更新 ESP 应用分区，没有刷写 bootloader、分区表、字体分区或键盘固件。既有发布包和大量未提交改动均保留。

## Linux 配置修复

实机读取确认：Weston desktop 配置并非空文件，其背景明确为 `0xff11151c`，输出 scale=2，1024×768 面板只有512×384逻辑工作区域；Chromium 同时强制1.75倍客户端缩放和512×340初始窗口。此前只证明窗口可以提交首帧，不能证明其全屏体验合格。

- 目录同时存在 Debian `com.libretro.retroarch` 默认入口和带 `/etc/mixos/retroarch.cfg` 的受管入口。仅当精确受信受管入口存在时隐藏精确重复入口，不合成入口、不放宽可执行文件或桌面记录信任校验。
- 精确 Chromium 入口使用独立的 root-owned `/etc/mixos/weston-browser.ini`：输出scale=1、kiosk-shell全屏；去掉强制1.75倍缩放和小窗口参数，保留沙箱与Wayland输入法。
- 桌面独立配置采用scale=1、浅色背景和高对比度顶部启动栏，保留普通多窗口桌面。PCManFM使用新的专用 `mixos-desktop-v2` profile，初始900×600内容尺寸，避免覆盖旧profile或用户后续设置。
- 普通单应用 `/etc/mixos/weston.ini` 的scale=2与内容哈希保持不变。Doom、RetroArch、其他应用不会被统一改为更小的控件。
- 没有新增软件包安装；沿用上一轮已安装并校验的39个包、Fcitx5/Rime和0.45倍触摸板位移配置。

Linux部署由单次systemd worker执行，先创建独立备份，逐项摘要验证，失败可恢复，不重试未知状态apply。回执：`build/deploy/mixos-feedback-20260926-2020-linux.json`。原始备份 `/home/pi/typix-before-mixos-feedback-20260926-2020/installed.tar.gz`，SHA-256 `ba3013eaa7686a803e79f65891379c31a2f62e0bb8b1bd16a7d32ca4b8d78893`。先前1914备份只读检查确认不存在，没有覆盖它。

## 原生界面修复

- 笔记光标以500ms本地计时闪烁，普通快照更新不重置闪烁周期；真实光标/正文变化恢复亮相。
- 中文/EN胶囊按实际字形居中；有效按下和松开才发送已有Shift+Space输入法切换序列。拖动、取消、旧revision和旧viewport不触发。
- 候选文字32px、候选行44px，10行正文终点504px，候选区508px起，避免重叠。
- 标题分隔线覆盖全屏；正文和最近笔记溢出显示右侧细滚动条，比例运算使用64位中间值并裁剪输入范围。
- 保留逐字自动保存、候选点击、Alt+Space听写、正文点选和方向键微调。
- 翻译只在空页显示实体Space/Enter录音提示，内容页没有常驻提示。每卡原文和译文，宽768px，字号36/28px；中文靠左、英文靠右，尾部指向来源外侧。
- 发言顺序严格按每页最多一中一英分组，同方连续发言另起页。四种用户指定序列、长文不等长续页、切换录音语言保留前轮、流式历史浏览均有回归测试。
- 新一轮较短而前一轮较长时，默认定位到包含新一轮的页，而不是只有上一轮续文的最后一页。
- 保留旧协议协商、512字节帧、8192字节快照与session校验。

## 21:04 桌面左上角布局修复

照片显示的剩余问题来自桌面专用 Weston 配置使用 `scale=1`：在 1024×768、3.2 英寸 LCD 上，顶部面板和左上角启动器图标过小，文件管理器工具栏也显得拥挤。普通应用配置仍保持 `scale=2`。

本次仅修改 Linux 桌面：桌面配置恢复 `scale=2`，首次文件管理器配置改为独立的 `mixos-desktop-v3` profile，逻辑窗口约 `500×300`；没有覆盖之前的 `mixos-desktop-v2` 用户设置，也没有改 ESP 固件。

通过固定 IPv6 与主机密钥部署，原配置备份在设备的 `/var/lib/mixos-hybrid-repair/extras-20260926-desktop-layout-v3`。部署后重启 `mixosd.service`，实机诊断确认文件管理器窗口提交为 `500×337`，首帧约 `1.15s`，随后稳定运行4秒并完成清理；服务 `active/running`、`NRestarts=0`。本地回归为104 passed、6 skipped。

该诊断验证了 Weston 窗口和生命周期，不等于已经替代实体屏幕的最终视觉确认；请重新进入 Linux 桌面查看顶部左侧启动器是否已经变为较大的、可读的布局。

- Windows最终相关回归：368 passed，7 skipped。原生C界面和协议以Clang实际编译执行。
- WSL补验桌面/目录/输入/显示：118项通过；真实终端会话组22项通过。
- 本机WSL再次出现E_UNEXPECTED，经用户明确授权重启WSL后恢复目标构建；没有重启Linux手持设备。
- ESP-IDF交叉构建、源码/配置绑定发布校验、OTA dry-run均通过。构建仍有既存的misleading-indentation及Kconfig环境警告；没有宣称零警告。
- 字体文件本身摘要匹配；旧字体清单中的UI源码摘要早已不同，本轮未修改或伪造该历史清单，也没有重刷字体。
- 刷写前实机生产supervisor诊断确认RetroArch有效首帧、Chromium配置窗口1024×768、桌面文件管理器窗口900×637（含装饰）。
- 首次尝试 `weston-screenshooter --help` 未返回并超时，该尝试不能算截图验收；没有将临时debug选项部署到生产配置。
- 刷写后重新使用生产配置，三个应用都通过首帧、持续4秒无退出和完整清理检查。日志为 `build/deploy/feedback-display-stable-*.log`。
- 刷写后37个实际安装文件摘要全部匹配，CM5上的隔离原生/触摸板40项测试通过，mixosd active/running、NRestarts=0。记录为 `build/deploy/feedback-installed-verification.log`。
- 该核验初次长命令传输超时；改为有60秒上限的独立脚本后发现核验脚本未对 `.cfg` 归一化LF的误报。按安装器实际字节规则修正核验后37项全部匹配，没有为消除误报改写设备配置。
- 这些诊断没有CLAIM实体LCD或Goodix触摸。窗口尺寸/首帧正确不等于实体屏幕像素无黑边，也不等于物理按键、触摸、连续游戏和中文输入完整验收。最终仍需对照用户实体屏幕反馈。
