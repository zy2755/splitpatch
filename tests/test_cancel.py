# -*- coding: utf-8 -*-
"""取消（中断）行为回归测试。

跑法（零依赖，标准库即可）：
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import random
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SplitPatch"))

import splitpatch as sp  # noqa: E402


def _tiny_apk(path: Path, body: bytes) -> bytes:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00" + body)
        z.writestr("classes.dex", b"dex\n035\x00" + body)
    return path.read_bytes()


def _make_patched(tmp: Path, origin_mb: int = 4) -> Path:
    """origin 必须是**不可压缩**的随机字节。

    用 bytes(range(256)) 这种重复模式会踩坑：它在外层包里会被 deflate 压到几十 KB，
    一个分块就写完了，取消根本来不及发生（第一版测试就是这么假绿的）。
    """
    filler = random.Random(20261130).randbytes(origin_mb * 1024 * 1024)
    origin = _tiny_apk(tmp / "_origin.apk", filler)
    module = _tiny_apk(tmp / "_module.apk", b"MODULE" * 500)
    pkg = tmp / "patched.apk"
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/lspatch/config.json", json.dumps({"useManager": False}))
        z.writestr("assets/lspatch/origin.apk", origin)
        z.writestr("assets/lspatch/modules/demo.module.apk", module)
        z.writestr("assets/lspatch/loader.dex", b"dex\n035\x00" + b"L" * 2000)
    return pkg


class CancelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_cancel_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pkg_path = _make_patched(self.tmp)

    def _open(self):
        pkg = sp.open_package(str(self.pkg_path))
        self.addCleanup(pkg.close)
        return pkg, sp.detect(pkg)

    def test_cancel_before_anything_writes_nothing(self):
        pkg, det = self._open()
        out = self.tmp / "out"

        def cancel():
            return True

        with self.assertRaises(sp.SplitCancelled):
            sp.split(pkg, det, out, cancel=cancel, log=lambda s: None)
        self.assertFalse((out / "manifest.json").exists())
        self.assertEqual([p for p in out.rglob("*") if p.is_file()], [])

    def test_cancel_midway_removes_partial_file(self):
        pkg, det = self._open()
        out = self.tmp / "out2"
        calls = {"n": 0}

        def cancel():
            # 前 2 次检查放行，第 3 次开始取消 —— 此时原版已写了 2 个分块
            calls["n"] += 1
            return calls["n"] > 2

        with self.assertRaises(sp.SplitCancelled):
            sp.split(pkg, det, out, cancel=cancel, log=lambda s: None)

        leftovers = [p for p in out.rglob("*") if p.is_file()]
        self.assertEqual(leftovers, [], f"取消后不该留下半截文件：{leftovers}")
        self.assertFalse((out / "manifest.json").exists())

    def test_no_cancel_completes_normally(self):
        pkg, det = self._open()
        out = self.tmp / "out3"
        res = sp.split(pkg, det, out, cancel=lambda: False,
                       make_report=False, log=lambda s: None)
        self.assertTrue((out / "manifest.json").exists())
        self.assertTrue(any(i["role"] == "original" for i in res["outputs"]))

    def test_cancel_flag_defaults_to_none(self):
        """不传 cancel 时行为不变（老调用方不受影响）。"""
        pkg, det = self._open()
        out = self.tmp / "out4"
        sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        self.assertTrue((out / "manifest.json").exists())

    def test_cancelled_output_is_reusable(self):
        """取消后再拆同一个包到同一目录，应当能正常完成。"""
        pkg, det = self._open()
        out = self.tmp / "out5"
        flag = {"stop": True}

        with self.assertRaises(sp.SplitCancelled):
            sp.split(pkg, det, out, cancel=lambda: flag["stop"], log=lambda s: None)

        flag["stop"] = False
        res = sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        self.assertTrue((out / "manifest.json").exists())
        self.assertTrue(any(i["role"] == "original" for i in res["outputs"]))

    def test_split_error_is_not_confused_with_cancel(self):
        """SplitCancelled 是 SplitError 的子类，但要能被单独 except 住。"""
        self.assertTrue(issubclass(sp.SplitCancelled, sp.SplitError))
        try:
            raise sp.SplitCancelled("已取消")
        except sp.SplitCancelled:
            pass
        except sp.SplitError:  # pragma: no cover - 走不到这里
            self.fail("SplitCancelled 被当成普通错误吞掉了")


if __name__ == "__main__":
    unittest.main()
