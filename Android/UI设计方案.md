# SplitPatch Android UI 改版记录

> 状态：方案 B「Material 3 风格单页 + 底部固定操作条」已实现，并在 API 37 模拟器上走完主要流程。
> 设计稿：[UI设计预览.html](UI设计预览.html) · [UI设计预览.png](UI设计预览.png)
> 模拟器截图：[界面预览.png](界面预览.png)（空闲 / 处理中 / 完成） · [界面预览-浅色.png](界面预览-浅色.png)
> 实现日期：2026-12-19

---

## 1. 为什么改

改版前的 `MainActivity.java` 把全部控件按一条长竖列铺在 `ScrollView` 里，主要问题有三个：

1. **日志把整页强制拉到底**：`log()` 每次追加都调用 `scroller.fullScroll(View.FOCUS_DOWN)`，处理中会不断把进度、状态、取消按钮顶出屏幕。
2. **主操作随内容滚走**：「开始拆分」夹在页面中间，不是固定操作条。
3. **状态没有独立呈现**：READY / RUNNING / DONE / ERROR 只换文字和按钮透明度，日志默认展开且等宽 11sp，完成后第一眼看到的是日志而不是结果。

改版目标：主操作永远可达；处理中永远看得到进度与取消；完成后首屏就是结果；日志按需展开。

---

## 2. 实现变更

| 文件 | 变更 |
|---|---|
| `MainActivity.java` | 重写 UI 搭建与状态渲染；保留 SAF 选文件、复制缓存、拆分线程、MediaStore 导出、分享等核心逻辑 |
| `Ui.java`（新增） | 轻量 Design Tokens + 控件工厂：深浅两套色板、圆角/按钮/开关/进度条 drawable、文本样式。仍只依赖平台 API，不引 AndroidX / Gradle |
| `AndroidManifest.xml` | 新增 `ACTION_VIEW` / `ACTION_SEND` 的 intent-filter（APK / ZIP 等），并设 `launchMode="singleTop"`，已有实例收到新文件时走 `onNewIntent` |
| `out/SplitPatch-Android.apk` | 用 `Android/build_apk.py` 重新构建、签名、校验后的安装包 |
| `界面预览.png` / `界面预览-浅色.png` | 更新为模拟器截图；README / README.en 同步 |
| `scripts/package_release.py` | 发版清单加入本次的设计说明、设计稿与浅色预览，确保 README 的链接在发布包里也有效（临时目录打包自检 21 项通过） |

`SplitCore.java` 的拆分/识别算法未动，只在 Android 的导出封装里补了取消检查（见第 7 节）。

---

## 3. 界面结构

```
┌──────────────────────────────────────┐
│ 🌿 SplitPatch                  ☾     │  固定顶栏：品牌 + 主题切换
│ 把 LSPatch / NPatch 集成包，拆成…     │
│ ①选包 ────── ②拆分 ────── ③结果      │  步骤条（当前步高亮）
├──────────────────────────────────────┤
│  ╭────────────────────────────────╮  │
│  │ 选包入口 / 已选文件卡           │  │  fileSlot
│  │ 导出选项（3 个 Switch + 说明） │  │  optionsSlot
│  │ 进度卡 / 错误卡 / 取消卡       │  │  progressSlot
│  │ 结果分组（原版 / 模块 / 注入 / 附加）│ resultsSlot
│  │ 运行日志折叠头 / 展开的日志滚动框│   │  logSlot
│  │ 底部说明                       │  │
│  ╰────────────────────────────────╯  │  ← ScrollView 内容区
├──────────────────────────────────────┤
│      [ 主按钮（随状态切换） ]          │  固定底部操作条
│      辅助说明小字                     │
└──────────────────────────────────────┘
```

顶栏和底部操作条不进入 `ScrollView`；四个内容槽位按状态显示 / 隐藏（`renderState()`）：

| 状态 | 内容区 | 底部操作条 |
|---|---|---|
| `EMPTY` 空闲 | 大虚线选包区、导出选项、日志 | 主按钮「选择安装包」 |
| `READING` 读取中 | 已选文件卡、读取进度卡；选项隐藏 | 禁用态「正在读取所选文件…」 |
| `READY` 已选好 | 已选文件卡（带「更换」）、导出选项 | 主按钮「开始拆分」 |
| `RUNNING` 拆分中 | 文件卡、进度卡（标题 + 百分比 + 进度条）、已出现的分组结果 | 固定全宽「取消本次拆分」（次按钮样式） |
| `CANCELLING` 取消中 | 进度卡标题换成「正在取消…」 | 禁用态「正在取消…」 |
| `DONE` 完成 | 成功横幅（含「打开下载目录」链接）、按类型分组的结果；文件和选项隐藏 | 「分享全部结果」+「再拆一个」 |
| `ERROR` 出错 | 错误卡（标题、原始错误信息、日志提示）；日志自动展开 | 「重新选择安装包」 |
| `CANCELLED` 已取消 | 取消提示卡；已导出的结果若存在仍可单独点按分享 | 「重新选择安装包」 |

状态切换只改状态字段再 `renderState()`，不再到处散落 `enableButton()` / `setText()`。进度回调只走 `setStatus()` → `updateProgressUi()`，不会重建整页，也不会碰主滚动位置。

### 3.1 几个具体细节

- **加载态不重建整页**：`tvProgressTitle` / `tvProgressPct` / `progressBar` 只在状态切换时创建，进度回调只改文本和进度值。
- **选包卡**：已选文件用图标徽标（按扩展名显示 APK / ZIP / …）+ 文件名（过长中间省略）+ 大小；READY 时右侧多一个「更换」。
- **结果分组**：`original` → 原版软件；`module` → 内置模块；`injected` → 注入组件；`extra` → 附加文件（manifest.json / 拆分报告.html）。每行有大小、条目数、SHA-256 前 16 位、CRC 芯片（「✓ 校验通过」/「✗ 校验未通过」有文字，不只靠颜色）与分享箭头；点击整行分享单个文件。
- **完成自动回顶**：进入 `DONE` 后 `smoothScrollTo(0,0)`，首屏就是成功横幅和第一组结果。
- **日志默认折叠**：折叠时只是一行卡片（48dp 高）；展开后放进固定高度 168dp 的独立 `ScrollView`，只在该框内滚动，且只在用户已位于日志底部时才跟随追加；出错时自动展开。
- **结果分组重建**只发生在 `addResult()` / 状态切换时，多次更新也不会影响页面滚动条。
- **搜索 / 编辑**：无输入框，所有小字说明和开关整行可点，点击区域满足 48dp 以上。

---

## 4. 视觉规范（Ui.java）

| Token | 深色 | 浅色 |
|---|---|---|
| bg | `#14161B` | `#F4F7F2` |
| bar | `#171A20` | `#FFFFFF` |
| card | `#1D2027` | `#FFFFFF` |
| outline | `#2C313B` | `#D3DDD5` |
| fg | `#E7EAF1` | `#17241D` |
| muted | `#9AA3B2` | `#4F6157` |
| primary / onPrimary | `#3AA98A` / `#0D1512` | `#1E7A5F` / `#FFFFFF` |
| primarySoft / accentText | `#193A32` / `#7EE0B8` | `#D9F0E4` / `#1A6550` |
| warn / danger | `#F0B455` / `#FF8A80` | `#855800` / `#B3261E` |

- 圆角：卡片 16dp、按钮 26dp 胶囊、图标徽标 10dp、成功/错误卡 14dp。
- 触控高度：主按钮 `minHeight 50dp`、选项行 `minHeight 52dp`、日志头 48dp、结果行 56dp。
- 字阶：10–13sp 辅助/正文，18sp 百分比，20sp 标题。
- 对比度（WCAG 公式计算）：深色 fg/card 13.5:1、muted/card 6.4:1；浅色 onPrimary/primary 5.2:1、muted/card 6.6:1、subtle/bg 4.8:1，正文与提示均 ≥ 4.5:1。
- 所有可点卡片/按钮用 `RippleDrawable`（圆角 mask 裁剪）+ `GradientDrawable` 做背景，不再有自绘背景无按压态的问题。
- 浅色 / 深色主题由右上角 ☾ / ☀ 切换，`SharedPreferences("splitpatch_ui").light` 记忆；切换时 `buildUi()` 整页重建，**保留**状态、结果、日志、选项开关和进度；处理中（READING / RUNNING / CANCELLING）禁用按钮，避免线程回调指向旧视图。
- 系统栏颜色随主题变化；浅色时设置 `SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | LIGHT_NAVIGATION_BAR` 深色图标。

---

## 5. 无障碍

- 选包入口、主题切换、文件「更换」、日志折叠头、结果行、「打开下载目录」都有 `contentDescription` 或明确文本。
- 结果行把「分享 + 分类 + 文件名 + 大小 + 校验结果 + 条目数」合成一句供 TalkBack 朗读；装饰性徽标 / 箭头 / CRC 芯片设 `IMPORTANT_FOR_ACCESSIBILITY_NO`，不重复读。
- 选项标题 + 说明作为内部 `Switch` 的 `contentDescription`；整行只是触控热区，不抢无障碍焦点。
- 日志折叠头的描述随日志条数、展开状态动态更新。
- 错误信息既有颜色标识，也有标题和正文；CRC 状态不靠颜色区分。

---

## 6. 从其他应用 / 文件管理器直达

`AndroidManifest.xml` 新增：

- `ACTION_VIEW`：`content:` / `file:` scheme + APK、ZIP、X-ZIP、OCTET-STREAM MIME；
- `ACTION_SEND`：同一组 MIME；
- Activity 设 `launchMode="singleTop"`，已有实例通过 `onNewIntent` 接收新文件（缺少它时，应用已在后台时再「用 SplitPatch 打开」不会刷新，已验证）；
- `handleIncomingIntent()` 读取 `getData()` 或 `EXTRA_STREAM`（+ ClipData 兜底），走与 SAF 相同的 `beginRead()`，仍使用临时 URI 授权，**没有新增任何权限**；
- 当前在 READING / RUNNING / CANCELLING 或 `busy` 时收到新文件会提示并忽略，避免两条任务争抢。

---

## 7. 顺手修正的两个旧问题（Android 端导出层）

1. **取消在导出阶段曾经不生效**：`SplitCore.split()` 结束后返回 `Result`，导出文件是 `MainActivity` 的循环，原来没有检查 `cancelFlag`。这次在导出循环每个文件前、`copyStream` 每读 64KB 时、manifest / report 导出之间都补上 `CancelledException` 检查；已创建的 MediaStore `IS_PENDING` 行会在 `IOException`（含取消）时 `delete()` 清理，低版本临时文件也会删除。
2. **导出进度曾被回调成 100%**：`copyStream` 收尾回调原先硬编码 100，实际多文件时应是整体进度。现改为 `SplitCore.progressPercent(doneBefore + written, total)`，进度条最后才自然到 100。

---

## 8. 验证记录

构建：`python Android/build_apk.py` → aapt2 compile/link、javac（4 个源文件）、d8、zipalign、apksigner sign/verify 全通过。
产物：`Android/out/SplitPatch-Android.apk`（461.0 KB，minSdk 26 / targetSdk 34，versionName 1.3.5 / versionCode 10）。

- Python 回归测试：`python -m pytest -q -p no:cacheprovider tests` → **76 passed**（本轮未改拆分核心）。
- API 37 模拟器（1080×2400）全流程：
  - 冷启动 → 空闲状态（底部「选择安装包」、日志折叠为一行、导出选项可见）；
  - `ACTION_VIEW` 送 content URI → 读取 → READY（28.02 MB · 已就绪，步骤条走到「拆分」）；
  - 打开 3 个 Switch → 开始拆分 → 结果 6 项：原版 1、内置模块 1、注入组件 2、附加文件 2；底部变「分享全部结果 / 再拆一个」；
  - 222.30 MB 大包 → 处理中 UI 截到视频帧（进度条填充约 53%，底部是「取消本次拆分」）→ 完成后确认 3 个文件；
  - 启动后 ~0.9s 点取消（当时已进入导出）→ 进入「已取消」卡，日志含取消记录，无半成品；再次选择同一文件可正常重来；
  - 浅色 / 深色切换：结果、状态、日志与进度保留，系统栏图标随主题变化；
  - 展开 / 收起日志：高度 168dp 的独立滚动区，展开 / 收起时主界面仍可操作；
  - 系统 SAF 文件选择器选中测试 APK → READY；
  - DONE 页点「打开下载目录」→ DocumentsUI 打开 `Download/SplitPatch`；
  - 应用在 DONE 状态再次收到 `ACTION_VIEW` → 重走读取 → READY（`singleTop` + `onNewIntent` 生效）；
  - `adb logcat` 无 `FATAL EXCEPTION`。

模拟器截图文件：
- `界面预览.png`：空闲 / 处理中（视频帧）/ 完成三态拼图；
- `界面预览-浅色.png`：完成态切到浅色后的模拟器截图。

> 说明：本机原先没有 `Android/keystore`，构建脚本按设计生成了新的本地签名密钥。若手机上已经装了用旧密钥签名的 1.3.5，需要先卸载旧版再安装这枚 APK，之后本地覆盖安装不受影响。

---

## 9. 本轮未做 / 可选后续

- **≥600dp 两栏布局**（横屏 / 平板）：目前仍为单列。方案 B 的结构把槽位独立成 `fileSlot/optionsSlot/progressSlot/resultsSlot/logSlot`，后续只需在 `buildUi()` 里按 `smallestScreenWidthDp` 换成横向两栏 + `onConfigurationChanged` 重建；本轮未改 `configChanges` 行为。
- 跟随系统深浅色（目前是手动 ☾/☀ 切换并记忆）、Android 12+ 动态取色、转屏专门适配与横屏实测。
- 版本号 / 更新日志未变（仍是 1.3.5 / versionCode 10）；发布时可按仓库约定递增 `Android/build_apk.py` 的 `VERSION_CODE`。
- 原来的 4 套方案对比与分阶段路线（现状打磨、Material 3 单页、三步向导、分享直达）中，**方案 B + 分享直达**已合并落地；方案 C 三步向导仍保留为以后降低认知负荷的备选。
