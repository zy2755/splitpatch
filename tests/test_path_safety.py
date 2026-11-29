# -*- coding: utf-8 -*-
"""路径安全回归测试（Zip Slip）+ 拆分主链路冒烟。

跑法（零依赖，标准库即可）：
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SplitPatch"))

import splitpatch as sp  # noqa: E402


def _write_zip(path: Path, entries: dict) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return path


def _tiny_apk(path: Path, marker: bytes = b"ORIGINAL") -> Path:
    """造一个结构完整的小 APK（不需要真能安装，够工具校验 ZIP 即可）。"""
    return _write_zip(path, {
        "AndroidManifest.xml": b"\x03\x00\x08\x00" + marker,
        "classes.dex": b"dex\n035\x00" + marker,
    })


class SafeRelTests(unittest.TestCase):
    """_safe_rel / _safe_join 的判定规则。"""

    def test_normal_paths_kept(self):
        for ok in ["config.json", "so/arm64-v8a/liblspatch.so",
                   "a/b/c.txt", "名字/中文.txt", "a b/c d.txt"]:
            self.assertEqual(sp._safe_rel(ok), ok, ok)

    def test_backslash_normalized(self):
        self.assertEqual(sp._safe_rel("so\\arm64\\lib.so"), "so/arm64/lib.so")

    def test_parent_segments_rejected(self):
        for bad in ["../evil", "a/../../evil", "..\\..\\evil", "a/..", "..", "a/../b"]:
            self.assertIsNone(sp._safe_rel(bad), bad)

    def test_absolute_paths_rejected(self):
        for bad in ["/etc/passwd", "\\windows\\system32\\x",
                    "C:/Windows/x", "c:\\x", "//server/share/x"]:
            self.assertIsNone(sp._safe_rel(bad), bad)

    def test_empty_dot_and_duplicate_separators_rejected(self):
        for bad in ["", ".", "./x", "a/./b", "a//b", "a/"]:
            self.assertIsNone(sp._safe_rel(bad), bad)

    def test_control_chars_rejected(self):
        self.assertIsNone(sp._safe_rel("a/\x00b"))

    def test_trailing_space_rejected(self):
        # Windows 会截断尾部空格，可能导致 ".. " 之类的绕过
        self.assertIsNone(sp._safe_rel("a/b "))

    def test_safe_join_blocks_escape(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "out"
            base.mkdir()
            self.assertIsNone(sp._safe_join(base, "../evil.txt"))
            self.assertIsNone(sp._safe_join(base, "/abs.txt"))
            got = sp._safe_join(base, "注入组件/config.json")
            self.assertIsNotNone(got)
            self.assertEqual(got, (base / "注入组件" / "config.json").resolve())


class SplitEscapeTests(unittest.TestCase):
    """端到端：恶意条目绝不能写到输出目录之外。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_test_"))
        self.sandbox = self.tmp / "sandbox"     # 输出目录的父层，用来观察逃逸
        self.out = self.sandbox / "out"
        self.out.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _split(self, entries: dict, **kw):
        pkg_path = _write_zip(self.tmp / "case.apk", entries)
        pkg = sp.open_package(str(pkg_path))
        try:
            det = sp.detect(pkg)
            res = sp.split(pkg, det, self.out, make_report=False,
                           log=lambda s: None, **kw)
            return res, det
        finally:
            pkg.close()

    def test_injected_entry_cannot_escape(self):
        res, det = self._split({
            "assets/lspatch/config.json": b'{"useManager": false}',
            "assets/lspatch/modules/real.module.apk": b"PK\x03\x04module",
            "assets/lspatch/../../ESCAPED_injected.txt": b"ESCAPED",
        }, export_injected=True)

        self.assertEqual(det.prefix, "assets/lspatch/")
        self.assertEqual(list(self.tmp.rglob("ESCAPED_injected.txt")), [])
        self.assertTrue(any("跳过可疑条目" in w for w in res["warnings"]), res["warnings"])
        # 同包的正常条目照常导出，不能因为跳过恶意条目就少东西
        self.assertTrue((self.out / "注入组件" / "config.json").is_file())

    def test_payload_entry_cannot_escape(self):
        res, _ = self._split({
            "assets/lspatch/config.json": b'{"useManager": false}',
            "assets/lspatch/modules/m.apk": b"PK\x03\x04m",
            "../../ESCAPED_payload.txt": b"ESCAPED",
        }, export_payload=True)

        self.assertEqual(list(self.tmp.rglob("ESCAPED_payload.txt")), [])
        self.assertTrue(any("跳过可疑条目" in w for w in res["warnings"]), res["warnings"])

    def test_normal_split_still_works(self):
        """回归：正常的集成包仍能字节级还原原版 + 导出模块。"""
        data = _tiny_apk(self.tmp / "origin.apk", b"ORIGINAL-BYTES").read_bytes()
        res, _ = self._split({
            "assets/lspatch/config.json": b'{"useManager": false}',
            "assets/lspatch/origin.apk": data,
            "assets/lspatch/modules/mod.apk": data,
        })

        originals = [i for i in res["outputs"] if i["role"] == "original"]
        modules = [i for i in res["outputs"] if i["role"] == "module"]
        self.assertEqual(len(originals), 1)
        self.assertEqual(len(modules), 1)
        self.assertTrue(Path(originals[0]["path"]).is_file())
        self.assertEqual(Path(originals[0]["path"]).read_bytes(), data)
        self.assertTrue(originals[0]["crc_ok"])
        self.assertEqual(res["warnings"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
