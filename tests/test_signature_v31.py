# -*- coding: utf-8 -*-
"""APK Signing Block 回归测试：v2 / v3 / v3.1（密钥轮换）都要能读出证书。

v3.1 的 signed data 与 v3 同布局，只是 block id 不同（0x1B93AD61）。
之前只认 v2/v3，带密钥轮换的包会被误判成「还原包内没有签名」。

跑法：python -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import io
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SplitPatch"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import splitpatch as sp  # noqa: E402
from test_signature import _cert  # 复用合法结构的测试证书  # noqa: E402

V2_ID = 0x7109871A
V3_ID = 0xF05368C0
V31_ID = 0x1B93AD61


def _lp(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


def _signer_value(cert_der: bytes, v3: bool) -> bytes:
    """构造一个 signers 序列（只放一个 signer）。

    signed data = lp(digests) + lp(certificates) + lp(attributes)
    v3/v3.1 的 minSdk/maxSdk 在 signed data 之后，不影响解析。
    """
    signed = _lp(b"") + _lp(_lp(cert_der)) + _lp(b"")
    signer = _lp(signed)
    if v3:
        signer += struct.pack("<II", 21, 34)      # minSdk / maxSdk
    signer += _lp(b"") + _lp(b"fake-public-key")
    # 签名块的值 = lp( signers 序列 )，序列里每一项再是 lp(signer)
    return _lp(_lp(signer))


def _signing_block(pairs: list) -> bytes:
    # 每个 pair = uint64 长度(含 id) + uint32 id + 值
    body = b"".join(struct.pack("<Q", 4 + len(val)) + struct.pack("<I", pid) + val
                    for pid, val in pairs)
    size = len(body) + 8 + 16
    return (struct.pack("<Q", size) + body + struct.pack("<Q", size)
            + b"APK Sig Block 42")


def _apk_with_pairs(path: Path, pairs: list) -> Path:
    """写一个最小 APK，再把 Signing Block 插到中央目录与 EOCD 之间。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00signed")
        z.writestr("classes.dex", b"dex\n035\x00" + b"X" * 800)
    raw = buf.getvalue()
    if pairs:
        eocd = raw.rfind(b"PK\x05\x06")
        raw = raw[:eocd] + _signing_block(pairs) + raw[eocd:]
    path.write_bytes(raw)
    return path


class SigningBlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cert = _cert("Block Test CN")
        self.cert_sha = hashlib.sha256(self.cert).hexdigest()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _inspect(self, pairs, config_hex=None) -> dict:
        apk = _apk_with_pairs(self.tmp / f"p{len(pairs)}_{len(config_hex or '')}.apk", pairs)
        return sp.inspect_signature(apk, config_hex)

    def test_v31_block_is_recognised(self):
        """只有 v3.1 块的包（密钥轮换）必须能读出证书，不能报「无签名」。"""
        res = self._inspect([(V31_ID, _signer_value(self.cert, v3=True))])
        self.assertIn("v3.1", res["schemes"])
        self.assertEqual(len(res["restored_certs"]), 1)
        self.assertEqual(res["restored_certs"][0]["sha256"], self.cert_sha)

    def test_v31_matches_expected_certificate(self):
        """v3.1 读出的证书要能参与 match 判定，而不是一律 unknown。"""
        res = self._inspect([(V31_ID, _signer_value(self.cert, v3=True))],
                            config_hex=self.cert.hex())
        self.assertEqual(res["match"], "match")

    def test_v31_and_v3_coexist_without_duplicates(self):
        """同时带 v3 与 v3.1（同一张证书）时，证书只算一次。"""
        val = _signer_value(self.cert, v3=True)
        res = self._inspect([(V3_ID, val), (V31_ID, val)])
        self.assertEqual(res["schemes"], ["v3", "v3.1"])
        self.assertEqual(len(res["restored_certs"]), 1)

    def test_v3_signed_data_has_no_offset(self):
        """v3 的 minSdk/maxSdk 在 signed data 之后，解析时不应偏移。"""
        res = self._inspect([(V3_ID, _signer_value(self.cert, v3=True))])
        self.assertIn("v3", res["schemes"])
        self.assertEqual(len(res["restored_certs"]), 1)
        self.assertEqual(res["restored_certs"][0]["sha256"], self.cert_sha)

    def test_v2_still_works(self):
        res = self._inspect([(V2_ID, _signer_value(self.cert, v3=False))])
        self.assertEqual(res["schemes"], ["v2"])
        self.assertEqual(res["restored_certs"][0]["sha256"], self.cert_sha)

    def test_unsigned_package_is_unknown(self):
        """回归：没有任何签名块时，仍应是「无签名 / unknown」。"""
        res = self._inspect([], config_hex=self.cert.hex())
        self.assertEqual(res["schemes"], [])
        self.assertEqual(res["restored_certs"], [])
        self.assertEqual(res["match"], "unknown")
        self.assertIn("没有签名", res["reason"])

    def test_mismatch_still_detected(self):
        """v3.1 里是另一张证书时，要判 mismatch。"""
        other = _cert("Another CN")
        res = self._inspect([(V31_ID, _signer_value(other, v3=True))],
                            config_hex=self.cert.hex())
        self.assertEqual(res["match"], "mismatch")


if __name__ == "__main__":
    unittest.main()
