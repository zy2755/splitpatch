# 🌿 SplitPatch · 集成包拆分器

[![CI](https://github.com/zy2755/splitpatch/actions/workflows/ci.yml/badge.svg)](https://github.com/zy2755/splitpatch/actions/workflows/ci.yml)

> 🌐 **简体中文** · [English](README.en.md)

![应用图标](Android/app/res/mipmap-xxxhdpi/ic_launcher.png)

> 把 **LSPatch / NPatch「集成模式（`--embed`）」**打包出来的 APK，拆成
> **原版软件** 和 **内置模块** 两堆互不相干、可以直接使用的文件。

同一个拆分引擎，提供 **Windows 图形界面工具** 和 **原生 Android 应用** 两种形态。
纯本地静态解包，不联网、不修改、不绕过任何软件的授权或签名校验逻辑。

---

## 它解决什么问题

NPatch / LSPatch 的集成模式会把 Xposed 模块（例如「哔哩哔哩漫游模块」）和加载器一起
塞进目标 APK，生成一个可以独立分发、不需要管理器的修补包。时间久了想换模块、想回到原版，
或者只是想把模块单独拿出来用，就很麻烦 —— 这个工具就是把它们重新分开：

```
修补后的 APK / 分发包 ZIP
        │
        ├── 原版软件/xxx_原版.apk      ← 修补器内嵌的原始字节（签名状态见「签名核对」）
        ├── 内置模块/xxx.apk           ← 完整的独立模块包
        ├── manifest.json             ← 清单：来源、大小、SHA-256、CRC 结果
        └── 拆分报告.html             ← Windows 版额外生成的可视化报告
```

**关键点是"字节级还原"**：修补器把打包前的原始 APK 整个塞进了 `origin.apk`，
所以拆出来的不是"猜着重打包"的近似品，而是和官方原包逐字节一致的文件。
至于签名能否保留，取决于修补器：LSPatch 保存原版时会剥离签名，此时工具会给出
原厂证书指纹供你核对，详见下文「签名核对」。

---

## 快速开始

### Windows

1. 装 Python 3.10+（图形界面需要 `tkinter`；装了 Pillow 圆角更顺滑，没有也能跑）
2. 双击 **`SplitPatch/启动拆分工具.bat`** —— 它会自己挑一个带 tkinter 的解释器
3. 选文件 → 点「分析结构」→ 点「开始拆分」

也可以把 `.apk` / `.zip` 直接拖到 bat 上预填路径。想用命令行的：

```bash
python SplitPatch/splitpatch.py "内置模块.zip" -o ./out
python SplitPatch/splitpatch.py patched.apk --export-injected   # 连 loader/so/config 一起导出
python SplitPatch/splitpatch.py patched.apk --dry-run            # 只检测结构，不写文件
python SplitPatch/splitpatch.py patched.apk --ignore-space       # 跳过磁盘空间预检
python SplitPatch/splitpatch.py patched.apk --full-manifest      # 清单保留完整 config（含证书 hex）
python SplitPatch/splitpatch.py patched.apk --full-paths         # 清单/报告保留本机绝对路径
python SplitPatch/splitpatch.py --version                        # 打印引擎版本号
```

### Android

1. 把 **`Android/out/SplitPatch-Android.apk`** 传到手机，点开安装（自签名，需允许"未知来源"）
2. 打开 App →「选择安装包」→ 挑 `.apk` 或装着它的 `.zip/.apks/.xapk` →「开始拆分」
3. 结果保存在 **`下载/SplitPatch/`**，每张结果卡片都能单独分享，也能「分享全部结果」
4. 勾选「同时导出 HTML 拆分报告」会多出一份可离线打开的 `拆分报告.html`（结构、校验值、签名一页看完）

Android 版要求 Android 8.0+（minSdk 26），**零权限**，安装时不弹任何权限框。

界面要点：底部操作条固定并随状态切换（选择 / 开始拆分 / 取消 / 分享全部结果）；运行日志默认折叠，展开后在自己的区域内滚动；支持深色 / 浅色主题切换并记住选择；在文件管理器或聊天软件里用「用 SplitPatch 打开 / 分享」APK 可直接带包进来，仍然零权限。更多见 [Android 界面设计与改版记录](Android/UI设计方案.md)，浅色主题见 [界面预览-浅色.png](Android/界面预览-浅色.png)。

![Android 界面](Android/界面预览.png)

---

## 支持的输入

| 输入 | 处理方式 |
|---|---|
| 修补后的 `.apk` | 直接解析 |
| `.zip` / `.apks` / `.xapk` 分发包 | 自动展开里面的 APK，逐个检测直到命中注入结构 |
| 没有扩展名的 SAF 文件 | Android 端按内容兜底，仍当 APK 解析 |

识别的注入布局（不写死目录名，有些分支会改名规避检测）：

```
assets/<lspatch|npatch|自定义>/
├── origin.apk        原始 APK，STORED 整块嵌入 —— 还原原版就靠它
├── config.json       PatchConfig：useManager / sigBypassLevel / originalSignature ...
├── modules/*.apk     内嵌的 Xposed 模块
├── loader.dex       加载器（NPatch 里可能叫 loader.bin / metaloader.dex）
└── so/<abi>/lib*patch.so
```

`config.useManager = false` 且有 `modules/` → 判定为集成模式。
如果包里**没有** `origin.apk`（例如本地模式），工具仍会提取模块，并在报告里明确说明无法还原原版。

---

## 工作原理：为什么不能用普通的 zipfile

LSPatch 用 apkzlib 的 **NestedZip** 技术，把原始 APK 以 STORED（不压缩）方式整块对齐嵌入修补包，
并且把**原包内部的条目也登记到外层中央目录**。于是外层 ZIP 的条目在数据区上互相重叠：

```
assets/lspatch/origin.apk     offset=848     csize=241561212
assets/dexopt/baseline.prof   offset=4096    csize=46201     ← 落在上一块内部
```

CPython 3.13+ 的 `zipfile` 会检测这种重叠并抛
`BadZipFile: Overlapped entries (possible zip bomb)`，普通写法根本读不出原版。

两个平台的引擎都自己解析 ZIP：

1. 从文件尾部找 **EOCD**，读出中央目录偏移与大小
2. 遍历中央目录，记录每个条目的 `compress_type / compress_size / CRC32 / header_offset`，兼容 ZIP64
3. 跳到 **local file header**，用 *local header 自己的* `name_len / extra_len` 定位数据区
   （apkzlib 会在 local extra 里塞对齐填充，与中央目录的 extra 长度不同，用错就读到脏数据）
4. STORED 直接原样搬运；DEFLATED 用 raw inflate 解压
5. 逐块算 **CRC32 与 SHA-256**，与中央目录的 CRC 核对，不一致就报警

大文件全程流式读写，不整包进内存。

---

## 签名核对

修补器会在 `config.json` 里记录 `originalSignature` —— 原厂签名证书的 DER（hex 编码）。
每次拆分会：

1. 从还原出的 APK 里提取签名证书：v1（`META-INF/*.RSA|DSA|EC`，PKCS#7）、
   v2 / v3，以及 v3.1（密钥轮换，商店分发的 App 大量在用）都支持；
2. 与 `config.json` 记录的证书做**指纹比对**（SHA-256，字节级）；
3. 给出三种结论之一：

| 结论 | 含义 |
|---|---|
| `match` | 还原包签名证书与 config 记录一致，来源可确认 |
| `mismatch` | 证书不一致，还原包可能被二次修改过，**不要安装** |
| `unknown` | 还原包内没有签名（多数修补器会剥离），无法自动核对；此时会输出原厂证书的 CN、序列号、有效期与 SHA-256 指纹，供你与官方包比对 |

结论写入 `manifest.json` 的 `signature` 字段，桌面版的 HTML 报告里也有单独一节。

需要强调的是：这里只做**身份比对**（证书是不是同一张），不做签名验签，
也不代表安装包内容一定没被改过。

---

## 清单不夹带原始证书

`config.json` 里的 `originalSignature` 是整张证书的 hex（通常 3~6 KB），原样贴进
`manifest.json` 会让清单膨胀好几倍，翻起来也全是噪声。所以默认**折叠**：

```json
"config": {
  "useManager": false,
  "minApiVersion": 30,
  "originalSignature": "<已省略 3862 字符，需要原文请用 --full-manifest>"
},
"config_truncated": true
```

- 只折叠**超长字符串**（>200 字符）；数字、布尔、短字段、数组与嵌套对象的结构都原样保留
- 证书指纹一点没丢：`signature.expected_cert.sha256` 里是完整的 SHA-256，足以和官方包比对
- 需要原文（取证、归档）就加 `--full-manifest`；Android 版固定用精简口径
- 没有长串的配置，`config_truncated` 为 `false`，清单与旧版完全一致

---

## 清单与报告里的路径

拆分包经常被转发出去。清单和报告里带着 `/Users/xxx/Downloads/...` 或 `D:\Users\xxx\...`
只会泄露目录结构，对接收者没有任何用处。所以默认只写相对信息：

- `input.path` 只记文件名
- `outputs[].path` 记成 `原版软件/xxx.apk` 这样的相对路径（统一用 `/`）
- `output_dir` 记成 `.`（就是解压出来的这个目录）
- 另有 `paths_redacted: true` 标明已经脱敏

需要原文（归档、审计、排查别人机器上的路径）时加 `--full-paths`。
Python API 返回的结果字典仍保留绝对路径，脚本里照常可以打开输出目录。

---

## 磁盘空间预检

221 MB 的原版还原出来就是 241 MB，磁盘不够时写到一半才失败最难受，所以写入**之前**先算一遍：

- **估多少**：原版 + 各模块 +（勾选时）注入组件，按中央目录里**解压后**的大小累加
- **留多少余量**：`max(32 MiB, 估算值的 5%)`，给 manifest、报告和文件系统元数据
- **不够怎么办**：直接中止，**不创建输出目录、不写任何文件**，并把「需要多少 / 可用多少 / 目标位置」写清楚
- 探测的是输出目录所在分区（目录还没建时会向上找最近的已存在祖先）
- 探测本身失败（权限、网络盘）不会拦你，按放行处理，只在日志里说一声

```bash
python SplitPatch/splitpatch.py big.apk -o D:\out        # 自动预检
python SplitPatch/splitpatch.py big.apk --dry-run        # 先把估算和可用空间打出来
python SplitPatch/splitpatch.py big.apk --ignore-space   # 确实要跳过（不推荐）
```

Android 版检查两道：**复制到缓存之前**先比对文件大小与缓存可用空间（247 MB 的包光复制就可能失败），
**开始拆分之前**再查一次输出空间。结果写入 `manifest.json` 的 `space` 字段：

```json
"space": { "needed": 242467562, "required": 276021994, "available": 19997802496 }
```

`needed` 是预计写出、`required` 含余量、`available` 是探测到的可用空间（`-1` 表示没探到）。

---

## 取消与中断

大包拆到一半发现选错目录、或者想换个输出位置，不用等它跑完：

- **桌面版**：「开始拆分」旁边就是「取消」。点下去最多再写 **1 MB** 就会停，正在写的那一个文件
  会被删掉；已经完成的产物保留，**不会生成 `manifest.json`**——没有清单就等于"这次不完整"，一眼能看出来
- **命令行**：`Ctrl+C` 效果相同（退出码 130），同样会清掉半截文件
- **Android 版**：处理中底部操作条变为「取消本次拆分」，进度卡标题变「正在取消…」，随后内容区显示「已取消」卡，不弹失败框；取消检查也覆盖导出阶段，写入中的未完成文件会被删掉
- 取消后可以立刻重跑，同一个输出目录照常使用（Android 版会顺手清掉输入副本，需重新选择一次文件）
- 「分析结构」阶段不支持取消——它只读中央目录，通常一两秒就结束，加按钮反而增加困惑

```bash
python SplitPatch/splitpatch.py big.apk -o D://out
# 跑起来后按 Ctrl+C
```

---

## 桌面界面

桌面版是纯 `tkinter` 自绘的 **Fluent Acrylic（深色 / 浅色玻璃拟态两套主题）** 界面，不引入额外依赖：

- **无边框窗口**：自绘 40px 标题栏（拖拽移动、双击最大化、最小化 / 最大化 / 关闭），Win11 下带系统圆角，边缘可拖拽缩放
- **工具栏只留一个主按钮**：「开始拆分」是强调色实心按钮，其余「分析结构 / 取消 / 打开输出目录 / 查看报告」是幽灵按钮，可用状态随当前结果实时更新
- **拖入即用**：把 `.apk` / `.zip` / `.apks` / `.xapk` 直接拖进窗口任意位置就能加载（Windows 原生 `WM_DROPFILES`，不新增依赖）；一次拖多个只取第一个可用文件，处理进行中会先拒绝
- **左栏「处理配置」**：待拆分文件、输出目录（浏览 / 自动）、三个开关选项（HTML 报告 / 导出注入组件 / 无原版时导出散文件）
- **右栏「概览 / 日志」**：分段控件切换；概览含指标卡片、包内结构、签名核对、输出结果与诊断提示（长值用等宽字体 + 一键复制）；日志在拆分出错时自动切出来
- **状态栏**：状态点 + 一句话状态 + 进度线 / 百分比，右侧固定提示「纯本地静态解包，不联网」
- **两套主题 + 切换开关**：左栏底部「浅色界面」开关在深色玻璃 / 浅色玻璃之间即时切换；切换时保留已选文件、概览、日志、拆分结果和当前标签页（处理进行中会先拒绝并提示）。手动选择记在 `%APPDATA%\SplitPatch\ui.json`，下次启动沿用；没选过时跟随 Windows「应用模式」（`AppsUseLightTheme`）
- 配色只用单一墨色的 alpha 阶梯（深色=白阶梯，浅色=墨蓝阶梯）与一组语义色（绿=成功/可还原、蓝=信息/模块、琥珀=警告、红=错误），不大面积铺高饱和色；浅色下语义色自动加深一档保证可读
- 未装 Pillow 时圆角自动降级为多边形，功能不受影响；装了则用超采样圆角更顺滑
- 提示也全部应用内自绘：完成/普通提示是右下角非阻塞浮层卡片（不铺满窗口、约 10 秒自动收起、Esc 或「知道了」关闭），警告/出错才是居中模态弹窗；卡片宽度按文字自适应

```bash
py -3.14 SplitPatch/splitpatch_gui.py --check   # 只检查环境，不弹窗口
```

---

## Android 缓存不常驻

手机上一次拆分要先把选中的包复制进应用缓存（ZIP 需要随机访问），247 MB 的包就是 247 MB 的副本。
现在这些副本不会留下：

- 拆分结束就清掉——**成功、取消、失败一视同仁**，输入副本与中间目录一起删
- 每次选新文件前先清旧的，`input.apk` / `input.zip` 不会叠加
- 启动时扫一遍 `input.*`、`split_*`、`splitpatch_*`，清掉上次崩溃或被系统杀掉留下的残留

代价是：完成后输入副本已被清理，**再拆同一个包需要重新选一次**（完成页点「再拆一个」即可）。
换来的是缓存里不常驻大文件——这个交换对手机空间更划算。

---

## 目录结构

```
SplitPatch/                    Windows 版
├── splitpatch.py              拆分引擎 + CLI（纯标准库，零依赖）
├── splitpatch_gui.py          tkinter 界面（Fluent Acrylic 深色玻璃拟态）
├── icon.png                   应用图标（方案 03「断开的 S」）
└── 启动拆分工具.bat           自动挑选带 tkinter 的 Python

Android/                       原生 Android 版
├── app/
│   ├── AndroidManifest.xml
│   ├── java/top/nkbe/splitpatch/
│   │   ├── SplitCore.java     纯 Java 核心（零 Android API，可在桌面 JVM 直接跑）
│   │   ├── MainActivity.java  界面状态机、SAF 选文件、MediaStore 导出
│   │   └── Ui.java            色板 / 圆角 / 按钮等控件工厂（深色 + 浅色）
│   └── res/                   「断开的 S」图标：5 档 mipmap + 自适应（含单色层）
├── build_apk.py               一键构建（不用 Gradle、不联网）
└── out/SplitPatch-Android.apk 可直接安装的成品
```

`SplitCore.java` 不依赖任何 Android API，因此可以这样在电脑上直接验证：

```bash
java -cp build/classes top.nkbe.splitpatch.SplitCore <input> <outdir> --injected
```

---

## 从源码构建 Android 版

需要：JDK 17+、Android SDK（**build-tools 35.0.0** + **platforms/android-35**），
并设置好 `ANDROID_HOME`（或 `ANDROID_SDK_ROOT`）。不需要 Gradle，也不需要联网。

```bash
python Android/build_apk.py
```

脚本串起完整链路：
`aapt2 compile → aapt2 link → javac → d8 → 合入 classes.dex → zipalign → keytool 自签 → apksigner sign/verify`

第一次运行会在 `Android/keystore/splitpatch.jks` 生成自签证书。
**这个 keystore 不入库**：它只留在你本机，用来保证以后重新构建的 APK 能覆盖安装；
从仓库 clone 的人会生成自己的签名，无法覆盖你手机上已装的版本。

版本号以 `SplitPatch/splitpatch.py` 的 `__version__` 为唯一来源：APK 的
`VERSION_NAME` 会在构建时自动跟随它，只有 `VERSION_CODE`（纯递增整数）需要发版时手动 +1。

发版打包用 `scripts/package_release.py`，它读版本号、核对打包清单、生成
`SHA256SUMS.txt` 与 zip，并解压自校验（核对哈希 + 跑一遍单元测试）：

```bash
python scripts/package_release.py
```

---

## 运行测试

回归测试用标准库 `unittest` 编写，不需要安装任何依赖：

```bash
python -m unittest discover -s tests -v
```

共 70 项，覆盖八块：ZIP 条目名的路径净化（`../`、绝对路径、盘符、UNC、控制字符等）与端到端的
「恶意包不能把文件写到输出目录之外」；签名证书解析与 match / mismatch / unknown 三种结论，
含 v2 / v3 / v3.1（密钥轮换）签名块；清单瘦身（长证书串折叠、`--full-manifest` 保留原文、
转义字符不被破坏）；清单与报告的路径脱敏（默认只写相对路径，`--full-paths` 保留原文）；
畸形条目名的净化与「单个文件失败不拖垮整次拆分」；磁盘空间估算与「空间不足时不留下任何文件」；
取消后「不留半截文件、不生成清单」；以及一条正常包的字节级还原冒烟测试。

---

## 持续集成

`.github/workflows/ci.yml` 在每次 push 到 `main` 和每个 PR 上自动跑：

| 任务 | 内容 |
|---|---|
| `Python 3.10 / 3.13 × Ubuntu / Windows` | `compileall` 语法检查 → 70 项单元测试 → CLI 端到端冒烟 |
| `Java 核心编译 + 自检` | 用 JDK 17 以 `--release 8` 编译 `SplitCore.java`，再跑 `scripts/java_smoke`（JSON 转义 / 清单瘦身 / 报告转义 / 文件名与路径净化 / 进度计算） |

`scripts/smoke_cli.py` 走的是用户真正的调用路径（argparse → 拆分 → 清单 → 退出码），
会核对还原出的原版与内嵌字节**逐字节一致**。本地也可以直接跑：

```bash
python scripts/smoke_cli.py
```

---

## 注意事项

- **签名状态取决于修补器**：LSPatch 保存原版时会剥离 v1 签名与签名块，这种还原包需要自行重签；
  部分修补器会保留原厂签名，那就无需重签。每次拆分都会输出「签名核对」结果，其中包含
  `config.json` 记录的原厂证书指纹，可与官方渠道的安装包比对。
- 手机上已经装了签名不同的修补版时，需要先卸载再安装原版。
- 200 MB+ 的包在手机上处理时，大约需要 **3 倍文件大小**的空闲空间，请让 App 保持在前台。
- 工具只做静态解包与还原，**不修改、不绕过任何软件的授权或签名校验逻辑**。
  请只对你有权处理的安装包使用。

---

## 版本

`v1.3.6` · 全新应用图标：Android 自适应图标（含单色主题图标）与桌面任务栏图标统一为「断开的 S」；APK 体积由约 461 KB 降至约 249 KB · Windows GUI + 原生 Android App · 引擎 v1.3.6

历史版本见 [Releases](https://github.com/zy2755/splitpatch/releases)。

---

## 许可证

[MIT](LICENSE) · Copyright © 2026 zy2755
