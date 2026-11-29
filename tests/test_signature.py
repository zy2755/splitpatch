# -*- coding: utf-8 -*-
"""签名核对回归测试：证书解析、PKCS#7 提取、三种核对结论。

跑法：python -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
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


def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 0x80:
        lb = bytes([n])
    else:
        k = (n.bit_length() + 7) // 8
        lb = bytes([0x80 | k]) + n.to_bytes(k, "big")
    return bytes([tag]) + lb + body


_OID_CN = bytes([0x55, 0x04, 0x03])                                  # 2.5.4.3
_OID_SHA256_RSA = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x0B])
_OID_SIGNED_DATA = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x07, 0x02])


def _name(cn: str) -> bytes:
    """构造一个只含 CN 的 X.509 Name。"""
    return _der(0x30, _der(0x31, _der(0x30, _der(0x06, _OID_CN)
                                        + _der(0x0C, cn.encode("utf-8")))))


def _cert(cn: str = "Test CN", serial: bytes = b"\x12\x34") -> bytes:
    """构造一张结构合法的证书（只用于测试解析逻辑，不用于验签）。"""
    alg = _der(0x30, _der(0x06, _OID_SHA256_RSA) + _der(0x05, b""))
    validity = _der(0x30, _der(0x17, b"200101000000Z") + _der(0x17, b"300101000000Z"))
    tbs = _der(0x30,
               _der(0xA0, _der(0x02, b"\x02")) +      # [0] version v3
               _der(0x02, serial) +
               alg +
               _name("Issuer CA") +
               validity +
               _name(cn))
    return _der(0x30, tbs + alg + _der(0x03, b"\x00\x01"))


def _pkcs7(cert_der: bytes) -> bytes:
    """构造最小的 PKCS#7 SignedData，里面塞一张证书。"""
    signed = _der(0x30,
                  _der(0x02, b"\x01") +
                  _der(0x31, b"") +
                  _der(0x30, b"") +
                  _der(0xA0, cert_der) +
                  _der(0x31, b""))
    return _der(0x30, _der(0x06, _OID_SIGNED_DATA) + _der(0xA0, signed))


def _apk(path: Path, cert_der: bytes | None = None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00x")
        z.writestr("classes.dex", b"dex\n035\x00x")
        if cert_der is not None:
            z.writestr("META-INF/CERT.RSA", _pkcs7(cert_der))
    return path


class CertificateParseTests(unittest.TestCase):
    def setUp(self):
        self.der = _cert()
        self.info = sp.parse_certificate(self.der)

    def test_subject_extracted(self):
        self.assertEqual(self.info["subject"].get("CN"), "Test CN")

    def test_issuer_extracted(self):
        self.assertEqual(self.info["issuer"].get("CN"), "Issuer CA")

    def test_serial_and_validity(self):
        self.assertEqual(self.info["serial"], "1234")
        self.assertEqual(self.info["not_before"], "2020-01-01 00:00:00")
        self.assertEqual(self.info["not_after"], "2030-01-01 00:00:00")

    def test_fingerprint(self):
        self.assertEqual(self.info["sha256"], hashlib.sha256(self.der).hexdigest())
        self.assertEqual(self.info["der_bytes"], len(self.der))

    def test_label_mentions_cn(self):
        self.assertIn("Test CN", sp._cert_label(self.info))


class SignatureVerdictTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sig_test_"))
        self.der = _cert()
        self.hexsig = self.der.hex()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_certificate_matches(self):
        apk = _apk(self.tmp / "a.apk", self.der)
        r = sp.inspect_signature(apk, self.hexsig)
        self.assertEqual(r["match"], "match")
        self.assertIn("v1", r["schemes"])
        self.assertEqual(len(r["restored_certs"]), 1)
        self.assertTrue(r["reason"])

    def test_different_certificate_mismatches(self):
        other = self.der[:-1] + bytes([self.der[-1] ^ 0xFF])
        apk = _apk(self.tmp / "b.apk", other)
        r = sp.inspect_signature(apk, self.hexsig)
        self.assertEqual(r["match"], "mismatch")

    def test_unsigned_restore_is_unknown(self):
        apk = _apk(self.tmp / "c.apk", None)
        r = sp.inspect_signature(apk, self.hexsig)
        self.assertEqual(r["match"], "unknown")
        self.assertEqual(r["restored_certs"], [])
        self.assertIn("没有签名", r["reason"])
        # 即使无法核对，也要把 config 记录的原厂证书信息给出来
        self.assertEqual(r["expected_cert"]["subject"]["CN"], "Test CN")

    def test_missing_config_signature_is_unknown(self):
        apk = _apk(self.tmp / "d.apk", self.der)
        r = sp.inspect_signature(apk, None)
        self.assertEqual(r["match"], "unknown")
        self.assertIn("originalSignature", r["reason"])

    def test_broken_hex_does_not_raise(self):
        apk = _apk(self.tmp / "e.apk", self.der)
        r = sp.inspect_signature(apk, "zzzz")
        self.assertEqual(r["match"], "unknown")
        self.assertIsNone(r["expected_cert"])


class SplitSignatureTests(unittest.TestCase):
    """端到端：拆分结果与 manifest 里都要带上核对结论。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sig_split_"))
        cert = _cert("Split CN")
        self.hexsig = cert.hex()
        origin = _apk(self.tmp / "origin.apk", cert)
        data = origin.read_bytes()
        self.pkg_path = self.tmp / "pkg.apk"
        with zipfile.ZipFile(self.pkg_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("assets/lspatch/config.json",
                       json.dumps({"useManager": False, "originalSignature": self.hexsig}))
            z.writestr("assets/lspatch/origin.apk", data)
            z.writestr("assets/lspatch/modules/m.apk", data)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_split_records_signature_result(self):
        pkg = sp.open_package(str(self.pkg_path))
        try:
            det = sp.detect(pkg)
            res = sp.split(pkg, det, self.tmp / "out", make_report=False,
                           log=lambda s: None)
        finally:
            pkg.close()

        self.assertEqual(res["signature"]["match"], "match")
        self.assertEqual(res["signature"]["expected_cert"]["subject"]["CN"], "Split CN")
        self.assertIn("v1", res["signature"]["schemes"])
        man = json.loads((self.tmp / "out" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man["signature"]["match"], "match")


if __name__ == "__main__":
    unittest.main(verbosity=2)
