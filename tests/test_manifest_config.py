# -*- coding: utf-8 -*-
"""清单瘦身回归测试：config 里的超长串（originalSignature）默认折叠成摘要。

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


def _make_patched(tmp: Path, config: dict) -> Path:
    """造一个 LSPatch 集成模式的小包，config.json 内容可控。"""
    origin = _tiny_apk(tmp / "_origin.apk", b"ORIGIN" * 400)
    module = _tiny_apk(tmp / "_module.apk", b"MODULE" * 200)
    pkg = tmp / "patched.apk"
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/lspatch/config.json", json.dumps(config))
        z.writestr("assets/lspatch/origin.apk", origin)
        z.writestr("assets/lspatch/modules/demo.module.apk", module)
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00patched")
        z.writestr("classes.dex", b"dex\n035\x00stub")
    return pkg


class SlimConfigTests(unittest.TestCase):
    """_slim_config 只动超长字符串，其它结构和类型保持原样。"""

    def test_folds_long_string(self):
        raw = "ab" * 1000                     # 2000 字符
        slim, folded = sp._slim_config({"originalSignature": raw})
        self.assertEqual(folded, 1)
        value = slim["originalSignature"]
        self.assertNotEqual(value, raw)
        self.assertIn("2000", value)
        self.assertIn("--full-manifest", value)
        self.assertLess(len(value), 100)

    def test_keeps_short_strings_and_scalars(self):
        cfg = {"useManager": False, "minApiVersion": 30, "name": "demo", "ratio": 0.5}
        slim, folded = sp._slim_config(cfg)
        self.assertEqual(folded, 0)
        self.assertEqual(slim, cfg)

    def test_boundary_is_not_folded(self):
        edge = "x" * sp._CONFIG_MAX_STR
        slim, folded = sp._slim_config({"k": edge})
        self.assertEqual(folded, 0)
        self.assertEqual(slim["k"], edge)

    def test_recurses_into_nested_dict_and_list(self):
        cfg = {"inner": {"lspConfig": ["短", "y" * 500]}, "tail": [1, 2]}
        slim, folded = sp._slim_config(cfg)
        self.assertEqual(folded, 1)
        self.assertEqual(slim["inner"]["lspConfig"][0], "短")
        self.assertNotEqual(slim["inner"]["lspConfig"][1], "y" * 500)
        self.assertEqual(slim["tail"], [1, 2])
        # 原对象不能被就地改动：报告和清单都还要用
        self.assertEqual(cfg["inner"]["lspConfig"][1], "y" * 500)


class SummaryTests(unittest.TestCase):
    """Detection.summary 的两种口径。"""

    def _det(self) -> sp.Detection:
        det = sp.Detection()
        det.found = True
        det.config = {"useManager": True, "originalSignature": "cd" * 1800}
        return det

    def test_default_is_slim_and_flagged(self):
        s = self._det().summary()
        self.assertTrue(s["config_truncated"])
        self.assertEqual(s["config"]["useManager"], True)
        self.assertNotIn("cdcdcdcd", s["config"]["originalSignature"])

    def test_full_config_keeps_everything(self):
        s = self._det().summary(full_config=True)
        self.assertFalse(s["config_truncated"])
        self.assertEqual(s["config"]["originalSignature"], "cd" * 1800)


class ManifestFileTests(unittest.TestCase):
    """端到端：真正写出来的 manifest.json 必须是瘦身后的。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sp_manifest_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.long_sig = "ab" * 1900           # 3800 字符，接近真实证书 hex 的量级
        self.pkg_path = _make_patched(
            self.tmp, {"useManager": False, "originalSignature": self.long_sig,
                       "minApiVersion": 30})

    def _run(self, **kw) -> dict:
        pkg = sp.open_package(str(self.pkg_path))
        self.addCleanup(pkg.close)
        det = sp.detect(pkg)
        out = self.tmp / f"out_{kw.get('full_manifest', False)}"
        sp.split(pkg, det, out, make_report=False, log=lambda s: None, **kw)
        return json.loads((out / "manifest.json").read_text(encoding="utf-8"))

    def test_manifest_config_is_slimmed(self):
        data = self._run()
        cfg = data["detection"]["config"]
        self.assertTrue(data["detection"]["config_truncated"])
        self.assertNotEqual(cfg["originalSignature"], self.long_sig)
        self.assertIn(str(len(self.long_sig)), cfg["originalSignature"])
        self.assertEqual(cfg["useManager"], False)
        self.assertEqual(cfg["minApiVersion"], 30)

    def test_manifest_shrinks_compared_to_full(self):
        """同样内容，精简清单必须比 --full-manifest 明显小（差出那条证书串）。"""
        self._run()
        slim_size = (self.tmp / "out_False" / "manifest.json").stat().st_size
        self._run(full_manifest=True)
        full_size = (self.tmp / "out_True" / "manifest.json").stat().st_size
        self.assertGreater(full_size - slim_size, 3000)

    def test_full_manifest_flag_keeps_raw_hex(self):
        data = self._run(full_manifest=True)
        cfg = data["detection"]["config"]
        self.assertFalse(data["detection"]["config_truncated"])
        self.assertEqual(cfg["originalSignature"], self.long_sig)

    def test_short_config_not_flagged(self):
        short = self.tmp / "short"
        short.mkdir()
        pkg_path = _make_patched(short, {"useManager": True})
        pkg = sp.open_package(str(pkg_path))
        self.addCleanup(pkg.close)
        det = sp.detect(pkg)
        out = short / "out"
        sp.split(pkg, det, out, make_report=False, log=lambda s: None)
        data = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(data["detection"]["config_truncated"])
        self.assertEqual(data["detection"]["config"]["useManager"], True)


if __name__ == "__main__":
    unittest.main()
