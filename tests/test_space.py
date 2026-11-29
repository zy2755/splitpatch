# -*- coding: utf-8 -*-
"""磁盘空间预检回归测试。

跑法（零依赖，标准库即可）：
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SplitPatch"))

import splitpatch as sp  # noqa: E402


def _tiny_apk(path: Path, body: bytes) -> bytes:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00" + body)
        z.writestr("classes.dex", b"dex\n035\x00" + body)
    return path.read_bytes()


def _make_patched(tmp: Path, *, with_origin: bool = True) -> Path:
    """造一个 LSPatch 集成模式的小包（origin + module + 注入组件）。"""
    origin = _tiny_apk(tmp / "_origin.apk", b"ORIGIN" * 400)
    module = _tiny_apk(tmp / "_module.apk", b"MODULE" * 200)
    pkg = tmp / "patched.apk"
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/lspatch/config.json", json.dumps({"useManager": False}))
        if with_origin:
            z.writestr("assets/lspatch/origin.apk", origin)
        z.writestr("assets/lspatch/modules/demo.module.apk", module)
        z.writestr("assets/lspatch/loader.dex", b"dex\n035\x00" + b"L" * 3000)
        z.writestr("assets/lspatch/so/arm64-v8a/liblspatch.so", b"\x7fELF" + b"S" * 5000)
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00patched")
        z.writestr("classes.dex", b"dex\n035\x00stub")
    return pkg


class EstimateTests(unittest.TestCase):
    """估算值必须与实际写出的字节数对齐，否则预检会低估或误拦。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_space_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pkg_path = _make_patched(self.tmp)

    def _open(self):
        pkg = sp.open_package(str(self.pkg_path))
        self.addCleanup(pkg.close)
        return pkg, sp.detect(pkg)

    def test_estimate_matches_actual_bytes_written(self):
        pkg, det = self._open()
        need = sp.estimate_output_bytes(pkg, det, export_injected=True)
        out = self.tmp / "out"
        sp.split(pkg, det, out, export_injected=True, make_report=False,
                 log=lambda s: None)

        written = sum(
            p.stat().st_size for p in out.rglob("*")
            if p.is_file() and p.name not in ("manifest.json", "拆分报告.html")
        )
        self.assertEqual(written, need)
        self.assertGreater(need, 0)

    def test_injected_counted_only_when_enabled(self):
        pkg, det = self._open()
        base = sp.estimate_output_bytes(pkg, det, export_injected=False)
        with_inj = sp.estimate_output_bytes(pkg, det, export_injected=True)
        self.assertGreaterEqual(with_inj, base)
        # 注入目录里的 loader.dex + liblspatch.so 应被计入
        sizes = {e: pkg.zf.getinfo(e).file_size for e in det.injected_entries
                 if not e.endswith("/") and "/modules/" not in e
                 and not e.endswith("/origin.apk")}
        self.assertEqual(with_inj - base, sum(sizes.values()))

    def test_payload_branch_when_no_origin(self):
        sub = self.tmp / "no_origin"
        sub.mkdir()
        pkg_path = _make_patched(sub, with_origin=False)
        pkg = sp.open_package(str(pkg_path))
        self.addCleanup(pkg.close)
        det = sp.detect(pkg)
        self.assertIsNone(det.origin_entry)
        plain = sp.estimate_output_bytes(pkg, det)
        with_payload = sp.estimate_output_bytes(pkg, det, export_payload=True)
        self.assertGreater(with_payload, plain)


class PreflightTests(unittest.TestCase):
    """空间不足时必须在写任何文件之前中止。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_space2_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pkg_path = _make_patched(self.tmp)

    def _open(self):
        pkg = sp.open_package(str(self.pkg_path))
        self.addCleanup(pkg.close)
        return pkg, sp.detect(pkg)

    def test_insufficient_space_aborts_without_writing(self):
        pkg, det = self._open()
        out = self.tmp / "newdir" / "out"
        fake = types.SimpleNamespace(total=10, used=10, free=1024)  # 只剩 1 KB
        with mock.patch.object(sp.shutil, "disk_usage", return_value=fake):
            with self.assertRaises(sp.SplitError) as ctx:
                sp.split(pkg, det, out, log=lambda s: None)
        msg = str(ctx.exception)
        self.assertIn("磁盘空间不足", msg)
        self.assertIn("--ignore-space", msg)
        self.assertFalse(out.exists(), "预检失败后不应留下任何目录")

    def test_check_space_false_bypasses(self):
        pkg, det = self._open()
        out = self.tmp / "forced"
        fake = types.SimpleNamespace(total=10, used=10, free=1024)
        with mock.patch.object(sp.shutil, "disk_usage", return_value=fake):
            res = sp.split(pkg, det, out, check_space=False,
                           make_report=False, log=lambda s: None)
        self.assertTrue(out.exists())
        self.assertTrue(res["space"].get("skipped"))

    def test_space_recorded_in_manifest(self):
        pkg, det = self._open()
        out = self.tmp / "ok"
        res = sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        space = res["space"]
        self.assertTrue(space["ok"])
        self.assertGreaterEqual(space["required"], space["needed"])
        self.assertGreater(space["margin"], 0)
        on_disk = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["space"]
        self.assertEqual(on_disk["required"], space["required"])

    def test_unreadable_disk_usage_does_not_block(self):
        pkg, det = self._open()
        out = self.tmp / "unknowable"
        with mock.patch.object(sp.shutil, "disk_usage", side_effect=OSError("boom")):
            res = sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        self.assertTrue(res["space"]["ok"])  # 探测失败按放行处理
        self.assertIsNone(res["space"]["available"])

    def test_margin_has_floor(self):
        small = sp.check_free_space(self.tmp, 1000)
        self.assertGreaterEqual(small["margin"], sp._SPACE_MARGIN_MIN)


class HumanSizeTests(unittest.TestCase):
    def test_format_units(self):
        self.assertEqual(sp._human(512), "0.5 KB")
        self.assertEqual(sp._human(1048576), "1.00 MB")
        self.assertEqual(sp._human(2 << 30), "2.00 GB")


if __name__ == "__main__":
    unittest.main()
