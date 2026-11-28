# 真实生产 UI 主机截图与回归

从项目根目录在 PowerShell 执行：

```powershell
$env:MIXOS_WSL_DISTRO = 'Ubuntu-22.04'
$env:MIXOS_HOST_CC = 'clang'
py -3 tests/render_ui_feedback_r6.py --strict-layout
```

默认读取仓库内置 `firmware/esp32s3/fonts/MiSans-Normal-gb2312.ttf`（不存在时回退 `build/font/MiSans-Normal-gb2312.ttf`）和 `build/host-freetype/libfreetyped.a`。Windows 通过 `tests/_support.py` 使用 WSL；机器相关覆盖参数为 `MIXOS_WSL_DISTRO`、`MIXOS_WSL_USER`、`MIXOS_HOST_CC`。缺少字体或 FreeType 静态库直接报错，不下载依赖、不连接设备、不构建固件。

## 输出

默认目录为 `build/ui-feedback-r6-preview`。

- `home-zh.png`、`home-awake.png`：中文四选项首页，以及实体键睡眠后直接唤醒的首页。
- `sleep-no-render`：无图片的检查场景。锁定暗屏期间无绘制、无字体加载、无面板提交，触摸和上滑均不能唤醒。
- `settings-{appearance,display,input,network,power,device,system,about}-{cold,body-refresh}.png`：八个固定设置页的冷绘制及正文刷新。当前设置页没有滚动，不再使用旧侧栏或上下滚动布局的诊断边界。
- 图片场景对应原始小端 `1024×768 RGB565` 文件。
- `scenes.jsonl`：逐场景主机耗时、FreeType 调用计数、文字位置及真实字形 alpha 边界。
- `summary.json`：汇总、源文件 SHA-256、图片摘要、`fixed_page_regression` 触摸像素一致性结果及主机限制。
- `run.log`：主机执行原始输出。

工具不再生成锁屏图案、滑动解锁或回弹截图。旧输出目录里已有的历史图片不会被自动删除，也不会纳入新报告；可用 `--out` 指定独立输出目录。

`--font` 可指定字体输入。`--skip-images` 跳过 PNG 编码，仍保存原始 RGB565 图片场景，执行完整布局和固定页触摸检查。`--no-sanitize` 仅用于另行记录无 sanitizer 的主机耗时。默认启用 AddressSanitizer、UndefinedBehaviorSanitizer 和 `-Wall -Wextra -Werror`。脚本名保留 `r6` 以兼容入口，实际验证当前工作区源码。

## 真实性与限制

`ui_feedback_real_harness.c` 直接包含生产 `mix_ui.c`，链接生产 `ttf_font.c`、`mix_terminal.c` 和现有 FreeType 库。平台替身仅提供固定示例遥测、网络和应用目录、电池历史、NVS、面板提交和可控时钟。

PNG 编码只扩展生产 RGB565 像素并压缩，不使用 Pillow/fontTools 绘字、重排文字或另画界面。网络、电量及底栏构建标识 `12345678` 是测试夹具，不是设备数据。

主机时间包含生产 UI 绘制及真实 FreeType 调用，但面板提交没有硬件等待；不代表 RGB 总线、PSRAM 或实体 LCD 帧率。

## 检查

- 生产 UI 只申请一个 `1,572,864` 字节帧缓冲，保护字节必须不变。参考图像和模拟面板存储只存在于主机测试，不属于生产分配。
- 睡眠不运行绘图或字体查询；触摸不唤醒，也不新增 STOP。第二次实体键建立 STOP 关闭屏障并直接绘制 `PAGE_HOME`；STOP 被取走且收到新空闲状态后解除输入屏障，正文像素与睡眠前首页一致，没有中间锁屏。
- Linux 入口使用 Google 官方 Material Symbols Rounded 的 `terminal` A8（逐像素 8 位覆盖率）：与其他首页图标同源，固定轴一致、70px em，只裁透明边界、不缩放。`linux-native-a8` 场景在 12 主题及四种传入尺寸下逐像素比对，不允许位图缩放或运行时字体查询；源文件摘要包含 `mix_linux_icon.h`。来源及 Apache-2.0 许可见 `docs/LINUX_ICON.md`。
- 八个设置页 × 中英双语 × 12 主题，共 192 组；每组执行两次双向拖动，确认零滚动及零行复用。每帧比较实际画布、完整生产重绘参考和已提交的模拟面板像素。
- 网络、供电历史、通知和调节浮层等变化仍通过真实 UI 入口触发，验证正文／底栏刷新后像素一致。
- 普通及延后批量矩形替身检查边界与提交批次数。两个硬件驱动缓冲的生命周期仍由独立 `test_mix_present.py` 覆盖。
- 每个设置页重建字体缓存记录冷绘制，再完整重绘 20 次；预热后 FreeType 字形加载和尺寸切换应为零。
- 正文刷新后，正文和底栏哈希保持预期一致。
- 完全离屏的文字和图标不产生字体查询、宽度计算或栅格化。
- 真实字形 alpha 边界用于检查水平溢出和文字包围盒重叠候选；固定设置页使用当前整页内容边界，而非已废弃侧栏边界。
- 覆盖率至少 250 的字形像素必须保留准确前景色；故意破坏一个像素的自测验证检测器有效。
- 检查 UTF-8 码点完整性及生产字形 advance 与绘制返回宽度的一致性。

包围盒重叠是候选问题，不代表非零 alpha 逐像素相交。视口裁剪另记为 `viewport_cut`。图片布局诊断使用指定中文场景；逐帧触摸像素等价性覆盖两种语言和 12 个主题。工具不宣称穷尽文字与图标间距、极端遥测组合或实体显示效果。

`--strict-layout` 对水平越界、文字包围盒相交、实心字形像素被覆盖或缺字返回 1，仍保留报告。编译、断言或 sanitizer 故障始终失败。编译／运行期间源文件变化返回 2，须在修改完成后重跑。实体键关闭 ACK 屏障、跨睡眠接触隔离、计时回绕及暗屏绘图失败恢复由 `test_preview_ui.py` 的真实 UI C 回归补充覆盖。
