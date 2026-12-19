# 🌿 SplitPatch · Embedded-Mode APK Splitter

[![CI](https://github.com/zy2755/splitpatch/actions/workflows/ci.yml/badge.svg)](https://github.com/zy2755/splitpatch/actions/workflows/ci.yml)

![App icon](Android/app/res/mipmap-xxxhdpi/ic_launcher.png)

> 🌐 **English** · [简体中文](README.md)

> Split an APK produced by **LSPatch / NPatch in embedded mode (`--embed`)**
> back into two independent, ready-to-use parts: the **original app** and its
> **embedded modules**.

The same splitting engine ships in two forms: a **Windows desktop GUI** and a
**native Android app**. Everything runs locally; no network access, no patching,
and no bypass of any app's licensing or signature checks.

---

## What problem does it solve?

LSPatch / NPatch's embedded mode bundles Xposed modules (for example, the
BiliRoaming module) together with a loader into the target APK, producing a
standalone patched package that needs no manager app. Later on, switching
modules, going back to the stock app, or simply extracting a module on its own
becomes awkward. SplitPatch puts them back apart:

```
Patched APK / distribution ZIP
        │
        ├── original/xxx_original.apk   ← raw bytes stored by the patcher (signature status: see "Signature verification")
        ├── modules/xxx.apk             ← complete, standalone module package
        ├── manifest.json               ← inventory: source, size, SHA-256, CRC result
        └── report.html                 ← visual report (Windows build only)
```

**The key point is byte-for-byte restoration.** The patcher stored the entire
pre-patch APK as `origin.apk`, so what comes out is *not* a reconstructed
approximation — it is identical to the official original, down to every byte.
Whether the signature survives depends on the patcher: LSPatch strips it when
saving the original, in which case the tool prints the vendor certificate
fingerprint for you to compare against an official package (see
"Signature verification" below).

---

## Quick start

### Windows

1. Install Python 3.10+ (the GUI needs `tkinter`; Pillow is optional and only makes the rounded corners smoother).
2. Double-click **`SplitPatch/启动拆分工具.bat`** — it picks an interpreter with
   tkinter automatically.
3. Choose a file → **分析结构** (Analyze) → **开始拆分** (Split).

You can also drag an `.apk` / `.zip` straight onto the `.bat` to prefill the
path. Command-line usage:

```bash
python SplitPatch/splitpatch.py "embedded.zip" -o ./out
python SplitPatch/splitpatch.py patched.apk --export-injected   # also export loader / so / config
python SplitPatch/splitpatch.py patched.apk --dry-run            # detect only, write nothing
python SplitPatch/splitpatch.py patched.apk --ignore-space       # skip the free-space preflight
python SplitPatch/splitpatch.py patched.apk --full-manifest      # keep the full config (incl. cert hex)
python SplitPatch/splitpatch.py patched.apk --full-paths         # keep absolute local paths in manifest/report
python SplitPatch/splitpatch.py --version                        # print the engine version
```

### Android

1. Copy **`Android/out/SplitPatch-Android.apk`** to the phone and install it
   (self-signed, so allow "Install unknown apps").
2. Open the app → **选择安装包** (Choose package) → pick an `.apk` or a
   `.zip` / `.apks` / `.xapk` containing one → **开始拆分** (Split).
3. Ticking **同时导出 HTML 拆分报告** also emits a self-contained
   `拆分报告.html` (structure, checksums and signature on one offline page).
4. Results land in **`Download/SplitPatch/`**. Each result card can be shared
   individually, or use **分享全部结果** (Share all).

Requires Android 8.0+ (minSdk 26) and requests **zero permissions** — no
permission dialog at install time.

UI notes: a fixed bottom action bar follows the current state (choose / split / cancel / share all); the run log is collapsed by default and scrolls in its own pane when opened; dark and light themes can be switched and the choice is remembered; in a file manager or chat app, **Open with / Share → SplitPatch** hands an APK straight to the app, still with zero permissions. See the [Android UI design and redesign notes](Android/UI设计方案.md) and the [light-theme preview](Android/界面预览-浅色.png).

![Android UI](Android/界面预览.png)

---

## Supported inputs

| Input | Handling |
|---|---|
| Patched `.apk` | Parsed directly |
| `.zip` / `.apks` / `.xapk` bundle | APKs inside are extracted and probed until an embedded layout is found |
| Extension-less file (Android SAF) | Detected by content and still treated as an APK |

Recognized injection layout (directory names are **not** hardcoded, since some
forks rename them to evade detection):

```
assets/<lspatch|npatch|custom>/
├── origin.apk        Original APK, embedded whole as STORED — this is what restoration uses
├── config.json       PatchConfig: useManager / sigBypassLevel / originalSignature ...
├── modules/*.apk     Embedded Xposed modules
├── loader.dex        Loader (NPatch may call it loader.bin / metaloader.dex)
└── so/<abi>/lib*patch.so
```

`config.useManager = false` plus a `modules/` directory → embedded mode.
If `origin.apk` is **absent** (for example, local mode), modules are still
extracted and the report explicitly states that the original cannot be restored.

---

## How it works: why plain `zipfile` fails

LSPatch uses apkzlib's **NestedZip** trick: the original APK is aligned and
embedded whole as a STORED (uncompressed) entry, *and the entries inside that
APK are also registered in the outer central directory*. The outer ZIP's entries
therefore overlap each other in the data area:

```
assets/lspatch/origin.apk     offset=848     csize=241561212
assets/dexopt/baseline.prof   offset=4096    csize=46201     ← falls inside the block above
```

CPython 3.13+ detects that overlap and raises
`BadZipFile: Overlapped entries (possible zip bomb)`, so a naive implementation
cannot read the original at all.

Both engines parse the ZIP themselves:

1. Locate the **EOCD** at the end of the file and read the central directory
   offset and size.
2. Walk the central directory, recording each entry's
   `compress_type / compress_size / CRC32 / header_offset` (ZIP64-aware).
3. Jump to the **local file header** and use *its own* `name_len / extra_len`
   to locate the data — apkzlib puts alignment padding in the local extra
   field, whose length differs from the central-directory copy; using the wrong
   one yields garbage.
4. Copy STORED entries verbatim; inflate DEFLATED entries with raw inflate
   (no zlib header).
5. Compute **CRC32 and SHA-256** chunk by chunk, compare against the central
   directory CRC, and warn on mismatch.

Large files are streamed throughout; the package is never loaded into memory
as a whole.

---

## Signature verification

Patchers record `originalSignature` in `config.json` — the DER encoding (hex) of
the vendor's signing certificate. On every split the tool:

1. extracts signing certificates from the restored APK, supporting v1
   (`META-INF/*.RSA|DSA|EC`, PKCS#7), v2, v3 and v3.1 (key rotation, common on
   store-distributed apps);
2. compares their SHA-256 fingerprints against the certificate recorded in
   `config.json`;
3. reports one of three verdicts:

| Verdict | Meaning |
|---|---|
| `match` | The restored package's certificate matches the recorded one — provenance confirmed |
| `mismatch` | Certificates differ; the restored package may have been modified — **do not install** |
| `unknown` | The restored package carries no signature (most patchers strip it), so automatic comparison is impossible; the vendor certificate's CN, serial, validity and SHA-256 fingerprint are still printed for manual comparison |

The verdict is written to the `signature` field of `manifest.json`, and appears
as its own section in the desktop HTML report.

Note that this is **identity comparison only** — it checks whether the
certificate is the same one, not whether the package contents are intact.

---

## No raw certificate dumps in the manifest

`originalSignature` in `config.json` is the hex of a whole certificate (usually
3–6 KB). Pasting it verbatim into `manifest.json` multiplies the file size and
buries the useful fields. So it is **folded by default**:

```json
"config": {
  "useManager": false,
  "minApiVersion": 30,
  "originalSignature": "<omitted 3862 chars>"
},
"config_truncated": true
```

- Only **over-long strings** (>200 chars) are folded; numbers, booleans, short
  fields, arrays and nested objects keep their exact structure
- No fingerprint is lost: `signature.expected_cert.sha256` still holds the full
  SHA-256, which is what you compare against an official package
- Need the raw value (forensics, archiving)? Add `--full-manifest`. The Android
  app always uses the slim form
- Configs without long strings report `config_truncated: false` and are byte-for-byte
  what older versions produced

---

## Paths in the manifest and report

A split package often gets forwarded to other people. Absolute paths such as
`/Users/xxx/Downloads/...` or `D:\Users\xxx\...` only leak your directory layout
and help nobody. So they are **redacted by default**:

- `input.path` records only the file name
- `outputs[].path` uses relative paths like `原版软件/xxx.apk` (with `/`)
- `output_dir` is written as `.` (the folder you just unzipped)
- `paths_redacted: true` marks that redaction was applied

Add `--full-paths` to keep the raw value (archiving, auditing, tracing a path on
someone else's machine). The Python API result dictionary still carries absolute
paths, so scripts can open the output folder as usual.

---

## Free-space preflight

A 221 MB package expands to a 241 MB original, and running out of disk halfway
through is the worst possible failure. So the tool does the maths **before**
writing anything:

- **What it counts**: original + every module + injected components (when that
  option is on), summed from the *uncompressed* sizes in the central directory
- **Headroom**: `max(32 MiB, 5% of the estimate)` for the manifest, the report
  and filesystem metadata
- **When it doesn't fit**: it aborts **without creating the output directory or
  writing a single byte**, and tells you how much is needed, how much is
  available and where it looked
- It probes the filesystem that will hold the output (walking up to the nearest
  existing ancestor if the directory doesn't exist yet)
- If probing itself fails (permissions, network share) the split is allowed to
  proceed; the log just says so

```bash
python SplitPatch/splitpatch.py big.apk -o D:\out        # preflight runs automatically
python SplitPatch/splitpatch.py big.apk --dry-run        # print the estimate and free space first
python SplitPatch/splitpatch.py big.apk --ignore-space   # skip it (not recommended)
```

The Android app checks twice: **before copying** the picked file into cache
(a 247 MB package can fail on the copy alone) and **before splitting**, against
the output volume. The result lands in `manifest.json`:

```json
"space": { "needed": 242467562, "required": 276021994, "available": 19997802496 }
```

`needed` is the projected output, `required` includes headroom, and `available`
is what was detected (`-1` means it could not be read).

---

## Cancelling

Halfway through a 240 MB restore you may realise the output folder was wrong.
You don't have to wait:

- **Desktop**: a **Cancel** button sits next to *Start split*. It stops within
  **1 MB**, deletes the file it was writing, keeps whatever already finished, and
  **does not write `manifest.json`** — no manifest means "this run is incomplete",
  which is easy to spot
- **CLI**: `Ctrl+C` does the same (exit code 130) and also removes the partial file
- **Android**: while running, the fixed bottom bar becomes **取消本次拆分**
  (Cancel this split), the progress card title changes to 正在取消…, and the
  content area then shows an 已取消 card instead of a failure dialog.
  Cancellation is now honoured during export too, and the partial file is removed
- Re-running straight after a cancel is fine — the same output folder works
  (the Android app clears the input copy, so you pick the file again)
- The *Analyze* step is not cancellable: it only reads the central directory and
  is over in a second or two, so a button there would just be confusing

---

## Desktop UI

The desktop GUI is a custom-drawn, pure `tkinter` **Fluent Acrylic** interface in **dark and light glassmorphism themes**, with no extra dependencies:

- **Borderless window** — a custom 40 px title bar (drag to move, double-click to maximise, minimise / maximise / close), native Win11 rounded corners, resizable edges
- **One primary action in the toolbar** — *Start split* is the solid accent button; *Analyze*, *Cancel*, *Open output folder* and *View report* are ghost buttons whose enabled state follows the current result
- **Drag and drop** — drop an `.apk` / `.zip` / `.apks` / `.xapk` anywhere on the window to load it (native Windows `WM_DROPFILES`, no new dependencies); with several files only the first usable one is taken, and drops are refused while a job is running
- **Left pane "Inputs"** — package to split, output folder (Browse / Auto), three option switches (HTML report / export injected components / export loose files when no original is embedded)
- **Right pane "Overview / Log"** — switched by a sliding segmented control; the overview shows metric tiles, package layout, signature check, outputs and diagnostics (long values in a monospace row with one-click copy); the log tab opens automatically when a split fails
- **Status bar** — status dot, one-line state, progress line + percentage, and the fixed "local-only, offline" note on the right
- **Two themes + a switch** — the *Light UI* switch at the bottom of the left pane flips between dark and light glass instantly; the loaded file, overview, log, split result and active tab survive the switch (it is refused with a hint while a job is running). A manual choice is saved to `%APPDATA%\SplitPatch\ui.json` and reused next launch; until you choose, it follows the Windows app mode (`AppsUseLightTheme`)
- Colours come from a single-ink alpha ladder (white alphas in dark, ink-blue alphas in light) plus semantic accents (green = success, blue = info, amber = warning, red = error); no large saturated fills, and semantic colours step darker in light mode to stay readable
- Without Pillow the rounded corners fall back to plain polygons and everything still works; with Pillow they are supersampled
- All notices are drawn in-app too: completion / info messages are a non-blocking card in the bottom-right corner (no full-window overlay, auto-dismiss after ~10 s, close with Esc or *Got it*), while warnings and errors use a centred modal; card width adapts to the text

```bash
py -3.14 SplitPatch/splitpatch_gui.py --check   # environment check, no window
```

---

## Android cache doesn't linger

Splitting on a phone first copies the picked package into app cache (ZIP needs
random access) — for a 247 MB package that is a 247 MB copy. Those copies no
longer stick around:

- The copy and the intermediate folder are removed when splitting ends —
  **success, cancel and failure alike**
- Old copies are cleared before each new pick, so `input.apk` / `input.zip` never
  pile up
- On launch the app sweeps `input.*`, `split_*` and `splitpatch_*`, clearing
  leftovers from a crash or from being killed by the system

The trade-off: the input copy is already gone once processing ends, so **splitting
the same package again means picking it again** (use 再拆一个 on the completed
screen). That is cheaper than parking hundreds of megabytes in cache.

```bash
python SplitPatch/splitpatch.py big.apk -o D://out
# press Ctrl+C while it runs
```

---

## Project layout

```
SplitPatch/                      Windows build
├── splitpatch.py                Engine + CLI (standard library only, zero dependencies)
├── splitpatch_gui.py            tkinter GUI (Fluent Acrylic dark glass)
├── icon.png                     App icon ("Broken S" concept 03)
└── 启动拆分工具.bat              Picks a Python with tkinter automatically

Android/                         Native Android build
├── app/
│   ├── AndroidManifest.xml
│   ├── java/top/nkbe/splitpatch/
│   │   ├── SplitCore.java       Pure Java core (no Android APIs; runs on a desktop JVM)
│   │   ├── MainActivity.java    UI state machine, SAF file picking, MediaStore export
│   │   └── Ui.java              palette / shapes / button widget factory (dark + light)
│   └── res/                     "Broken S" icon: 5 mipmap densities + adaptive icon (incl. monochrome layer)
├── build_apk.py                 One-step build (no Gradle, no network)
└── out/SplitPatch-Android.apk   Installable artifact
```

`SplitCore.java` has no dependency on Android APIs, so you can verify it on a
desktop:

```bash
java -cp build/classes top.nkbe.splitpatch.SplitCore <input> <outdir> --injected
```

---

## Building the Android app from source

Requirements: JDK 17+, Android SDK (**build-tools 35.0.0** +
**platforms/android-35**), with `ANDROID_HOME` (or `ANDROID_SDK_ROOT`) set.
No Gradle and no network access needed.

```bash
python Android/build_apk.py
```

The script wires up the full toolchain:
`aapt2 compile → aapt2 link → javac → d8 → merge classes.dex → zipalign → keytool self-sign → apksigner sign/verify`

The first run generates a self-signed certificate at
`Android/keystore/splitpatch.jks`. **That keystore is not committed** — it stays
on your machine so rebuilt APKs can be installed as updates. Anyone cloning the
repository gets their own signing key and therefore cannot overwrite the copy
already installed on your phone.

The version string has a single source of truth: `__version__` in
`SplitPatch/splitpatch.py`. The APK's `VERSION_NAME` follows it automatically at
build time; only `VERSION_CODE` (a plain incrementing integer) is bumped by hand
on release.

`scripts/package_release.py` builds the release artifact: it reads the version,
verifies the packaging manifest, writes `SHA256SUMS.txt` and the zip, then
self-checks by re-hashing every entry and running the unit tests inside the zip:

```bash
python scripts/package_release.py
```

---

## Running the tests

The regression tests use the standard-library `unittest` module — no extra
dependencies:

```bash
python -m unittest discover -s tests -v
```

70 tests across eight areas: ZIP entry-name sanitisation (`../`, absolute paths,
drive letters, UNC prefixes, control characters) with end-to-end checks that a
malicious archive cannot write outside the output directory; signature parsing
(v2 / v3 / v3.1 key rotation included) and the match / mismatch / unknown
verdicts; manifest slimming (long certificate strings folded, `--full-manifest`
keeping the raw value, escape sequences left intact); path redaction in the
manifest and report (relative paths by default, `--full-paths` to keep the raw
value); sanitising malformed entry names so one bad file cannot abort the whole
split; the free-space estimate and
the "abort without leaving any file behind" guarantee; cancellation leaving no
half-written file and no manifest; plus a smoke test that a normal package is
still restored byte-for-byte.

---

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and on every pull request:

| Job | What it does |
|---|---|
| `Python 3.10 / 3.13 × Ubuntu / Windows` | `compileall` syntax check → the 70 unit tests → CLI end-to-end smoke |
| `Java core compile + self-check` | Compiles `SplitCore.java` with JDK 17 at `--release 8`, then runs `scripts/java_smoke` (JSON escaping / manifest slimming / report escaping / file-name and path sanitising / progress calculation) |

`scripts/smoke_cli.py` follows the path a user actually takes (argparse → split →
manifest → exit code) and asserts the restored original is **byte-for-byte**
identical to the embedded copy. You can run it locally too:

```bash
python scripts/smoke_cli.py
```

---

## Caveats

- **The signature status depends on the patcher.** LSPatch strips the v1
  signature and the signing block when storing the original, so such a restored
  APK must be re-signed before installing; patchers that preserve the vendor
  signature need no re-signing. Every split prints a "signature verification"
  result including the vendor certificate fingerprint from `config.json`, which
  you can compare against an official package.
- If a patched build with a different signature is already installed, uninstall
  it before installing the original.
- For 200 MB+ packages on a phone, allow roughly **3× the file size** in free
  space and keep the app in the foreground while it works.
- This tool only performs static extraction and restoration. It **does not
  modify or bypass any app's licensing or signature verification**. Use it only
  on packages you are entitled to handle.

---

## Version

`v1.3.6` · new app icon: Android adaptive icon (with themed monochrome layer) and desktop taskbar icon unified as the broken-S mark; APK size down from ~461 KB to ~249 KB · Windows GUI + native Android app · engine v1.3.6

See [Releases](https://github.com/zy2755/splitpatch/releases) for the full history.

## License

[MIT](LICENSE) · Copyright © 2026 zy2755
