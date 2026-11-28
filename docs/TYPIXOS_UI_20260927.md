# TypixOS 1.0.0：按钮反馈、确认弹窗与 Linux 桌面输入

## 修改范围

外显产品名为 `TypixOS`，版本保持 `1.0.0`。项目目录、`mixosd` 服务、USB 协议、应用 ID、构建产物内部名称保持兼容，不重命名。

### ESP 界面

- 应用列表与实时翻译的上一页、下一页使用相同的按下状态层，在抬手执行前立即提交到显示缓冲区。
- 禁用的翻页按钮不高亮；拖出、超过触摸容差、触摸取消、内容版本改变不会错误执行旧目标。
- 设置按钮沿用现有布局，仅实际按钮接触触发内容区域反馈；空白区域拖动仍不产生持续重绘。
- 确认弹窗使用 Material 3 的 `surface-container-high`、`on-surface`、`on-surface-variant` 与 `primary` 文字按钮角色。背景为 32% 黑色遮罩，容器为 28dp 圆角、24dp 内边距，使用 headline-small/body-medium/label-large 字体角色。
- 操作按钮的触摸区保持 48dp；按下只显示状态，抬起且仍为同一有效目标时才确认。取消、滑出、丢失触摸和忙碌状态不批准操作。键盘 Enter/Escape 保持原行为。
- 每次完整重绘从原始页面重新叠加遮罩，避免反复变暗。关闭弹窗恢复背景布局和像素，提示浮层不会覆盖确认弹窗。
- 这些颜色来自项目已有的 12 组手工主题，使用官方角色与布局规则，不声明使用官方 HCT 动态配色生成算法。

官方依据：

- [Google Material Web dialog tokens](https://github.com/material-components/material-web/blob/main/tokens/_md-comp-dialog.scss)：操作区使用标准文字按钮。
- [Google Material Web dialog token values](https://github.com/material-components/material-web/blob/main/tokens/versions/v0_192/_md-comp-dialog.scss)：容器与文字的颜色、形状、字体角色。

### Linux 顶栏

实机为 Weston 14.0.2。原顶栏图标尺寸：终端 24×24，文件管理器、Chromium、Mousepad 各 48×48，RetroArch 256×256。

[Weston 14 desktop-shell.c](https://raw.githubusercontent.com/wayland-mirror/weston/14.0/clients/desktop-shell.c) 对横向面板及启动器使用固定的逻辑尺寸，却直接按 PNG 原始尺寸绘制。单独改变输出缩放无法修复原图大于按钮间隔的问题。

安装器将五张顶栏专用副本等比例缩小并居中至透明的 24×24 PNG，输出到 `/usr/local/share/mixos/weston-icons/`。保留包原图、应用列表图标、桌面 `scale=2`、浏览器独立配置与文件管理器 `mixos-desktop-v3`。生成图标纳入备份、哈希核验和失败回滚。

### 双指右键

原实现已有双指右键分支，但有可复现的时间与多点帧边界缺陷；不能仅凭源码认定用户实机问题的唯一原因。

- 使用内核单调时钟事件时间判定 350ms 轻点，避免处理队列延迟影响短按/长按判断。
- 整个接触期间保留最大同时触点数，等所有手指抬起后发出一次完整右键按下/释放；支持错峰落指、抬指。
- 移动、第三指、首次抬指后重新落指、重复标识、事件丢失和取消不会退化成错误的左键或右键。
- 保留单指左键与 0.45 倍移动速度，不新增滚轮或按住拖拽。
- 前提是 Goodix 的 Type-B 输入帧确实同时报告两个不同触点，且 Linux 已取得触屏所有权；单点报文不能可靠推断双指。

## 已完成验证

- Windows 上固件界面、原生应用界面、显示所有权、发布校验：75 项通过。
- 离线预览：20 组通过，包含 240 种页面/主题/语言/场景渲染组合。
- Windows 上桌面配置、触摸板、输入、显示与触摸所有权：177 项通过，6 项平台相关测试跳过；随后使用 WSL Python 3.10 标准库补跑相同测试集，183 项全部通过。测试夹具已兼容 Python 3.10。
- 目标机安装后隔离运行触摸板测试：40 项通过；五张顶栏图标均为 24×24，配置路径和触摸板源文件 SHA256 一致。
- 对比上一份已确认构建，除 `main.c`、`mix_ui.c`、`mix_view.h` 外的 51 份主组件输入及本地组件保持一致。

## 部署记录

- 顶栏修复已安装，备份：`/var/lib/mixos-hybrid-repair/extras-20260926-typixos-panel-v4`。
- 触摸板修复已安装，备份：`/var/lib/mixos-hybrid-repair/typixos-ui-20260927-touchpad`。
- 触摸板旧 SHA256：`7a0aa68ec255f25e0f7c65f9901ebcabc501e79ed3e916bcb7c6179c03a07d00`。
- 触摸板新 SHA256：`eb84b98398d35e3ba6fe6287ad30e3dab9c2bb02ebafb151230a9e4e3cba8c30`。
- 本地部署记录：`build/deploy/typixos-ui-20260927/`。

## ESP 发布与 OTA 回执

- 发布包：`build/releases/typixos-ui-1.0.0-20260927/`。
- 构建报告：`build/typixos-ui-20260927-report/`。
- 应用镜像：969104 字节，嵌入版本 `1.0.0`、外显字符串 `TypixOS 1.0.0`。
- App SHA256：`3030615d421ca320ace8498adc49ccd3bc81b49cd8237fff9fd40ce3e496cd8a`。
- ELF SHA256：`c8a1cf53cb98e2368d187c303df335548af4159dabcc232d570aeadd3d035394`。
- OTA job：`6f597c6c48654a5a910e905770f6c8c5`。
- 回执：`build/deploy/mixos-ota-20260926-163021-15f7be50.json`。
- 结果：`complete`，运行与启动槽均为 `ota_0`，`image_state=2 (VALID)`，`phase=confirmed`，实际文件和 ELF 哈希一致，5 次心跳跨越约 8.03 秒。
- Linux 服务由更新任务停止并恢复为 `active`，因此新触摸板模块随服务重新加载。
- 更新后的独立桌面诊断：首帧约 0.98 秒，文件管理器窗口 500×337；首帧后持续运行 4 秒并完成清理。该诊断没有取得物理 LCD/Goodix 所有权。
- 最终服务状态为 `active/running`、`NRestarts=0`；再次运行目标机 40 项触摸板测试通过，图标尺寸和源文件摘要复核通过。
- 仅更新 ESP 应用，不刷写 bootloader、分区表、字体或键盘固件。

软件测试、源文件摘要和窗口首帧诊断均不等同于实体屏幕或真人双指手势验收。
