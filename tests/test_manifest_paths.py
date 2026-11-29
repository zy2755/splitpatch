# -*- coding: utf-8 -*-
"""清单与报告的路径脱敏回归测试。

拆分包经常被分享出去，manifest / HTML 里带着 `/Users/xxx/...` 只会泄露目录结构。
默认只写相对路径；需要原文时用 full_paths=True（CLI: --full-paths）。

跑法：python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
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


def _make_patched(tmp: Path) -> Path:
    origin = _tiny_apk(tmp / "_origin.apk", b"ORIGIN" * 300)
    module = _tiny_apk(tmp / "_module.apk", b"MODULE" * 120)
    pkg = tmp / "patched.apk"
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/lspatch/config.json", json.dumps({"useManager": False}))
        z.writestr("assets/lspatch/origin.apk", origin)
        z.writestr("assets/lspatch/modules/demo.module.apk", module)
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00patched")
        z.writestr("classes.dex", b"dex\n035\x00stub")
    return pkg


class PathRedactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_paths_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pkg_path = _make_patched(self.tmp)
        self.out = self.tmp / "out"

    def _split(self, **kw) -> dict:
        pkg = sp.open_package(str(self.pkg_path))
        self.addCleanup(pkg.close)
        det = sp.detect(pkg)
        return sp.split(pkg, det, self.out, log=lambda s: None, **kw)

    def _manifest(self) -> dict:
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))

    def test_manifest_has_no_absolute_paths(self):
        self._split()
        text = (self.out / "manifest.json").read_text(encoding="utf-8")
        data = self._manifest()

        self.assertNotIn(str(self.tmp), text)      # 不含输出目录
        self.assertNotIn(str(self.pkg_path.parent), text)
        self.assertTrue(data["paths_redacted"])
        self.assertEqual(data["output_dir"], ".")
        self.assertEqual(data["input"]["path"], "patched.apk")
        self.assertEqual(data["space"]["path"], ".")

    def test_output_paths_are_relative_posix(self):
        self._split()
        data = self._manifest()
        paths = {i["name"]: i["path"] for i in data["outputs"]}
        self.assertIn("原版软件/patched_原版.apk", paths.values())
        self.assertIn("内置模块/demo.module.apk", paths.values())
        for p in paths.values():
            self.assertNotIn(":", p)               # 不含盘符
            self.assertNotIn("\\", p)              # 统一用 /

    def test_report_also_redacted(self):
        self._split(make_report=True)
        html = (self.out / "拆分报告.html").read_text(encoding="utf-8")
        self.assertNotIn(str(self.tmp), html)
        self.assertIn("拆分报告", html)

    def test_full_paths_keeps_absolute(self):
        self._split(full_paths=True)
        data = self._manifest()
        self.assertNotIn("paths_redacted", data)
        self.assertEqual(data["output_dir"], str(self.out))
        self.assertEqual(data["input"]["path"], str(self.pkg_path))
        self.assertTrue(Path(data["outputs"][0]["path"]).is_absolute())

    def test_returned_result_still_has_absolute_paths(self):
        """脱敏只发生在写盘时；API 调用方还要用绝对路径打开目录。"""
        result = self._split()
        self.assertEqual(result["output_dir"], str(self.out))
        self.assertTrue(Path(result["outputs"][0]["path"]).is_absolute())
        self.assertTrue(Path(result["input"]["path"]).is_absolute())


if __name__ == "__main__":
    unittest.main()
