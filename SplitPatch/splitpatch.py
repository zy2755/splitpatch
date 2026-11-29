# -*- coding: utf-8 -*-
"""
SplitPatch · 集成模式安装包拆分引擎
=====================================================================

用途
----
把 LSPatch / NPatch「集成模式(--embed)」修补出来的 APK，拆成两堆互不相干的东西：

    * 原版软件  —— 修补器完整内嵌的 assets/<ns>/origin.apk
    * 内置模块  —— assets/<ns>/modules/*.apk（例如哔哩哔哩漫游模块）

也支持外层是 .zip / .apks / .xapk 分发包（里面套着修补 APK）的情况。

为什么不能直接用 zipfile.read()
-------------------------------
LSPatch 用 apkzlib 的 NestedZip 技术，把原始 APK 以 STORED（不压缩）方式
整块对齐嵌入修补包，并且把原包内部的条目**同时登记在修补包的中央目录里**。
于是外层 ZIP 的条目在数据区上互相重叠：

    assets/lspatch/origin.apk   offset=848    csize=241561212
    assets/dexopt/baseline.prof offset=4096  csize=46201      <-- 落在上一块内部

CPython 3.13 起，zipfile.open() 会检测这种重叠并抛
    BadZipFile: Overlapped entries: '...' (possible zip bomb)
但字节本身完全完好。所以本模块自己按「中央目录的 header_offset →
local file header → 跳过 name/extra → 按 compress_size 读取」来取数据，
并用中央目录里的 CRC32 逐块校验，保证拆出来的是原封不动的原始文件。

合规说明
--------
本工具只做静态解包与文件还原，不修改、不绕过任何软件的授权/签名校验逻辑。
请只对你有权处理的安装包使用。

命令行示例
----------
    python splitpatch.py "D:\\xx\\内置模块.zip"
    python splitpatch.py patched.apk -o D:\\out --export-injected
    python splitpatch.py patched.apk --dry-run          # 只检测，不写文件
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator

__version__ = "1.3.4"
TOOL_NAME = "SplitPatch · 集成包拆分器"

# ZIP local file header: 签名/版本/标志/压缩方法/时间/日期/CRC/压缩大小/原始大小/名长/扩展长
_LOCAL_HEADER = struct.Struct("<IHHHHHIIIHH")
_LOCAL_MAGIC = b"PK\x03\x04"
_ZIP_MAGIC = b"PK\x03\x04"
_CHUNK = 1 << 20  # 1 MiB，流式读写，避免把 240MB 原包整个吃进内存
_WIN_ABS = re.compile(r"^[A-Za-z]:")  # Zip Slip 防护：Windows 盘符绝对路径

APK_SUFFIXES = {".apk", ".apks", ".xapk", ".zip"}


class SplitError(Exception):
    """可预期的、需要展示给用户的错误。"""


class SplitCancelled(SplitError):
    """用户主动取消。与真正的错误区分开，界面上不该当报错弹。"""


# ---------------------------------------------------------------------------
# 一、底层 ZIP 条目读取（本工具的核心）
# ---------------------------------------------------------------------------

def _locate_entry_data(raw_fp: BinaryIO, info: zipfile.ZipInfo) -> tuple[int, int, int]:
    """返回 (数据起始偏移, 压缩后字节数, 压缩方法)。

    注意：必须用 **local header** 里的 name_len / extra_len，不能用中央目录的。
    apkzlib 会在 local header 的 extra 里塞对齐填充（本样本 3193 字节），
    两边长度并不一致；用错的话会读到一堆脏数据。
    """
    raw_fp.seek(info.header_offset)
    header = raw_fp.read(30)
    if len(header) != 30 or header[:4] != _LOCAL_MAGIC:
        raise SplitError(f"条目 {info.filename!r} 的 local header 损坏或偏移不对")

    values = _LOCAL_HEADER.unpack(header)
    name_len, extra_len = values[9], values[10]
    raw_fp.read(name_len)
    raw_fp.read(extra_len)

    # 压缩大小以中央目录为准（若用了 data descriptor，local header 里是 0）
    csize = info.compress_size
    method = info.compress_type
    return raw_fp.tell(), csize, method


def iter_entry_raw(raw_fp: BinaryIO, info: zipfile.ZipInfo) -> Iterator[bytes]:
    """按块产出条目的**解压后**字节，绕开 zipfile 的重叠检查。"""
    start, csize, method = _locate_entry_data(raw_fp, info)
    raw_fp.seek(start)

    remaining = csize
    if method == zipfile.ZIP_STORED:
        while remaining > 0:
            buf = raw_fp.read(min(_CHUNK, remaining))
            if not buf:
                raise SplitError(f"条目 {info.filename!r} 数据被截断")
            remaining -= len(buf)
            yield buf
    elif method == zipfile.ZIP_DEFLATED:
        dec = zlib.decompressobj(-15)  # -15 = raw deflate，不要 zlib 头
        while remaining > 0:
            buf = raw_fp.read(min(_CHUNK, remaining))
            if not buf:
                raise SplitError(f"条目 {info.filename!r} 数据被截断")
            remaining -= len(buf)
            out = dec.decompress(buf)
            if out:
                yield out
        tail = dec.flush()
        if tail:
            yield tail
    else:
        raise SplitError(f"暂不支持压缩方法 {method}（条目 {info.filename!r}）")


def read_entry_raw(raw_fp: BinaryIO, info: zipfile.ZipInfo) -> tuple[bytes, bool]:
    """小条目专用：一次性读出，返回 (字节, CRC 是否吻合)。"""
    data = b"".join(iter_entry_raw(raw_fp, info))
    crc_ok = (zlib.crc32(data) & 0xFFFFFFFF) == info.CRC
    return data, crc_ok


def extract_entry_raw(
    raw_fp: BinaryIO,
    info: zipfile.ZipInfo,
    dest: Path,
    progress: Callable[[str, float], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> dict:
    """大条目专用：边读边写到 dest，同时算 CRC32 / SHA-256，返回校验信息。

    cancel 会在每个分块（1 MiB）之间检查一次，所以 240 MB 的包也能在
    一秒内停下来，而不是等整块写完。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    crc = 0
    sha = hashlib.sha256()
    written = 0
    with open(dest, "wb") as out:
        for buf in iter_entry_raw(raw_fp, info):
            if cancel is not None and cancel():
                raise SplitCancelled("已取消")
            out.write(buf)
            crc = zlib.crc32(buf, crc)
            sha.update(buf)
            written += len(buf)
            if progress and info.compress_size:
                ratio = min(1.0, written / max(1, info.file_size))
                progress(f"正在还原 {dest.name} … {written / 1048576:.1f} MB", ratio)
    crc &= 0xFFFFFFFF
    return {
        "size": written,
        "crc32": f"{crc:08x}",
        "expected_crc32": f"{info.CRC:08x}",
        "crc_ok": crc == info.CRC,
        "sha256": sha.hexdigest(),
    }


# ---------------------------------------------------------------------------
# 二、输入加载：把 apk / zip / apks 统一成一个可随机访问的 APK 文件
# ---------------------------------------------------------------------------

@dataclass
class Package:
    path: Path                      # 实际被分析的 APK（可能是临时抽出来的）
    display_name: str               # 分发包里那个 APK 的名字，用于命名输出
    source: Path                    # 用户最初选择的文件
    temp_dir: Path | None = None
    zf: zipfile.ZipFile | None = None
    raw_fp: BinaryIO | None = None

    def close(self) -> None:
        if self.raw_fp:
            self.raw_fp.close()
            self.raw_fp = None
        if self.zf:
            self.zf.close()
            self.zf = None
        # 只清理本工具自己创建的临时目录
        if self.temp_dir and self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _open_apk(path: Path, source: Path, display_name: str, temp_dir: Path | None) -> Package:
    # ZipFile 传路径字符串，让它自己管理自己的句柄；raw_fp 另开一个独立句柄，
    # 两者 seek 互不干扰（zipfile 每次读都会重新定位，底层读取也会重新定位）。
    try:
        zf = zipfile.ZipFile(path)
    except Exception:
        raise SplitError(f"不是有效的 ZIP/APK 文件：{path}")
    try:
        raw_fp = open(path, "rb")
    except Exception:
        zf.close()
        raise
    return Package(path, display_name, source, temp_dir, zf, raw_fp)


def open_package(
    source: str | Path,
    log: Callable[[str], None] = print,
    progress: Callable[[str, float], None] | None = None,
) -> Package:
    """支持三种输入：裸 APK、单 APK 分发 ZIP、多 APK 的 .apks/.xapk。"""
    src = Path(source).expanduser()
    if not src.is_file():
        raise SplitError(f"文件不存在：{src}")
    if src.suffix.lower() not in APK_SUFFIXES:
        raise SplitError(f"不支持的文件类型 {src.suffix}，请选 .apk / .zip / .apks / .xapk")

    if src.suffix.lower() == ".apk":
        return _open_apk(src, src, src.name, None)

    # 外层是分发包：把里面的 APK 抽到临时目录，之后用普通文件随机访问。
    # 不直接嵌套 ZipFile 是因为 ZipExtFile.seek() 对 deflate 流代价很高，
    # 从 240MB 处往回跳会反复解压整条流，慢得离谱。
    temp_dir = Path(tempfile.mkdtemp(prefix="splitpatch_"))
    first: tuple[Path, str] | None = None
    with zipfile.ZipFile(src) as outer:
        apks = [i for i in outer.infolist() if i.filename.lower().endswith(".apk")]
        if not apks:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise SplitError(f"分发包里没找到 .apk：{src.name}")
        # 优先大的（主包）；抽一个测一个，命中就停，避免把整组 split APK 都展开
        apks.sort(key=lambda i: i.file_size, reverse=True)
        for idx, info in enumerate(apks[:8]):
            safe = temp_dir / f"candidate_{idx}.apk"
            name = Path(info.filename).name
            log(f"展开分发包：{info.filename}（{info.file_size / 1048576:.1f} MB）")
            with outer.open(info) as fin, open(safe, "wb") as fout:
                shutil.copyfileobj(fin, fout, _CHUNK)
            if first is None:
                first = (safe, name)
            pkg = _open_apk(safe, src, name, temp_dir)
            if detect(pkg).found:
                log(f"定位到修补包：{name}")
                return pkg
            pkg.close()

    # 都不带注入结构，就返回最大的那个，交给 detect 给出诊断
    log("未在分发包中找到明显的集成注入结构，按主包继续分析")
    assert first is not None
    return _open_apk(first[0], src, first[1], temp_dir)


# ---------------------------------------------------------------------------
# 三、检测：找出修补器塞进来的东西
# ---------------------------------------------------------------------------

# 常见的注入文件名（不同版本/分支略有差异，全部按名字模糊匹配）
_LOADER_NAMES = ("loader.dex", "loader.bin", "metaloader.dex", "mtprovider.dex")
_CONFIG_KEYS = ("useManager", "sigBypassLevel", "originalSignature", "appComponentFactory", "lspConfig")

# 清单里单条字符串超过这个长度就折叠 —— 典型是 originalSignature，
# 它是整张证书的 hex（约 3~6 KB），贴进 manifest 会把文件撑大好几倍。
_CONFIG_MAX_STR = 200


def _slim_config(value, max_str: int = _CONFIG_MAX_STR) -> tuple:
    """递归折叠配置里的超长字符串，返回 (精简后的值, 折叠条数)。

    只做展示瘦身，不改动拆分结果本身：证书指纹在 signature.expected_cert.sha256 里
    完整保留，想看原文可用 --full-manifest。
    """
    if isinstance(value, str):
        if len(value) > max_str:
            return f"<已省略 {len(value)} 字符，需要原文请用 --full-manifest>", 1
        return value, 0
    if isinstance(value, dict):
        out: dict = {}
        folded = 0
        for k, v in value.items():
            out[k], n = _slim_config(v, max_str)
            folded += n
        return out, folded
    if isinstance(value, list):
        out_list: list = []
        folded = 0
        for v in value:
            slim, n = _slim_config(v, max_str)
            out_list.append(slim)
            folded += n
        return out_list, folded
    return value, 0


@dataclass
class Detection:
    found: bool = False
    framework: str = "未识别"
    mode: str = "未知"
    prefix: str = ""                # 例如 assets/lspatch/
    origin_entry: str | None = None
    module_entries: list[str] = field(default_factory=list)
    loader_entries: list[str] = field(default_factory=list)
    config_entry: str | None = None
    so_entries: list[str] = field(default_factory=list)
    injected_entries: list[str] = field(default_factory=list)
    config: dict = field(default_factory=dict)
    score: int = 0
    notes: list[str] = field(default_factory=list)
    total_entries: int = 0

    def summary(self, full_config: bool = False) -> dict:
        config, folded = (self.config, 0) if full_config else _slim_config(self.config)
        return {
            "found": self.found,
            "framework": self.framework,
            "mode": self.mode,
            "prefix": self.prefix,
            "origin_entry": self.origin_entry,
            "modules": self.module_entries,
            "config": config,
            "config_truncated": folded > 0,
            "notes": self.notes,
            "score": self.score,
            "total_entries": self.total_entries,
        }


def detect(pkg: Package, silent: bool = False) -> Detection:
    """扫描中央目录，按目录分组给候选"注入目录"打分，选最强的一个。

    不写死 assets/lspatch 或 assets/npatch：有些分支会改目录名规避检测，
    所以只要某目录下出现 origin.apk / modules/*.apk / config.json 的组合就认。
    """
    assert pkg.zf is not None
    names = pkg.zf.namelist()
    det = Detection(total_entries=len(names))

    # 先找「注入根目录」。注意 modules/*.apk、so/<abi>/*.so 在更下一级，
    # 不能按它们的直接父目录分组，否则模块会被算成另一个组而漏掉。
    roots: set[str] = set()
    for n in names:
        if not n.startswith("assets/") or n.endswith("/"):
            continue
        root = None
        if n.endswith("/origin.apk") or n.endswith("/config.json") or n.endswith(_LOADER_NAMES):
            root = n.rsplit("/", 1)[0] + "/"
        elif "/modules/" in n and n.lower().endswith(".apk"):
            root = n.split("/modules/", 1)[0] + "/"
        elif "/so/" in n and n.lower().endswith(".so"):
            root = n.split("/so/", 1)[0] + "/"
        # 至少是 assets/<seg>/ 这一级，避免把整个 assets/ 当成一个候选
        if root and root.count("/") >= 2:
            roots.add(root)
    # 若某 root 是另一个 root 的前缀，只保留外层那个（合并嵌套候选）
    roots = {r for r in roots if not any(o != r and r.startswith(o) for o in roots)}

    best_prefix, best_files, best_score = "", [], 0
    for prefix in sorted(roots):
        files = [n for n in names if n.startswith(prefix)]
        score = 0
        if any(f.endswith("/origin.apk") for f in files):
            score += 5
        mods = [f for f in files if "/modules/" in f and f.lower().endswith(".apk")]
        score += min(6, 3 * len(mods))
        if any(f.endswith("/config.json") for f in files):
            score += 3
        if any(f.endswith(_LOADER_NAMES) for f in files):
            score += 2
        seg = prefix.split("/")[1].lower() if "/" in prefix else ""
        if any(k in seg for k in ("lspatch", "npatch", "lsp")):
            score += 2
        if score > best_score:
            best_prefix, best_files, best_score = prefix, files, score

    if best_score < 3:
        det.notes.append("未发现 LSPatch/NPatch 集成注入结构，可能不是集成模式打包的软件。")
        return det

    det.found = True
    det.score = best_score
    det.prefix = best_prefix
    det.origin_entry = next((f for f in best_files if f.endswith("/origin.apk")), None)
    det.module_entries = sorted(f for f in best_files if "/modules/" in f and f.lower().endswith(".apk"))
    det.loader_entries = sorted(f for f in best_files if f.endswith(_LOADER_NAMES))
    det.so_entries = sorted(f for f in best_files if "/so/" in f and f.lower().endswith(".so"))
    det.config_entry = next((f for f in best_files if f.endswith("/config.json")), None)
    det.injected_entries = sorted(
        n for n in names if n.startswith(best_prefix.rstrip("/") + "/")
    )

    # 读配置（小文件，直接走底层读法，顺便验 CRC）
    if det.config_entry and pkg.raw_fp:
        try:
            raw, ok = read_entry_raw(pkg.raw_fp, pkg.zf.getinfo(det.config_entry))
            det.config = json.loads(raw.decode("utf-8", "replace"))
            if not ok:
                det.notes.append("config.json 的 CRC 校验不通过，元信息可能不完整。")
        except Exception as exc:
            det.notes.append(f"config.json 解析失败：{exc}")

    # 判定框架
    seg = best_prefix.split("/")[1].lower() if "/" in best_prefix else ""
    if "npatch" in seg:
        det.framework = "NPatch"
    elif "lspatch" in seg or "lsp" in seg or "lspConfig" in det.config:
        det.framework = "LSPatch"
    else:
        det.framework = "LSPatch / NPatch 系（目录名已改写）"

    # 判定模式
    use_manager = det.config.get("useManager")
    if det.module_entries and use_manager is False:
        det.mode = "集成模式（--embed，模块已内置）"
    elif det.module_entries:
        det.mode = "内置模块（配置未声明 useManager）"
    elif use_manager is True:
        det.mode = "本地模式（--manager，无内置模块）"
    else:
        det.mode = "未内置模块"

    # 补充诊断
    if det.origin_entry:
        info = pkg.zf.getinfo(det.origin_entry)
        det.notes.append(
            f"发现内嵌原始 APK（{info.file_size / 1048576:.1f} MB，"
            f"STORED 对齐存放），可字节级还原。"
        )
        # 检测 NestedZip 重叠：原包内部条目被登记到外层目录里
        overlapping = sum(
            1 for i in pkg.zf.infolist()
            if info.header_offset < i.header_offset < info.header_offset + info.compress_size
        )
        if overlapping:
            det.notes.append(
                f"内嵌原包的 {overlapping} 个条目也被登记在外层中央目录、共享同一数据区"
                "（NestedZip 重叠），标准 zipfile 会误判为 zip bomb，本工具用底层读取绕过。"
            )
    else:
        det.notes.append("该包未内嵌 origin.apk，无法字节级还原原版软件；仍可提取内置模块。")

    if det.config.get("originalSignature"):
        det.notes.append("配置里记录了原厂签名摘要，可用于核对还原包的来源。")
    if det.config.get("appComponentFactory"):
        det.notes.append(
            f"原始 AppComponentFactory：{det.config['appComponentFactory']}"
            "（修补时被换成加载器 stub，还原包里不需要改回）"
        )
    return det


# ---------------------------------------------------------------------------
# 四、拆分
# ---------------------------------------------------------------------------

@dataclass
class OutputItem:
    role: str                 # original | module | injected | payload
    name: str
    path: str
    source_entry: str
    size: int = 0
    sha256: str = ""
    crc_ok: bool | None = None
    apk_valid: bool | None = None
    entries: int | None = None
    dex_count: int | None = None
    note: str = ""


def _apk_stats(path: Path) -> dict:
    """检查拆出来的 APK 是不是一个能正常打开的 ZIP，并数一下 dex / 条目。"""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            return {
                "apk_valid": True,
                "entries": len(names),
                "has_manifest": "AndroidManifest.xml" in names,
                "dex_count": len([n for n in names if re.match(r"classes\d*\.dex$", n)]),
                "sig_files": [n for n in names if n.startswith("META-INF/")
                              and n.upper().endswith((".RSA", ".SF", ".MF", ".DSA", ".EC"))],
            }
    except Exception as exc:
        return {"apk_valid": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# 签名核对：X.509 / PKCS#7 / APK Signing Block
# ---------------------------------------------------------------------------

_SIG_SUFFIXES = (".RSA", ".DSA", ".EC")
_V2_BLOCK_ID = 0x7109871A
_V3_BLOCK_ID = 0xF05368C0
# v3.1 是「密钥轮换」方案，商店分发的 App 大量在用；signed data 布局与 v3 相同。
_V31_BLOCK_ID = 0x1B93AD61
_OID_NAMES = {
    "2.5.4.3": "CN", "2.5.4.6": "C", "2.5.4.7": "L",
    "2.5.4.8": "ST", "2.5.4.10": "O", "2.5.4.11": "OU",
}


def _der_tlv(data: bytes, pos: int) -> tuple[int, int, int, int]:
    """读一个 DER TLV，返回 (tag, 值起始, 值长度, 下一个 TLV 的位置)。"""
    if pos + 2 > len(data):
        raise SplitError("DER 数据截断")
    tag = data[pos]
    pos += 1
    first = data[pos]
    pos += 1
    if first & 0x80:
        n = first & 0x7F
        if n == 0 or n > 4 or pos + n > len(data):
            raise SplitError("DER 长度编码不支持")
        length = int.from_bytes(data[pos:pos + n], "big")
        pos += n
    else:
        length = first
    if pos + length > len(data):
        raise SplitError("DER 长度超出数据范围")
    return tag, pos, length, pos + length


def _oid_text(raw: bytes) -> str:
    if not raw:
        return ""
    first = raw[0]
    parts = [str(first // 40), str(first % 40)]
    val = 0
    for b in raw[1:]:
        val = (val << 7) | (b & 0x7F)
        if not b & 0x80:
            parts.append(str(val))
            val = 0
    return ".".join(parts)


def _parse_name(der: bytes, start: int, end: int) -> dict:
    """解析 X.509 Name（SEQUENCE OF SET OF {OID, 值}），只留常见的几个字段。"""
    out: dict = {}
    pos = start
    while pos < end:
        _, vs, vl, nxt = _der_tlv(der, pos)          # SET
        p = vs
        while p < vs + vl:
            _, svs, _, snxt = _der_tlv(der, p)       # SEQUENCE
            _, ovs, ovl, onxt = _der_tlv(der, svs)   # OID
            oid = _oid_text(der[ovs:ovs + ovl])
            _, vvs, vvl, _ = _der_tlv(der, onxt)     # 值
            out.setdefault(_OID_NAMES.get(oid, oid),
                           der[vvs:vvs + vvl].decode("utf-8", "replace"))
            p = snxt
        pos = nxt
    return out


def _der_time(raw: bytes) -> str:
    s = raw.decode("ascii", "replace")
    try:
        if len(s) == 13 and s.endswith("Z"):      # UTCTime YYMMDDHHMMSSZ
            yy = int(s[:2])
            year = 2000 + yy if yy < 50 else 1900 + yy
            return f"{year}-{s[2:4]}-{s[4:6]} {s[6:8]}:{s[8:10]}:{s[10:12]}"
        if len(s) == 15 and s.endswith("Z"):      # GeneralizedTime
            return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
    except ValueError:
        pass
    return s


def parse_certificate(der: bytes) -> dict:
    """从证书 DER 里取出核对用字段。只做身份识别，不做签名验签。"""
    _, vs, _, _ = _der_tlv(der, 0)                   # Certificate
    _, tvs, tvl, _ = _der_tlv(der, vs)               # tbsCertificate
    pos = tvs
    if der[pos] == 0xA0:                             # [0] version
        _, _, _, pos = _der_tlv(der, pos)
    _, svs, svl, pos = _der_tlv(der, pos)            # serialNumber
    serial = der[svs:svs + svl].hex()
    _, _, _, pos = _der_tlv(der, pos)                # signature AlgorithmIdentifier
    _, ivs, ivl, pos = _der_tlv(der, pos)            # issuer
    issuer = _parse_name(der, ivs, ivs + ivl)
    _, vvs, _, pos = _der_tlv(der, pos)              # validity
    _, nbs, nbl, p2 = _der_tlv(der, vvs)
    _, nas, nal, _ = _der_tlv(der, p2)
    _, sus, sul, _ = _der_tlv(der, pos)              # subject
    subject = _parse_name(der, sus, sus + sul)
    return {
        "sha256": hashlib.sha256(der).hexdigest(),
        "subject": subject,
        "issuer": issuer,
        "serial": serial,
        "not_before": _der_time(der[nbs:nbs + nbl]),
        "not_after": _der_time(der[nas:nas + nal]),
        "der_bytes": len(der),
    }


def _certs_from_pkcs7(data: bytes) -> list:
    """从 v1 签名块（META-INF/*.RSA|DSA|EC，PKCS#7 SignedData）里取证书 DER。"""
    out: list = []
    try:
        _, vs, _, _ = _der_tlv(data, 0)              # ContentInfo
        _, _, _, pos = _der_tlv(data, vs)            # contentType
        _, cvs, _, _ = _der_tlv(data, pos)           # [0] EXPLICIT
        _, svs, svl, _ = _der_tlv(data, cvs)         # SignedData
        p, send = svs, svs + svl
        while p < send:
            tag, s, l, nxt = _der_tlv(data, p)
            if tag == 0xA0:                          # certificates [0] IMPLICIT
                q = s
                while q < s + l:
                    t2, _, _, n2 = _der_tlv(data, q)
                    if t2 == 0x30:                   # Certificate
                        out.append(data[q:n2])
                    q = n2
                break
            p = nxt
    except SplitError:
        return out
    return out


def _read_signing_block(fp, file_size: int) -> dict:
    """读 APK Signing Block（位于中央目录与 EOCD 之间），返回 {pair_id: value}。"""
    span = min(file_size, 1 << 20)
    fp.seek(file_size - span)
    tail = fp.read()
    idx = tail.rfind(b"APK Sig Block 42")
    if idx < 8:
        return {}
    size2 = struct.unpack("<Q", tail[idx - 8:idx])[0]
    start = idx + 16 - size2 - 8
    if start < 0 or start >= len(tail):
        return {}
    block = tail[start:idx + 16]
    pairs: dict = {}
    pos, limit = 8, len(block) - 24
    while pos + 12 <= limit:
        ln = struct.unpack("<Q", block[pos:pos + 8])[0]
        if ln < 4 or pos + 8 + ln > len(block):
            break
        pid = struct.unpack("<I", block[pos + 8:pos + 12])[0]
        pairs[pid] = block[pos + 12:pos + 8 + ln]
        pos += 8 + ln
    return pairs


def _lp(data: bytes, pos: int) -> tuple:
    """读一个 uint32 小端长度前缀的块。"""
    if pos + 4 > len(data):
        raise SplitError("长度前缀截断")
    n = struct.unpack("<I", data[pos:pos + 4])[0]
    if pos + 4 + n > len(data):
        raise SplitError("长度前缀超出范围")
    return data[pos + 4:pos + 4 + n], pos + 4 + n


def _certs_from_v2_block(value: bytes) -> list:
    """解析 v2 / v3 / v3.1 签名块的 signers → signed data → certificates。

    三种方案的 signed data 布局一致（digests、certificates、附加属性），
    v3/v3.1 的 minSdk/maxSdk 在 signed data **之后**，不影响这里的读取。
    """
    out: list = []
    signers, _ = _lp(value, 0)
    pos = 0
    while pos < len(signers):
        signer, pos = _lp(signers, pos)
        signed, _ = _lp(signer, 0)
        # 注意：偏移必须相对 signed 自己算，不能复用读 signer 时的游标
        _, inner = _lp(signed, 0)                    # digests
        certs, _ = _lp(signed, inner)                # certificates
        q = 0
        while q < len(certs):
            cert, q = _lp(certs, q)
            out.append(cert)
    return out


def inspect_signature(apk_path: str | Path, config_hex: str | None) -> dict:
    """核对还原出的 APK 与原包 config 里记录的原厂证书。

    match: match（一致）/ mismatch（不一致）/ unknown（无法核对）
    注意：很多修补器（如 LSPatch）保存原版时会把签名剥掉，此时只能给出
    config 记录的原厂证书指纹，供与官方渠道的安装包人工比对。
    """
    res = {
        "match": "unknown",
        "reason": "",
        "schemes": [],
        "restored_certs": [],
        "expected_cert": None,
    }
    expected_der = None
    if config_hex:
        try:
            expected_der = bytes.fromhex(config_hex)
            res["expected_cert"] = parse_certificate(expected_der)
        except (ValueError, SplitError):
            res["expected_cert"] = None

    certs: list = []
    try:
        with zipfile.ZipFile(apk_path) as zf:
            for n in zf.namelist():
                if n.startswith("META-INF/") and n.upper().endswith(_SIG_SUFFIXES):
                    if "v1" not in res["schemes"]:
                        res["schemes"].append("v1")
                    certs.extend(_certs_from_pkcs7(zf.read(n)))
    except (zipfile.BadZipFile, OSError):
        pass

    try:
        size = Path(apk_path).stat().st_size
        with open(apk_path, "rb") as fp:
            pairs = _read_signing_block(fp, size)
        for pid, label in ((_V2_BLOCK_ID, "v2"), (_V3_BLOCK_ID, "v3"), (_V31_BLOCK_ID, "v3.1")):
            if pid in pairs:
                res["schemes"].append(label)
                try:
                    certs.extend(_certs_from_v2_block(pairs[pid]))
                except SplitError:
                    pass
    except OSError:
        pass

    seen: set = set()
    for der in certs:
        fp_ = hashlib.sha256(der).hexdigest()
        if fp_ in seen:
            continue
        seen.add(fp_)
        try:
            res["restored_certs"].append(parse_certificate(der))
        except SplitError:
            res["restored_certs"].append({"sha256": fp_, "der_bytes": len(der)})

    if expected_der is None:
        res["reason"] = "config.json 未记录原厂证书（originalSignature），无法核对"
    elif not res["restored_certs"]:
        res["reason"] = ("还原包内没有签名——修补器保存原版时已剥离 META-INF 与签名块，"
                         "无法自动核对；上方是 config 记录的原厂证书指纹，可与官方包比对")
    elif any(c.get("sha256") == res["expected_cert"]["sha256"]
             for c in res["restored_certs"]):
        res["match"] = "match"
        res["reason"] = "还原包签名证书与 config 记录的原厂证书一致"
    else:
        res["match"] = "mismatch"
        res["reason"] = "还原包签名证书与 config 记录的原厂证书不一致"
    return res


def _cert_label(c: dict | None) -> str:
    """把证书信息压成一行，便于日志/报告展示。"""
    if not c:
        return "（无）"
    s = c.get("subject") or {}
    who = s.get("CN") or s.get("O") or "未命名"
    org = s.get("O")
    tail = f" · {org}" if org and org != who else ""
    return f"{who}{tail} · {c.get('sha256', '')[:16]}…"


_WIN_RESERVED = ({"CON", "PRN", "AUX", "NUL"}
                 | {f"COM{i}" for i in range(1, 10)}
                 | {f"LPT{i}" for i in range(1, 10)})
_BAD_NAME_CHARS = '<>:"/\\|?*'


def _clean_name(name: str) -> str:
    """把条目名压成一个各平台都能创建的文件名（只保留最后一段）。

    ZIP 条目名可以是任意字节，但 Windows 不允许 <>:"/\\|?* 与控制字符，
    也不允许结尾的空格/点、以及 CON/NUL 这类设备名。不净化的话，
    一个畸形条目就能让整次拆分在写文件时失败。
    """
    base = Path(name.replace("\\", "/")).name or "unnamed"
    out = "".join(
        "_" if (c in _BAD_NAME_CHARS or ord(c) < 32 or ord(c) == 127) else c
        for c in base
    ).strip().rstrip(".")
    if not out:
        return "unnamed"
    if out.split(".")[0].upper() in _WIN_RESERVED:
        out = "_" + out
    return out


def _safe_stem(name: str) -> str:
    """取文件名主干（不含扩展名），用于拼「<名字>_原版.apk」。"""
    return Path(_clean_name(name)).stem or "output"


def _safe_rel(rel: str) -> str | None:
    """净化 ZIP 条目里的相对路径，返回 None 表示可疑、必须跳过。

    ZIP 的条目名完全由打包方控制，可以塞进 "../" 把文件写到输出目录之外
    （Zip Slip）。这里采取「宁可跳过、不做修正」的策略：只要出现绝对路径、
    Windows 盘符、UNC 前缀、"." / ".." / 空段或控制字符，一律拒绝。
    """
    if not rel:
        return None
    r = rel.replace("\\", "/")
    if r.startswith("/") or _WIN_ABS.match(r):
        return None
    for seg in r.split("/"):
        if seg in ("", ".", ".."):
            return None
        if any(ord(ch) < 32 for ch in seg):
            return None
        if seg != seg.strip():  # 尾部空格/点在 Windows 上会被截断，可能绕过检查
            return None
    return r


def _safe_join(base: Path, rel: str) -> Path | None:
    """把 rel 安全地拼到 base 下；越界返回 None。

    双保险：先按规则净化，再用 resolve() 复核一次最终路径确实落在 base 内。
    """
    safe = _safe_rel(rel)
    if safe is None:
        return None
    dest = (base / safe).resolve()
    try:
        dest.relative_to(base.resolve())
    except ValueError:
        return None
    return dest


_SPACE_MARGIN_MIN = 32 * 1048576  # 32 MiB：manifest / 报告 / 文件系统元数据的余量
_SPACE_BIG_ENTRY = 64 * 1048576  # 与注入组件导出的兜底阈值保持一致


def _human(n: int) -> str:
    """把字节数写成人看的大小（GB / MB / KB）。"""
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GB"
    if n >= 1048576:
        return f"{n / 1048576:.2f} MB"
    return f"{n / 1024:.1f} KB"


def estimate_output_bytes(
    pkg: Package,
    det: Detection,
    *,
    export_injected: bool = False,
    export_payload: bool = False,
) -> int:
    """估算本次拆分会写出多少字节。

    必须与 split() 里的导出条件逐条对齐，否则预检会低估：
    输出都是**解压后**的原始大小，所以直接用中央目录里的 file_size 累加。
    """
    total = 0

    if det.origin_entry:
        try:
            total += pkg.zf.getinfo(det.origin_entry).file_size
        except KeyError:
            pass

    for entry in det.module_entries:
        try:
            total += pkg.zf.getinfo(entry).file_size
        except KeyError:
            pass

    if export_injected:
        for entry in det.injected_entries:
            if entry.endswith("/") or entry.endswith("/origin.apk"):
                continue
            if "/modules/" in entry and entry.lower().endswith(".apk"):
                continue
            try:
                size = pkg.zf.getinfo(entry).file_size
            except KeyError:
                continue
            if size > _SPACE_BIG_ENTRY:
                continue
            total += size

    if export_payload and not det.origin_entry:
        for info in pkg.zf.infolist():
            n = info.filename
            if n.endswith("/") or n.startswith(det.prefix) or n.startswith("META-INF/"):
                continue
            total += info.file_size

    return total


def _existing_ancestor(path: Path) -> Path:
    """找到 path 最近的已存在祖先；输出目录还没建时也能探测所在磁盘。"""
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:  # 到根了
            break
        cur = parent
    return cur


def check_free_space(out: Path, needed: int, *, margin: int | None = None) -> dict:
    """检查输出所在磁盘的可用空间，返回一份可写进清单的字典。"""
    probe = _existing_ancestor(out)
    try:
        usage = shutil.disk_usage(probe)
        available = usage.free
        error = None
    except OSError as exc:  # 探测失败不该拦住拆分本身
        return {
            "ok": True, "path": str(probe), "needed": needed,
            "required": needed, "margin": 0, "available": None,
            "note": f"无法读取磁盘可用空间（{exc}），已跳过预检",
        }

    if margin is None:
        margin = max(_SPACE_MARGIN_MIN, needed // 20)  # 至少 32 MiB，或需求的 5%
    required = needed + margin
    return {
        "ok": available >= required,
        "path": str(probe),
        "needed": needed,
        "margin": margin,
        "required": required,
        "available": available,
    }


def _space_error(space: dict, out: Path) -> SplitError:
    return SplitError(
        "磁盘空间不足，已中止（未写入任何文件）。\n"
        f"  需要约 {_human(space['required'])}"
        f"（输出 {_human(space['needed'])} + 余量 {_human(space['margin'])}）\n"
        f"  可用仅 {_human(space['available'] or 0)}\n"
        f"  目标位置：{out}\n"
        "请清理空间，或换一个可用空间更大的输出目录后重试。\n"
        "（确实要跳过预检可加 --ignore-space）"
    )


def split(
    pkg: Package,
    det: Detection,
    outdir: str | Path,
    *,
    export_injected: bool = False,
    export_payload: bool = False,
    make_report: bool = True,
    check_space: bool = True,
    full_manifest: bool = False,
    full_paths: bool = False,
    cancel: Callable[[], bool] | None = None,
    log: Callable[[str], None] = print,
    progress: Callable[[str, float], None] | None = None,
) -> dict:
    """执行拆分，返回完整结果字典（同时写 manifest.json 与 HTML 报告）。

    cancel: 无参回调，返回 True 表示用户已请求取消。取消会抛 SplitCancelled，
    并删掉正在写的那半个文件；已完成的产物保留（清单不会生成，所以一眼能看出不完整）。
    """
    assert pkg.zf is not None and pkg.raw_fp is not None
    out = Path(outdir).expanduser()
    items: list[OutputItem] = []
    warnings: list[str] = []
    signature: dict | None = None
    input_sha256: str = ""

    def tick(text: str, pct: float) -> None:
        log(text)
        if progress:
            progress(text, pct)

    def stopped() -> None:
        """每个阶段、每个文件、每个分块之间都可以在这里被打断。"""
        if cancel is not None and cancel():
            raise SplitCancelled("已取消")

    def take(info: zipfile.ZipInfo, dest: Path,
             prog: Callable[[str, float], None] | None = None) -> dict:
        """导出单个条目；被取消时删掉写了一半的文件，别留 200 MB 垃圾。"""
        stopped()
        try:
            return extract_entry_raw(pkg.raw_fp, info, dest, prog, cancel=cancel)
        except (SplitCancelled, KeyboardInterrupt):
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # ---- 0. 磁盘空间预检（写任何文件之前）---------------------------------
    needed = estimate_output_bytes(
        pkg, det, export_injected=export_injected, export_payload=export_payload)
    if check_space:
        space = check_free_space(out, needed)
        if not space["ok"]:
            raise _space_error(space, out)  # 此时输出目录还没建，没有半成品
        if space.get("available") is None:
            tick("空间预检：" + space.get("note", "已跳过"), 0.01)
        else:
            tick(f"空间预检通过：需 {_human(space['required'])}，"
                 f"可用 {_human(space['available'])}（{space['path']}）", 0.01)
    else:
        space = {"ok": True, "skipped": True, "needed": needed,
                 "required": needed, "margin": 0, "available": None}
        tick("已跳过空间预检（--ignore-space）", 0.01)

    out.mkdir(parents=True, exist_ok=True)

    # 输入文件的 SHA-256 放在这里算（进度条阶段），而不是拆分完成后才补读一遍整包，
    # 免得用户看到「完成」了又卡上半秒。大输入文件这一遍读是必须的，但要在进度里体现。
    tick("计算输入文件 SHA-256…", 0.02)
    input_sha256 = _sha256_of(pkg.source)

    # ---- 1. 原版软件 ------------------------------------------------------
    if det.origin_entry:
        info = pkg.zf.getinfo(det.origin_entry)
        name = f"{_safe_stem(pkg.display_name)}_原版.apk"
        dest = out / "原版软件" / name
        tick(f"还原原版软件 → 原版软件/{name}", 0.05)
        verify = None
        try:
            verify = take(info, dest, progress)
        except SplitCancelled:
            raise
        except Exception as exc:
            # 原版写不出来（路径异常、磁盘满）也别把整次拆分废掉：模块照样导出
            warnings.append(f"原版软件导出失败：{exc}；模块仍会继续导出")
        if verify is not None:
            stats = _apk_stats(dest)
            if not verify["crc_ok"]:
                warnings.append("原版 APK 的 CRC 与中央目录不一致，文件可能已损坏，请勿直接安装。")
            if not stats.get("apk_valid"):
                warnings.append(f"还原出的原版 APK 无法作为 ZIP 打开：{stats.get('error')}")
            items.append(OutputItem(
                role="original", name=name, path=str(dest),
                source_entry=det.origin_entry, size=verify["size"],
                sha256=verify["sha256"], crc_ok=verify["crc_ok"],
                apk_valid=stats.get("apk_valid"), entries=stats.get("entries"),
                dex_count=stats.get("dex_count"),
                note="修补器内嵌的原始 APK 字节；原厂签名是否保留见「签名核对」结果",
            ))
            # 签名核对：还原包内签名 vs config.json 记录的原厂证书
            cfg_sig = det.config.get("originalSignature") if det.config else None
            signature = inspect_signature(dest, cfg_sig)
            if signature["match"] == "mismatch":
                warnings.append("签名核对不一致：" + signature["reason"] + "，请勿直接安装还原包。")
            verdict = {"match": "一致 ✓", "mismatch": "不一致 ✗"}.get(
                signature["match"], "无法自动核对")
            scheme = "/".join(signature["schemes"]) or "无签名"
            tick(f"签名核对：{verdict}（还原包签名方案：{scheme}）", 0.58)
            tick("  " + signature["reason"], 0.59)
            tick(f"原版校验完成：CRC {'一致 ✓' if verify['crc_ok'] else '不一致 ✗'}，"
                 f"{stats.get('entries', '?')} 个条目", 0.55)
    else:
        warnings.append("该包未内嵌 origin.apk，无法还原原版软件；请从官方渠道获取原始安装包。")

    # ---- 2. 内置模块 ------------------------------------------------------
    total_mods = len(det.module_entries)
    for idx, entry in enumerate(det.module_entries):
        stopped()
        info = pkg.zf.getinfo(entry)
        raw_name = Path(entry).name
        name = _clean_name(raw_name)
        if name != raw_name:
            warnings.append(f"模块名含非法字符，已改写：{raw_name} → {name}")
        dest = out / "内置模块" / name
        tick(f"提取内置模块 {idx + 1}/{total_mods}：{name}", 0.6 + 0.2 * idx / max(1, total_mods))
        try:
            verify = take(info, dest, progress)
            stats = _apk_stats(dest)
        except SplitCancelled:
            raise                      # 取消要穿出去，不能记成"这个模块坏了"
        except Exception as exc:
            warnings.append(f"模块 {name} 导出失败：{exc}；其余模块继续")
            continue
        if not verify["crc_ok"]:
            warnings.append(f"模块 {name} 的 CRC 校验不通过。")
        items.append(OutputItem(
            role="module", name=name, path=str(dest), source_entry=entry,
            size=verify["size"], sha256=verify["sha256"], crc_ok=verify["crc_ok"],
            apk_valid=stats.get("apk_valid"), entries=stats.get("entries"),
            dex_count=stats.get("dex_count"),
            note="独立的 Xposed 模块 APK，可单独安装或用于重新集成",
        ))
    tick(f"模块提取完成：{total_mods} 个", 0.82)

    # ---- 3. 注入组件（可选） ----------------------------------------------
    if export_injected:
        for entry in det.injected_entries:
            stopped()
            if entry.endswith("/"):
                continue
            info = pkg.zf.getinfo(entry)
            if entry.endswith("/origin.apk"):
                continue  # 已经在「原版软件」里字节级还原过了
            if "/modules/" in entry and entry.lower().endswith(".apk"):
                continue  # 模块已经在「内置模块」里单独导出过了
            if info.file_size > 64 * 1048576:
                continue  # 兜底：不重复搬运超大块
            rel = entry[len(det.prefix):]
            dest = _safe_join(out / "注入组件", rel)
            if dest is None:
                warnings.append(f"跳过可疑条目（路径越界）：{entry}")
                continue
            try:
                verify = take(info, dest, None)
                items.append(OutputItem(
                    role="injected", name=rel, path=str(dest), source_entry=entry,
                    size=verify["size"], sha256=verify["sha256"], crc_ok=verify["crc_ok"],
                    note="修补器注入的运行时组件",
                ))
            except SplitCancelled:
                raise  # 取消要穿出去，不能被下面的兜底当成"导出失败"
            except Exception as exc:
                warnings.append(f"注入组件 {entry} 导出失败：{exc}")
        tick("注入组件已导出", 0.9)

    # ---- 4. 无原版时的降级：导出非注入内容 --------------------------------
    if export_payload and not det.origin_entry:
        base = out / "软件内容"
        count = 0
        for info in pkg.zf.infolist():
            stopped()
            n = info.filename
            if n.endswith("/") or n.startswith(det.prefix) or n.startswith("META-INF/"):
                continue
            dest = _safe_join(base, n)
            if dest is None:
                warnings.append(f"跳过可疑条目（路径越界）：{n}")
                continue
            try:
                take(info, dest, None)
                count += 1
            except SplitCancelled:
                raise
            except Exception:
                pass
        tick(f"已导出 {count} 个非注入文件到 软件内容/（未签名，仅供分析）", 0.9)
        warnings.append("软件内容/ 只是散文件，不是可安装包；AndroidManifest 仍指向加载器 stub，"
                        "需要 apktool 还原后重新签名才能使用。")

    # ---- 5. 清单 + 报告 ---------------------------------------------------
    from dataclasses import asdict
    result = {
        "tool": TOOL_NAME,
        "version": __version__,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "input": {
            "path": str(pkg.source),
            "name": pkg.source.name,
            "size": pkg.source.stat().st_size,
            "sha256": input_sha256,
            "inner_apk": pkg.display_name,
        },
        "detection": det.summary(full_manifest),
        "outputs": [asdict(i) for i in items],
        "signature": signature,
        "injected_entries": det.injected_entries,
        "warnings": warnings,
        "space": space,
        "output_dir": str(out),
    }
    public = result if full_paths else _public_manifest(result, out)
    (out / "manifest.json").write_text(
        json.dumps(public, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if make_report:
        report = out / "拆分报告.html"
        report.write_text(build_report(public), encoding="utf-8")
        result["report_path"] = str(report)
    tick(f"完成 ✓ 输出目录：{out}", 1.0)
    return result


def _public_manifest(r: dict, out: Path) -> dict:
    """给 manifest / 报告用的脱敏副本：不写本机绝对路径。

    拆分包经常被分享出去，里头带着 `/Users/xxx/Downloads/...` 或
    `D:\\Users\\xxx\\...` 只会泄露目录结构，对接收者没用。
    需要原文（归档、审计）时用 --full-paths。
    """
    data = dict(r)
    src = dict(r["input"])
    src["path"] = src.get("name", "")
    data["input"] = src

    items = []
    for item in r["outputs"]:
        copy = dict(item)
        path = copy.get("path")
        if path:
            try:
                copy["path"] = Path(path).resolve().relative_to(out.resolve()).as_posix()
            except (ValueError, OSError):
                copy["path"] = copy.get("name") or Path(path).name
        items.append(copy)
    data["outputs"] = items

    data["output_dir"] = "."
    space = data.get("space")
    if isinstance(space, dict) and "path" in space:
        space = dict(space)
        space["path"] = "."
        data["space"] = space
    data["paths_redacted"] = True
    return data


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(_CHUNK), b""):
            h.update(buf)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 五、HTML 报告
# ---------------------------------------------------------------------------

_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#14161b;color:#e7eaf1;font:14px/1.7 "Microsoft YaHei UI","Segoe UI",sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:36px 24px 64px}
h1{font-size:26px;margin:0 0 6px;letter-spacing:.5px}
h2{font-size:17px;margin:32px 0 14px;color:#8ee6c8;border-left:3px solid #4cc2a1;padding-left:10px}
.sub{color:#8b93a3;font-size:13px;margin-bottom:28px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}
.card{background:#1d2027;border:1px solid #2c313b;border-radius:12px;padding:16px 18px}
.card .k{color:#8b93a3;font-size:12px;margin-bottom:6px}
.card .v{font-size:16px;font-weight:600;word-break:break-all}
.ok{color:#7ee0b8}.warn{color:#f0b455}.bad{color:#f08080}.muted{color:#8b93a3}
table{width:100%;border-collapse:collapse;background:#1d2027;border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:11px 14px;border-bottom:1px solid #292e38;font-size:13px;vertical-align:top}
th{background:#232730;color:#a9b2c3;font-weight:600}
tr:last-child td{border-bottom:none}
code{background:#262b34;padding:2px 6px;border-radius:4px;font-size:12px;color:#b8d8ff;word-break:break-all}
.note{background:#1d2027;border:1px solid #2c313b;border-left:3px solid #4cc2a1;border-radius:8px;padding:14px 18px;margin:10px 0;color:#c7cdd9}
.foot{margin-top:40px;padding-top:18px;border-top:1px solid #292e38;color:#767e8e;font-size:12px}
details{margin-top:12px}summary{cursor:pointer;color:#8ee6c8}
pre{background:#191c22;border:1px solid #2c313b;border-radius:8px;padding:14px;overflow:auto;font-size:12px;color:#b9c2d2}
"""


def _esc(value) -> str:
    return html.escape(str(value), quote=True)


def _mb(n: int) -> str:
    return f"{n / 1048576:.2f} MB" if n >= 1048576 else f"{n / 1024:.1f} KB"


def build_report(r: dict) -> str:
    """生成纯静态深色报告，所有动态文本都做 HTML 转义。"""
    d = r["detection"]
    p: list[str] = []
    a = p.append

    a("<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>")
    a("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    a(f"<title>{_esc(TOOL_NAME)} · 拆分报告</title><style>{_CSS}</style></head><body><div class='wrap'>")
    a(f"<h1>🌿 {_esc(TOOL_NAME)}</h1>")
    a(f"<div class='sub'>拆分报告 · 生成于 {_esc(r['generated_at'])} · 引擎 v{_esc(r['version'])}</div>")

    a("<h2>概览</h2><div class='grid'>")
    for k, v, cls in [
        ("输入文件", r["input"]["name"], ""),
        ("输入大小", _mb(r["input"]["size"]), ""),
        ("打包框架", d["framework"], "ok" if d["found"] else "warn"),
        ("打包模式", d["mode"], ""),
        ("内嵌原始 APK", "有 ✓" if d["origin_entry"] else "无 ✗", "ok" if d["origin_entry"] else "bad"),
        ("内置模块数量", str(len(d["modules"])), ""),
    ]:
        a(f"<div class='card'><div class='k'>{_esc(k)}</div><div class='v {cls}'>{_esc(v)}</div></div>")
    a("</div>")

    a("<h2>拆分结果</h2>")
    rows = [i for i in r["outputs"] if i["role"] in ("original", "module")]
    if rows:
        a("<table><tr><th>类别</th><th>文件</th><th>大小</th><th>校验</th><th>说明</th></tr>")
        for i in rows:
            role = "原版软件" if i["role"] == "original" else "内置模块"
            crc = ("<span class='ok'>CRC ✓</span>" if i.get("crc_ok") else "<span class='bad'>CRC ✗</span>")
            valid = ("<span class='ok'>APK 完整</span>" if i.get("apk_valid") else "<span class='warn'>需检查</span>")
            a(f"<tr><td><b>{role}</b></td><td><code>{_esc(i['name'])}</code></td>"
              f"<td>{_mb(i['size'])}</td><td>{crc}<br>{valid}</td>"
              f"<td class='muted'>{_esc(i.get('note', ''))}</td></tr>")
        a("</table>")
    else:
        a("<div class='note'>没有可拆出的原版 APK 或模块。</div>")

    a("<h2>文件指纹（SHA-256）</h2><table><tr><th>文件</th><th>哈希</th></tr>")
    for i in rows:
        a(f"<tr><td>{_esc(i['name'])}</td><td><code>{_esc(i['sha256'])}</code></td></tr>")
    a(f"<tr><td>输入文件</td><td><code>{_esc(r['input']['sha256'])}</code></td></tr></table>")

    sig = r.get("signature")
    if sig:
        v_cls = {"match": "ok", "mismatch": "bad"}.get(sig["match"], "warn")
        v_txt = {"match": "一致 ✓", "mismatch": "不一致 ✗"}.get(sig["match"], "无法自动核对")
        exp = sig.get("expected_cert")
        a("<h2>签名核对</h2><div class='grid'>")
        a(f"<div class='card'><div class='k'>核对结论</div><div class='v {v_cls}'>{v_txt}</div></div>")
        a(f"<div class='card'><div class='k'>还原包签名方案</div>"
          f"<div class='v'>{_esc('/'.join(sig['schemes']) or '无签名')}</div></div>")
        cn = (exp.get("subject") or {}).get("CN") if exp else None
        a(f"<div class='card'><div class='k'>原厂证书（config 记录）</div>"
          f"<div class='v'>{_esc(cn or '未记录')}</div></div>")
        a("</div>")
        a(f"<div class='note'>{_esc(sig['reason'])}</div>")
        if exp:
            a("<table><tr><th>项</th><th>值</th></tr>")
            for k, v in [
                ("Subject", json.dumps(exp.get("subject", {}), ensure_ascii=False)),
                ("Issuer", json.dumps(exp.get("issuer", {}), ensure_ascii=False)),
                ("序列号", str(exp.get("serial", ""))),
                ("有效期", f"{exp.get('not_before', '?')} → {exp.get('not_after', '?')}"),
                ("SHA-256", str(exp.get("sha256", ""))),
            ]:
                a(f"<tr><td>{_esc(k)}</td><td><code>{_esc(v)}</code></td></tr>")
            a("</table>")

    if d["config"]:
        a("<h2>修补配置（config.json）</h2><table><tr><th>字段</th><th>值</th></tr>")
        for k, v in d["config"].items():
            text = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            a(f"<tr><td><code>{_esc(k)}</code></td><td>{_esc(text[:400])}</td></tr>")
        a("</table>")
        if d.get("config_truncated"):
            a("<div class='note'>清单里的超长字段（如 originalSignature）已折叠为摘要，"
              "证书指纹见上方「签名核对」。需要原文请加 <code>--full-manifest</code> 重新拆分。</div>")

    a("<h2>诊断与技术说明</h2>")
    for n in d["notes"]:
        a(f"<div class='note'>{_esc(n)}</div>")
    a("<div class='note'>原版 APK 是修补器以 STORED 方式整块嵌入的<strong>原始字节</strong>。"
      "签名是否保留取决于修补器：LSPatch 保存原版时会剥离原签名（见上方「签名核对」，"
      "此时需自行重新签名，或先与官方渠道的安装包比对证书指纹）；若还原包仍带原厂签名则无需重签。"
      "设备上已安装签名不同的修补版时，需先卸载再安装原版。</div>")
    a("<div class='note'>关于 NestedZip：修补包把原包内部条目也登记到自己的中央目录，"
      "造成 ZIP 条目数据区重叠；Python 3.13+ 的 zipfile 会误判为 zip bomb 并拒绝读取。"
      "本工具按 local file header 自行定位数据区，并用中央目录 CRC32 逐块校验，"
      "保证还原结果与原文件逐字节一致。</div>")

    if r["warnings"]:
        a("<h2>注意事项</h2>")
        for w in r["warnings"]:
            a(f"<div class='note warn'>⚠ {_esc(w)}</div>")

    a(f"<details><summary>查看 manifest.json 原始数据</summary><pre>{_esc(json.dumps(r, ensure_ascii=False, indent=2))}</pre></details>")
    a("<div class='foot'>本工具仅做静态解包与文件还原，不修改、不绕过任何软件的授权或签名校验逻辑。"
      "请只对你有权处理的安装包使用。<br>SplitPatch · 生成于本地，报告不含任何外部资源。</div>")
    a("</div></body></html>")
    return "".join(p)


# ---------------------------------------------------------------------------
# 六、命令行入口
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        prog="splitpatch",
        description="把 LSPatch / NPatch 集成模式打包的 APK 拆成「原版软件 + 内置模块」",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：python splitpatch.py '内置模块.zip' -o D:\\out --export-injected",
    )
    parser.add_argument("input", help="修补后的 .apk，或包着它的 .zip / .apks / .xapk")
    parser.add_argument("-o", "--output", help="输出目录（默认：输入文件旁的 <文件名>_拆分结果）")
    parser.add_argument("--export-injected", action="store_true", help="一并导出 loader/so/config 等注入组件")
    parser.add_argument("--export-payload", action="store_true",
                        help="无内嵌原版时，导出补丁包内的非注入散文件（仅供分析）")
    parser.add_argument("--no-report", action="store_true", help="不生成 HTML 报告")
    parser.add_argument("--ignore-space", action="store_true",
                        help="跳过磁盘空间预检（默认会在写入前检查可用空间）")
    parser.add_argument("--dry-run", action="store_true", help="只检测并打印结构，不写任何文件")
    parser.add_argument("--json", action="store_true", help="把最终结果以 JSON 打印到 stdout")
    parser.add_argument("--full-manifest", action="store_true",
                        help="清单里保留完整的 config（含 originalSignature 长串；默认折叠成摘要）")
    parser.add_argument("--full-paths", action="store_true",
                        help="清单与报告里保留本机绝对路径（默认只写相对路径）")
    parser.add_argument("--version", action="version",
                        version=f"splitpatch {__version__}")
    args = parser.parse_args(argv)

    src = Path(args.input).expanduser()
    outdir = Path(args.output) if args.output else src.parent / f"{_safe_stem(src.name)}_拆分结果"

    quiet = bool(args.json)

    def log(msg: str) -> None:
        if not quiet:
            print(msg, flush=True)

    pkg = None
    try:
        pkg = open_package(src, log=log)
        det = detect(pkg)
        log(f"\n检测结果：{det.framework} / {det.mode}")
        log(f"注入目录：{det.prefix or '（无）'}　中央目录条目：{det.total_entries}")
        log(f"内嵌原版：{det.origin_entry or '（无）'}")
        log(f"内置模块：{len(det.module_entries)} 个 -> {', '.join(Path(m).name for m in det.module_entries) or '（无）'}")
        for n in det.notes:
            log(f"  · {n}")

        if args.dry_run:
            needed = estimate_output_bytes(
                pkg, det,
                export_injected=args.export_injected,
                export_payload=args.export_payload)
            space = check_free_space(outdir, needed) if not args.ignore_space else None
            payload = {"input": str(src), "detection": det.summary(args.full_manifest),
                       "estimated_output_bytes": needed,
                       "estimated_output": _human(needed)}
            if space:
                payload["space"] = space
                log(f"\n空间预检：需 {_human(space['required'])}，"
                    f"可用 {_human(space['available'] or 0)} -> "
                    f"{'通过 ✓' if space['ok'] else '不足 ✗'}")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        result = split(
            pkg, det, outdir,
            export_injected=args.export_injected,
            export_payload=args.export_payload,
            make_report=not args.no_report,
            check_space=not args.ignore_space,
            full_manifest=args.full_manifest,
            full_paths=args.full_paths,
            log=log,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            log(f"\n输出：{result['output_dir']}")
            for i in result["outputs"]:
                if i["role"] in ("original", "module"):
                    log(f"  [{i['role']}] {i['name']}  {_mb(i['size'])}  CRC {'✓' if i['crc_ok'] else '✗'}")
            sig = result.get("signature")
            if sig:
                verdict = {"match": "一致 ✓", "mismatch": "不一致 ✗"}.get(sig["match"], "无法自动核对")
                log(f"  签名核对：{verdict}（还原包签名方案：{'/'.join(sig['schemes']) or '无'}）")
                log(f"    {sig['reason']}")
            if result.get("report_path"):
                log(f"  报告：{result['report_path']}")
        return 0
    except SplitCancelled as exc:
        print(f"{exc}（未生成清单，输出目录可能不完整）", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print("已取消（未生成清单，输出目录可能不完整）", file=sys.stderr)
        return 130
    except SplitError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"未预期的错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    finally:
        if pkg:
            pkg.close()


if __name__ == "__main__":
    raise SystemExit(main())
