# -*- coding: utf-8 -*-
"""CLI 端到端冒烟：造一个小集成包，跑真实命令行，核对字节级还原与清单。

单元测试是直接调函数，这个脚本走的是「用户真正会敲的那条路」
（argparse → split() → 清单 → 退出码），CI 里跑一遍能挡住参数接线类的退化。

用法：
    python scripts/smoke_cli.py
成功时最后一行输出 SMOKE OK，退出码 0。
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "SplitPatch" / "splitpatch.py"


def _inner_apk(path: Path, body: bytes) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00" + body)
        z.writestr("classes.dex", b"dex\n035\x00" + body)


def build_package(tmp: Path) -> tuple[Path, bytes, bytes]:
    origin = tmp / "_origin.apk"
    module = tmp / "_module.apk"
    # 必须用不可压缩的随机字节：重复模式会被 deflate 压到几 KB，
    # 外层就只有一个分块，测不到"边读边写"的循环
    _inner_apk(origin, random.Random(20261130).randbytes(1 << 20))
    _inner_apk(module, b"MODULE" * 400)
    origin_bytes = origin.read_bytes()

    pkg = tmp / "patched.apk"
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/lspatch/config.json",
                   json.dumps({"useManager": False}))
        zi = zipfile.ZipInfo("assets/lspatch/origin.apk")
        zi.compress_type = zipfile.ZIP_STORED          # 与真实修补包一致
        z.writestr(zi, origin_bytes)
        z.writestr("assets/lspatch/modules/demo.module.apk", module.read_bytes())
        z.writestr("assets/lspatch/loader.dex", b"dex\n035\x00" + b"L" * 1024)
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00stub")
        z.writestr("classes.dex", b"dex\n035\x00stub")
    return pkg, origin_bytes, module.read_bytes()


def main() -> int:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    with tempfile.TemporaryDirectory(prefix="sp_smoke_") as td:
        tmp = Path(td)
        pkg, origin_bytes, module_bytes = build_package(tmp)
        out = tmp / "out"

        proc = subprocess.run(
            [sys.executable, str(ENGINE), str(pkg), "-o", str(out), "--json"],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        if proc.returncode != 0:
            print("CLI 退出码", proc.returncode, file=sys.stderr)
            print(proc.stdout, file=sys.stderr)
            print(proc.stderr, file=sys.stderr)
            return 1

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            print("--json 输出不是合法 JSON：\n" + proc.stdout[:800], file=sys.stderr)
            return 1

        checks: list[tuple[str, bool, str]] = []

        def check(name: str, ok: bool, detail: str = "") -> None:
            checks.append((name, ok, detail))

        roles = {i["role"]: i for i in data.get("outputs", [])}
        check("识别出原版", "original" in roles)
        check("识别出模块", "module" in roles)
        check("版本号存在", bool(data.get("version")), str(data.get("version")))
        check("空间预检已记录", isinstance(data.get("space"), dict))

        if "original" in roles:
            item = roles["original"]
            restored = out / "原版软件" / item["name"]
            check("原版文件存在", restored.is_file())
            if restored.is_file():
                got = restored.read_bytes()
                check("原版字节级一致", got == origin_bytes,
                      f"{len(got)} vs {len(origin_bytes)}")
                check("CRC 通过", bool(item.get("crc_ok")))
                check("SHA-256 已记录", len(str(item.get("sha256", ""))) == 64)

        if "module" in roles:
            m = roles["module"]
            mpath = out / "内置模块" / m["name"]
            check("模块字节级一致", mpath.is_file() and mpath.read_bytes() == module_bytes)

        manifest = out / "manifest.json"
        check("manifest 已生成", manifest.is_file())
        if manifest.is_file():
            m = json.loads(manifest.read_text(encoding="utf-8"))
            check("manifest 版本一致", m.get("version") == data.get("version"))

        failed = [c for c in checks if not c[1]]
        for name, ok, detail in checks:
            print(f"  {'OK  ' if ok else 'FAIL'} {name}" + (f"  ({detail})" if detail else ""))
        print(f"\n{len(checks) - len(failed)}/{len(checks)} 项通过")
        if failed:
            return 1
        print("SMOKE OK")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
