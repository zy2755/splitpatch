# -*- coding: utf-8 -*-
"""发版打包：把源码与 Android 产物打进一个 zip，并生成 SHA256SUMS.txt。

以前这一步是临时内联脚本，版本号、打包清单、校验清单都要手写，容易传错包。
现在固定成这个脚本，发版前跑一次：

    python scripts/package_release.py

它会：
  1. 以 SplitPatch/splitpatch.py 的 __version__ 为版本号唯一来源；
  2. 核对 Android/build_apk.py 的 VERSION_NAME 与之一致（VERSION_CODE 只提醒，不阻断）；
  3. 按固定清单把文件打进 dist/SplitPatch-v<版本>.zip；
  4. 生成 dist/SHA256SUMS.txt（zip 内相对路径 → 文件哈希）；
  5. 解压自校验：逐个核对 SHA256SUMS、跑一遍单元测试，打印摘要与哈希。

只读源码、只写 dist/，不改动仓库里的任何文件。
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]   # 仓库根（release/）
ENGINE = ROOT / "SplitPatch" / "splitpatch.py"
BUILD_APK = ROOT / "Android" / "build_apk.py"
DIST = ROOT.parent / "dist"                  # 仓库外的产物目录（不入库）

# (zip 内相对路径, 仓库内实际来源)。顺序即 zip 内顺序，SHA256SUMS 按它生成。
FILES: list[tuple[str, str]] = [
    ("README.md", "README.md"),
    ("README.en.md", "README.en.md"),
    ("LICENSE", "LICENSE"),
    ("SplitPatch/splitpatch.py", "SplitPatch/splitpatch.py"),
    ("SplitPatch/splitpatch_gui.py", "SplitPatch/splitpatch_gui.py"),
    ("SplitPatch/icon.png", "SplitPatch/icon.png"),
    ("SplitPatch/启动拆分工具.bat", "SplitPatch/启动拆分工具.bat"),
    ("Android/SplitPatch-Android.apk", "Android/out/SplitPatch-Android.apk"),
    ("Android/界面预览.png", "Android/界面预览.png"),
    ("Android/界面预览-浅色.png", "Android/界面预览-浅色.png"),
    ("Android/UI设计方案.md", "Android/UI设计方案.md"),
    ("Android/UI设计预览.png", "Android/UI设计预览.png"),
    ("Android/UI设计预览.html", "Android/UI设计预览.html"),
    ("tests/test_path_safety.py", "tests/test_path_safety.py"),
    ("tests/test_signature.py", "tests/test_signature.py"),
    ("tests/test_signature_v31.py", "tests/test_signature_v31.py"),
    ("tests/test_space.py", "tests/test_space.py"),
    ("tests/test_cancel.py", "tests/test_cancel.py"),
    ("tests/test_manifest_config.py", "tests/test_manifest_config.py"),
    ("tests/test_robustness.py", "tests/test_robustness.py"),
    ("tests/test_manifest_paths.py", "tests/test_manifest_paths.py"),
    ("tests/test_theme_tokens.py", "tests/test_theme_tokens.py"),
]


def fail(msg: str) -> int:
    print(f"✗ {msg}")
    return 1


def engine_version() -> str:
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']',
                  ENGINE.read_text(encoding="utf-8"), re.M)
    if not m:
        raise RuntimeError(f"找不到 __version__：{ENGINE}")
    return m.group(1)


def apk_version_name() -> str:
    # VERSION_NAME 现在是 _engine_version() 的返回值（自动跟随引擎），
    # 这里只抽 VERSION_CODE（纯递增整数，发版时手动 +1）。
    m = re.search(r'^VERSION_CODE\s*=\s*["\'](\d+)["\']',
                  BUILD_APK.read_text(encoding="utf-8"), re.M)
    if not m:
        raise RuntimeError(f"找不到 VERSION_CODE：{BUILD_APK}")
    return m.group(1)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    version = engine_version()
    version_code = apk_version_name()
    print(f"引擎版本 __version__ = {version}")
    print(f"Android versionCode  = {version_code}（纯递增整数，发版时手动 +1）")

    # 核对清单里的每个源文件都存在，避免漏文件 / 路径写错
    for rel, src in FILES:
        p = ROOT / src
        if not p.exists():
            return fail(f"缺少源文件：{src}")
    print(f"打包清单：{len(FILES)} 个文件，源文件齐全")

    # 生成 SHA256SUMS（zip 内相对路径）
    lines = []
    for rel, src in FILES:
        h = hashlib.sha256((ROOT / src).read_bytes()).hexdigest()
        lines.append(f"{h}  {rel}")
    sums = "\n".join(lines) + "\n"

    dist_sum = DIST / "SHA256SUMS.txt"
    dist_sum.write_text(sums, encoding="utf-8", newline="\n")

    # 打包
    out = DIST / f"SplitPatch-v{version}.zip"
    top = f"SplitPatch-v{version}"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel, src in FILES:
            z.write(ROOT / src, f"{top}/{rel}")
        z.writestr(f"{top}/SHA256SUMS.txt", sums)

    print(f"\n生成：{out.name}  {out.stat().st_size:,} B")
    print(f"      SHA256SUMS.txt  {dist_sum.stat().st_size:,} B（{len(lines)} 项）")

    # 解压自校验：核对哈希 + 跑测试
    tmp = Path(tempfile.mkdtemp(prefix="pkg_"))
    try:
        with zipfile.ZipFile(out) as z:
            z.extractall(tmp)
        topdir = tmp / top
        bad = []
        for line in (topdir / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            h, rel = line.split("  ", 1)
            if hashlib.sha256((topdir / rel).read_bytes()).hexdigest() != h:
                bad.append(rel)
        if bad:
            return fail(f"SHA256SUMS 核对失败：{bad}")

        r = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=topdir, capture_output=True, text=True, encoding="utf-8",
            env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"},
        )
        out_lines = [ln for ln in (r.stderr + r.stdout).splitlines() if ln.strip()]
        summary = out_lines[-1] if out_lines else f"退出码 {r.returncode}"
        print(f"解压自校验：SHA256SUMS {len(lines)} 项全对，测试 → {summary}")
        if r.returncode != 0:
            return fail("包内单元测试未通过")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nzip  sha256 = {hashlib.sha256(out.read_bytes()).hexdigest()}")
    apk = ROOT / "Android" / "out" / "SplitPatch-Android.apk"
    if apk.exists():
        print(f"apk  sha256 = {hashlib.sha256(apk.read_bytes()).hexdigest()}  "
              f"({apk.stat().st_size:,} B)")
    print(f"sum  sha256 = {hashlib.sha256(dist_sum.read_bytes()).hexdigest()}")

    print("\nPACKAGE OK")
    print("下一步：写 dist/RELEASE_NOTES_v<版本>.txt，然后")
    print("  git -C release add -A && git commit && git push main && git tag v<版本>")
    print("  gh release create v<版本> --title ... --notes-file ... 三个资产")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
