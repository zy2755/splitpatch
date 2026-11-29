# -*- coding: utf-8 -*-
"""健壮性回归测试：单个文件导出失败不能拖垮整次拆分，条目名必须先净化。

背景：模块名带制表符时，Java 端在 FileOutputStream 构造处直接抛异常、整次拆分失败；
Python 端模块循环也没有兜底。修法是「先净化名字，再给每个文件加 try/except」。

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


def _make_pkg(tmp: Path, modules: list) -> Path:
    """造一个集成包；modules 里是模块条目名，内容自动生成。"""
    origin = _tiny_apk(tmp / "_origin.apk", b"ORIGIN" * 300)
    pkg = tmp / "patched.apk"
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/lspatch/config.json", json.dumps({"useManager": False}))
        z.writestr("assets/lspatch/origin.apk", origin)
        for i, name in enumerate(modules):
            mod = _tiny_apk(tmp / f"_mod{i}.apk", f"MODULE{i}".encode() * 120)
            z.writestr(f"assets/lspatch/modules/{name}", mod)
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00patched")
        z.writestr("classes.dex", b"dex\n035\x00stub")
    return pkg


class CleanNameTests(unittest.TestCase):
    """条目名净化规则（Windows 口径）。"""

    def test_control_chars_replaced(self):
        self.assertEqual(sp._clean_name("a\tb.apk"), "a_b.apk")
        self.assertEqual(sp._clean_name("a\u0001b.apk"), "a_b.apk")

    def test_windows_forbidden_chars_replaced(self):
        self.assertEqual(sp._clean_name('demo:bad?.apk'), "demo_bad_.apk")
        self.assertEqual(sp._clean_name("a<b>c|d.apk"), "a_b_c_d.apk")

    def test_reserved_device_names_prefixed(self):
        for name in ("CON.apk", "nul.tar", "COM1.apk", "lpt9"):
            self.assertTrue(sp._clean_name(name).startswith("_"), name)

    def test_trailing_dot_and_space_removed(self):
        self.assertEqual(sp._clean_name("abc. "), "abc")
        self.assertEqual(sp._clean_name("abc..."), "abc")

    def test_path_is_stripped_to_basename(self):
        self.assertEqual(sp._clean_name("../../etc/passwd"), "passwd")
        self.assertEqual(sp._clean_name("a\\b\\c.apk"), "c.apk")

    def test_chinese_and_empty(self):
        self.assertEqual(sp._clean_name("模块.apk"), "模块.apk")
        self.assertEqual(sp._clean_name(""), "unnamed")

    def test_safe_stem_uses_same_rules(self):
        self.assertEqual(sp._safe_stem("a\tb.apk"), "a_b")
        self.assertEqual(sp._safe_stem("CON.apk"), "_CON")


class ModuleFailureTests(unittest.TestCase):
    """逐个文件兜底：坏一个就记账跳过，别把整次拆分废掉。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_robust_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _split(self, pkg_path: Path, out: Path, fake=None) -> dict:
        pkg = sp.open_package(str(pkg_path))
        self.addCleanup(pkg.close)
        det = sp.detect(pkg)
        if fake is None:
            return sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        orig = sp.extract_entry_raw

        def wrapper(raw_fp, info, dest, prog=None, cancel=None):
            hit = fake(info.filename)
            if hit:
                raise OSError(hit)
            return orig(raw_fp, info, dest, prog, cancel=cancel)

        old = sp.extract_entry_raw
        sp.extract_entry_raw = wrapper
        try:
            return sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        finally:
            sp.extract_entry_raw = old

    def test_broken_module_does_not_abort(self):
        pkg = _make_pkg(self.tmp, ["good.apk", "bad.apk", "also_good.apk"])
        out = self.tmp / "out"

        def fake(name: str):
            return "模拟写入失败" if name.endswith("bad.apk") else None

        result = self._split(pkg, out, fake=fake)

        warnings = "\n".join(result["warnings"])
        self.assertIn("bad.apk 导出失败", warnings)
        self.assertIn("其余模块继续", warnings)
        names = [i["name"] for i in result["outputs"] if i["role"] == "module"]
        self.assertEqual(sorted(names), ["also_good.apk", "good.apk"])
        self.assertTrue((out / "manifest.json").is_file())

    def test_origin_failure_keeps_modules(self):
        pkg = _make_pkg(self.tmp, ["m1.apk"])
        out = self.tmp / "out"

        def fake(name: str):
            return "模拟原版写入失败" if name.endswith("origin.apk") else None

        result = self._split(pkg, out, fake=fake)

        warnings = "\n".join(result["warnings"])
        self.assertIn("原版软件导出失败", warnings)
        self.assertIsNone(result["signature"])
        roles = [i["role"] for i in result["outputs"]]
        self.assertIn("module", roles)
        self.assertNotIn("original", roles)
        self.assertTrue((out / "manifest.json").is_file())

    def test_illegal_module_name_is_sanitised(self):
        pkg = _make_pkg(self.tmp, ['demo:bad?.apk'])
        out = self.tmp / "out"
        result = self._split(pkg, out)

        names = [i["name"] for i in result["outputs"] if i["role"] == "module"]
        self.assertEqual(names, ["demo_bad_.apk"])
        self.assertTrue((out / "内置模块" / "demo_bad_.apk").is_file())
        self.assertIn("已改写", "\n".join(result["warnings"]))

    def test_all_modules_failing_still_writes_manifest(self):
        pkg = _make_pkg(self.tmp, ["x.apk", "y.apk"])
        out = self.tmp / "out"
        result = self._split(pkg, out, fake=lambda name: "全挂" if name.endswith(".apk") else None)

        self.assertEqual([i for i in result["outputs"] if i["role"] == "module"], [])
        self.assertTrue((out / "manifest.json").is_file())
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(manifest["warnings"]), 2)


if __name__ == "__main__":
    unittest.main()
