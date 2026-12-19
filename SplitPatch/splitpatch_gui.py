# -*- coding: utf-8 -*-
"""
SplitPatch · 集成包拆分器 —— 图形界面
=====================================================================

界面采用 Fluent Acrylic（Win11 深色玻璃拟态）设计语言：
自绘标题栏 + 单主按钮工具栏 + 左侧配置 / 右侧概览·日志双栏 + 细状态栏。
只用标准库 tkinter（Pillow 可选：装了就用超采样圆角，没装自动降级为多边形）。

拆分逻辑全部在 splitpatch.py 里，这个文件只负责界面和线程调度。

启动：双击「启动拆分工具.bat」，或 py -3.14 splitpatch_gui.py [文件路径]
"""

from __future__ import annotations

import ctypes
import math
import os
import queue
import sys
import threading
import traceback
from pathlib import Path

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)  # 高分屏别糊
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import tkinter as tk
from tkinter import filedialog, font as tkfont

try:  # 可选依赖：只影响圆角是否抗锯齿，不影响功能
    from PIL import Image, ImageDraw, ImageTk
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False

import splitpatch as sp

# ---------------------------------------------------------------------------
# 颜色工具与主题（设计令牌）
# ---------------------------------------------------------------------------
# 语义色：一色一义（参照 Fluent Acrylic tokens.css）
#   深色：accent #34D399 / blue #60A5FA / warm #FBBF24 / hot #F87171 / idle #94A3B8
#   浅色：同语义换成能在浅底上读清的深一档（绿 #047857 / 蓝 #1D4ED8 / 琥珀 #B45309 /
#         红 #B91C1C / 中性 #64748B），仍是「一色一义」。
# 层次不变量：表面层次用单一墨色 alpha 阶梯（深色=白 alpha，浅色=墨蓝 alpha），
# 文字用同一墨色的 alpha 阶梯；两套主题共用同一套结构令牌名。

_THEME_MODES = ("dark", "light")


def _rgb(h: str):
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _hex(r, g, b) -> str:
    clamp = lambda v: max(0, min(255, int(round(v))))
    return "#%02x%02x%02x" % (clamp(r), clamp(g), clamp(b))


def _over(fg: str, a: float, bg: str) -> str:
    """把带 alpha 的前景色合成到实色背景上（tk 没有 alpha，只能算成实色）。"""
    fr, fg2, fb = _rgb(fg)
    br, bg2, bb = _rgb(bg)
    return _hex(fr * a + br * (1 - a), fg2 * a + bg2 * (1 - a), fb * a + bb * (1 - a))


def _mix(c1: str, c2: str, t: float) -> str:
    a, b = _rgb(c1), _rgb(c2)
    return _hex(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _theme_pref_path() -> Path:
    override = os.environ.get("SPLITPATCH_UI_CONFIG")
    if override:
        return Path(override)
    base = os.environ.get("APPDATA")
    return (Path(base) if base else Path.home()) / "SplitPatch" / "ui.json"


def load_theme_pref() -> str | None:
    try:
        import json
        data = json.loads(_theme_pref_path().read_text(encoding="utf-8"))
        mode = data.get("theme")
        return mode if mode in _THEME_MODES else None
    except Exception:
        return None


def save_theme_pref(mode: str) -> None:
    if mode not in _THEME_MODES:
        return
    try:
        import json
        p = _theme_pref_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps({"theme": mode}), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def system_theme() -> str:
    """读 Windows「应用模式」：浅色=light，其余/读取失败=dark。"""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            val, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
        return "light" if int(val) else "dark"
    except Exception:
        return "dark"


def resolve_initial_theme() -> str:
    """手动选过就用手动偏好，否则跟随系统。"""
    return load_theme_pref() or system_theme()


class Theme:
    pass


TH: Theme | None = None


def theme_tokens(mode: str = "dark") -> Theme:
    """纯函数：只按主题名构造令牌（不依赖 Tk，便于测试与复用）。"""
    mode = mode if mode in _THEME_MODES else "dark"
    t = Theme()
    t.mode = mode

    if mode == "light":
        # 浅色玻璃：冷灰蓝底 + 近白卡片 + 墨蓝 alpha 阶梯
        t.ink = "#0f172a"
        t.base = "#edf1f6"                       # 整窗底色
        t.left = "#e8edf4"                       # 左栏底
        t.left_card = "#f8fafc"                  # 左栏卡片
        t.titlebar = "#e9eef4"                   # 标题栏底
        t.card = "#f8fafc"                       # 详情卡片
        w = lambda a: _over(t.ink, a, t.base)
        t.w04, t.w06, t.w08 = w(0.035), w(0.05), w(0.07)
        t.w10, t.w12, t.w16, t.w20 = w(0.09), w(0.11), w(0.16), w(0.21)
        t.menu = "#ffffff"
        t.stroke = w(0.20)
        t.logbg = "#e2e8f0"
        t.veil = _over("#0f172a", 0.32, t.base)
        # 文字阶梯（墨蓝 alpha，保证浅底可读）
        t.hi = _over(t.ink, 0.96, t.base)
        t.main = _over(t.ink, 0.86, t.base)
        t.mid = _over(t.ink, 0.74, t.base)
        t.sub = _over(t.ink, 0.63, t.base)
        t.label = _over(t.ink, 0.59, t.base)
        t.faint = _over(t.ink, 0.48, t.base)
        # 语义色（深一档，文字/图标/描边在浅底都读得清）
        t.accent = "#047857"
        t.accent_hi = _mix(t.accent, "#ffffff", 0.10)
        t.accent_press = _mix(t.accent, "#000000", 0.12)
        t.accent_soft = _over(t.accent, 0.13, t.base)
        t.on_accent = "#ffffff"
        t.blue = "#1d4ed8"
        t.warm = "#a84c08"
        t.hot = "#b91c1c"
        t.idle = "#64748b"
        t.cool = "#0f766e"
        t.close_hover = "#c81e1e"
        t.close_fg = "#ffffff"
        t.knob_off = "#ffffff"
        t.select_fg = "#ffffff"
    else:
        # 原有深色玻璃（与 v1.3.4 新界面保持一致）
        t.ink = "#ffffff"
        t.base = "#14171e"                       # 整窗底色（实色降级面）
        t.left = _over(t.ink, 0.04, t.base)       # 左栏底 w04
        t.left_card = _over(t.ink, 0.06, t.left)  # 左栏卡片 w06
        t.titlebar = _over(t.ink, 0.04, t.base)   # 标题栏底 w04
        t.card = _over(t.ink, 0.06, t.base)       # 详情卡片 w06
        w = lambda a: _over(t.ink, a, t.base)
        t.w04, t.w06, t.w08 = w(0.04), w(0.06), w(0.08)
        t.w10, t.w12, t.w16, t.w20 = w(0.10), w(0.12), w(0.16), w(0.20)
        t.menu = "#1c1f26"
        t.stroke = w(0.18)
        t.logbg = _over("#000000", 0.28, t.base)
        t.veil = _over("#000000", 0.45, t.base)
        # 冷白文字阶梯
        t.hi = _over("#ffffff", 0.95, t.base)
        t.main = _over("#e2e8f0", 0.90, t.base)
        t.mid = _over("#e2e8f0", 0.70, t.base)
        t.sub = _over("#cbd5e1", 0.55, t.base)
        t.label = _over("#cbd5e1", 0.50, t.base)
        t.faint = _over("#cbd5e1", 0.45, t.base)
        # 语义色
        t.accent = "#34d399"
        t.accent_hi = _mix(t.accent, "#ffffff", 0.16)
        t.accent_press = _mix(t.accent, "#000000", 0.12)
        t.accent_soft = _over(t.accent, 0.16, t.base)
        t.on_accent = "#11141a"
        t.blue = "#60a5fa"
        t.warm = "#fbbf24"
        t.hot = "#f87171"
        t.idle = "#94a3b8"
        t.cool = "#5eead4"
        t.close_hover = _over(t.hot, 0.85, t.titlebar)
        t.close_fg = "#ffffff"
        t.knob_off = "#e5e7eb"
        t.select_fg = t.hi

    t._fonts: dict = {}
    return t


def init_theme(root: tk.Tk, mode: str = "dark") -> None:
    global TH
    t = theme_tokens(mode)
    t.root = root
    try:
        dpi = root.winfo_fpixels("1i") or 96.0
    except Exception:
        dpi = 96.0
    t.S = max(1.0, min(2.5, dpi / 96.0))
    TH = t


def F(px_size: float, bold: bool = False, mono: bool = False) -> tkfont.Font:
    """按逻辑像素取 UI 字体（已按 DPI 缩放，负数字号=像素）。"""
    key = (round(px_size, 2), bold, mono)
    f = TH._fonts.get(key)
    if f is None:
        fam = "Consolas" if mono else "Microsoft YaHei UI"
        f = tkfont.Font(root=TH.root, family=fam, size=-max(8, int(round(px_size * TH.S))),
                        weight="bold" if bold else "normal")
        TH._fonts[key] = f
    return f


def px(v: float) -> int:
    return int(round(v * TH.S))


# ---------------------------------------------------------------------------
# Windows 原生文件拖放（WM_DROPFILES）：纯 ctypes，不依赖 tkdnd
# ---------------------------------------------------------------------------
def _install_file_drop(hwnd: int, on_files) -> dict | None:
    """让窗口接受拖入的文件；返回需保活的句柄字典（回调不能被 GC）。"""
    if os.name != "nt" or not hwnd:
        return None
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM)
        GetWindowLongPtr = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        SetWindowLongPtr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        GetWindowLongPtr.restype = ctypes.c_ssize_t
        GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]
        SetWindowLongPtr.restype = ctypes.c_ssize_t
        SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        CallWindowProc = user32.CallWindowProcW
        CallWindowProc.restype = LRESULT
        CallWindowProc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                   wintypes.WPARAM, wintypes.LPARAM]
        DragAcceptFiles = shell32.DragAcceptFiles
        DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        DragQueryFile = shell32.DragQueryFileW
        DragQueryFile.argtypes = [wintypes.HANDLE, wintypes.UINT,
                                  wintypes.LPWSTR, wintypes.UINT]
        DragQueryFile.restype = wintypes.UINT
        DragFinish = shell32.DragFinish
        DragFinish.argtypes = [wintypes.HANDLE]

        GWLP_WNDPROC = -4
        WM_DROPFILES = 0x0233
        state = {"hwnd": hwnd, "old": 0, "proc": None}

        def wndproc(h, msg, wparam, lparam):
            if msg == WM_DROPFILES:
                paths = []
                try:
                    hdrop = wintypes.HANDLE(wparam)
                    count = DragQueryFile(hdrop, 0xFFFFFFFF, None, 0)
                    for i in range(min(int(count), 64)):
                        n = DragQueryFile(hdrop, i, None, 0)
                        if n:
                            buf = ctypes.create_unicode_buffer(n + 1)
                            DragQueryFile(hdrop, i, buf, n + 1)
                            paths.append(buf.value)
                except Exception:
                    pass
                finally:
                    try:
                        DragFinish(wintypes.HANDLE(wparam))
                    except Exception:
                        pass
                if paths:
                    try:
                        on_files(paths)
                    except Exception:
                        pass
                return 0
            return CallWindowProc(state["old"], h, msg, wparam, lparam)

        proc = WNDPROC(wndproc)
        old = GetWindowLongPtr(hwnd, GWLP_WNDPROC)
        if not old:
            return None
        state["old"] = old
        state["proc"] = proc
        SetWindowLongPtr(hwnd, GWLP_WNDPROC, ctypes.cast(proc, ctypes.c_void_p).value)
        DragAcceptFiles(hwnd, True)
        return state
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 圆角矩形绘制（9-slice：四角小图缓存 + 中间实色块，拖动缩放也不卡）
# ---------------------------------------------------------------------------
_CORNER_CACHE: dict = {}


def _corner_img(d: int, r: int, fill: str, corner: str = "tl"):
    """9-slice 的一个角：d×d 方图，只有外角是圆角。"""
    key = (d, r, fill, corner)
    if key in _CORNER_CACHE:
        return _CORNER_CACHE[key]
    img = None
    if _HAS_PIL and d > 1:
        ss = 4
        im = Image.new("RGBA", (d * ss, d * ss), (0, 0, 0, 0))
        corners = {"tl": (True, False, False, False), "tr": (False, True, False, False),
                   "br": (False, False, True, False), "bl": (False, False, False, True)}[corner]
        ImageDraw.Draw(im).rounded_rectangle([0, 0, d * ss - 1, d * ss - 1],
                                              radius=max(0, r * ss), fill=fill, corners=corners)
        img = ImageTk.PhotoImage(im.resize((d, d), Image.LANCZOS))
    _CORNER_CACHE[key] = img
    return img


_ROUND_IMG_CACHE: dict = {}


def _round_img(w: int, h: int, r: int, fill: str, outline: str | None = None, ow: int = 1):
    """整张圆角图（仅用于小控件：开关轨道、分段滑块等）。"""
    key = (w, h, r, fill, outline, ow)
    if key in _ROUND_IMG_CACHE:
        return _ROUND_IMG_CACHE[key]
    ph = None
    if _HAS_PIL and w > 1 and h > 1:
        ss = 4
        im = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        ImageDraw.Draw(im).rounded_rectangle([0, 0, w * ss - 1, h * ss - 1], radius=max(0, r * ss),
                                             fill=fill, outline=outline, width=(ow * ss if outline else 0))
        ph = ImageTk.PhotoImage(im.resize((w, h), Image.LANCZOS))
    _ROUND_IMG_CACHE[key] = ph
    return ph


def _round_poly(x, y, w, h, r, steps=6):
    r = max(0.0, min(r, w / 2, h / 2))
    pts = []
    for cx, cy, a0 in ((x + w - r, y + r, -90), (x + w - r, y + h - r, 0),
                       (x + r, y + h - r, 90), (x + r, y + r, 180)):
        for i in range(steps + 1):
            a = math.radians(a0 + 90 * i / steps)
            pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def paint_round(cv: tk.Canvas, x: int, y: int, w: int, h: int, r: int,
                fill: str, outline: str | None = None, tags=None, ow: int | None = None):
    """在 canvas 上画一个圆角矩形；返回创建的 item id 列表（低层叠放由调用方处理）。"""
    tags = tags or ()
    ow = max(1, int(round((ow if ow is not None else TH.S) * 0.75)))
    if w <= 0 or h <= 0:
        return []
    if outline:
        items = paint_round(cv, x, y, w, h, r, outline, None, tags, ow)
        items += paint_round(cv, x + ow, y + ow, w - 2 * ow, h - 2 * ow,
                             max(0, r - ow), fill, None, tags, ow)
        return items
    r = int(max(0, min(r, w // 2, h // 2)))
    if not _HAS_PIL or r == 0:
        if r == 0:
            return [cv.create_rectangle(x, y, x + w, y + h, fill=fill, outline="", tags=tags)]
        pts = _round_poly(x, y, w, h, r)
        return [cv.create_polygon(pts, fill=fill, outline="", tags=tags)]
    items = []
    # 中间两条实色带（横向 + 纵向），接缝被四角图盖住
    if w - 2 * r > 0:
        items.append(cv.create_rectangle(x + r, y, x + w - r, y + h, fill=fill, outline="", tags=tags))
    if h - 2 * r > 0:
        items.append(cv.create_rectangle(x, y + r, x + w, y + h - r, fill=fill, outline="", tags=tags))
    d = 2 * r
    for ix, iy, ck in ((x, y, "tl"), (x + w - d, y, "tr"),
                       (x, y + h - d, "bl"), (x + w - d, y + h - d, "br")):
        img = _corner_img(d, r, fill, ck)
        if img is not None:
            items.append(cv.create_image(ix, iy, anchor="nw", image=img, tags=tags))
    return items


_CIRCLE_CACHE: dict = {}


def _circle_img(d: int, fill: str):
    key = (d, fill)
    if key in _CIRCLE_CACHE:
        return _CIRCLE_CACHE[key]
    ph = None
    if _HAS_PIL and d > 0:
        ss = 4
        im = Image.new("RGBA", (d * ss, d * ss), (0, 0, 0, 0))
        ImageDraw.Draw(im).ellipse([0, 0, d * ss - 1, d * ss - 1], fill=fill)
        ph = ImageTk.PhotoImage(im.resize((d, d), Image.LANCZOS))
    _CIRCLE_CACHE[key] = ph
    return ph


# ---------------------------------------------------------------------------
# 线性图标（画在 canvas 上，避免依赖图标字体）
# ---------------------------------------------------------------------------
def draw_icon(cv: tk.Canvas, name: str, cx: float, cy: float, size: float, color: str,
              tags=None, lw: float | None = None):
    tags = tags or ()
    s = size / 2.0
    w = max(1, int(round((lw if lw is not None else 1.7 * TH.S))))
    P = lambda ux, uy: (cx + ux * s, cy + uy * s)

    def L(pts, closed=False):
        flat = []
        for ux, uy in pts:
            flat.extend(P(ux, uy))
        if closed:
            flat.extend(P(*pts[0]))
        return cv.create_line(flat, fill=color, width=w, capstyle="round",
                              joinstyle="round", tags=tags)

    def O(ux, uy, r):
        x, y = P(ux, uy)
        rr = r * s
        return cv.create_oval(x - rr, y - rr, x + rr, y + rr, outline=color, width=w, tags=tags)

    if name == "play":
        cv.create_polygon([P(-0.48, -0.6), P(0.6, 0), P(-0.48, 0.6)], fill=color,
                          outline=color, width=max(1, w // 2), joinstyle="round", tags=tags)
    elif name == "scan":
        O(-0.18, -0.18, 0.5)
        L([(0.2, 0.2), (0.72, 0.72)])
    elif name == "x":
        L([(-0.55, -0.55), (0.55, 0.55)])
        L([(-0.55, 0.55), (0.55, -0.55)])
    elif name == "folder":
        L([(-0.82, -0.52), (-0.28, -0.52), (-0.08, -0.26), (0.82, -0.26),
           (0.82, 0.62), (-0.82, 0.62), (-0.82, -0.52)])
    elif name == "doc":
        L([(-0.56, -0.82), (0.3, -0.82), (0.58, -0.54), (0.58, 0.82),
           (-0.56, 0.82), (-0.56, -0.82)])
        L([(-0.24, -0.08), (0.26, -0.08)])
        L([(-0.24, 0.28), (0.26, 0.28)])
    elif name == "copy":
        L([(-0.28, -0.72), (0.72, -0.72), (0.72, 0.3)])
        L([(-0.7, -0.4), (0.3, -0.4), (0.3, 0.72), (-0.7, 0.72), (-0.7, -0.4)])
    elif name == "check":
        L([(-0.62, 0.04), (-0.18, 0.48), (0.62, -0.46)])
    elif name == "warn":
        L([(-0.82, 0.62), (0, -0.76), (0.82, 0.62), (-0.82, 0.62)])
        L([(0, -0.24), (0, 0.16)])
        x, y = P(0, 0.4)
        rr = max(1.0, 0.09 * s)
        cv.create_oval(x - rr, y - rr, x + rr, y + rr, fill=color, outline=color, tags=tags)
    elif name in ("min", "max", "restore", "close"):
        if name == "min":
            L([(-0.6, 0), (0.6, 0)], )
        elif name == "close":
            L([(-0.55, -0.55), (0.55, 0.55)])
            L([(-0.55, 0.55), (0.55, -0.55)])
        elif name == "max":
            L([(-0.52, -0.52), (0.52, -0.52), (0.52, 0.52), (-0.52, 0.52)], closed=True)
        elif name == "restore":
            L([(-0.3, -0.62), (0.32, -0.62), (0.32, 0.32), (-0.3, 0.32)], closed=True)
            L([(0.62, -0.32), (0.62, 0.62), (-0.32, 0.62)])


# ---------------------------------------------------------------------------
# 应用标识：方案 03「断开的 S」——与 Android 图标同一份几何
# ---------------------------------------------------------------------------
# 108×108 画布上的两段 S 笔画（三次贝塞尔），中段断开后两半各错开一点。
_BRAND_TILE = "#279B80"
_BRAND_SHADE = "#1E7C66"
_BRAND_TOP = "#FFFFFF"
_BRAND_BOTTOM = "#C9F6E6"
_S_TOP_CURVES = (((74, 39), (74, 20.5), (34, 20.5), (34, 39)),
                 ((34, 39), (34, 47.75), (44, 52.125), (54, 56.375)))
_S_BOTTOM_CURVES = (((54, 56.375), (64, 60.625), (74, 64.75), (74, 73)),
                    ((74, 73), (74, 90.5), (34, 90.5), (34, 73)))
_S_SHIFT = (3.17, 1.24)


def _cubic_points(curves, steps: int = 12):
    pts = []
    for (x0, y0), (x1, y1), (x2, y2), (x3, y3) in curves:
        for i in range(steps + 1):
            t = i / steps
            mt = 1.0 - t
            a, b, c, d = mt ** 3, 3 * mt * mt * t, 3 * mt * t * t, t ** 3
            pts.append((a * x0 + b * x1 + c * x2 + d * x3,
                        a * y0 + b * y1 + c * y2 + d * y3))
    return pts


def _s_points(curves, x: float, y: float, d: float, dx: float = 0.0, dy: float = 0.0):
    """本地 S 坐标（加错位）→ 画布像素：先按图标里的 0.8/中心映射，再落到 d×d 方块。"""
    k = d / 108.0
    out = []
    for lx, ly in _cubic_points(curves):
        cx = 54.0 + 0.8 * (lx + dx - 54.0)
        cy = 54.0 + 0.8 * (ly + dy - 56.0)
        out.extend((x + cx * k, y + cy * k))
    return out


def draw_app_mark(cv: tk.Canvas, x: int, y: int, d: int, tags=None):
    """绿色圆角方块 + 断开的 S（白 / 薄荷两半），任意尺寸都清晰。"""
    tags = tags or ()
    k = d / 108.0
    paint_round(cv, x, y, d, d, int(round(d * 0.27)), _BRAND_TILE, tags=tags)
    w = max(1.5, 10.4 * k)
    r = 5.2 * k
    sx, sy = _S_SHIFT
    # (四段曲线, 错位, 圆头所在端点, 颜色)
    halves = (
        (_S_TOP_CURVES, (-sx, -sy), (74, 39), _BRAND_TOP),
        (_S_BOTTOM_CURVES, (sx, sy), (34, 73), _BRAND_BOTTOM),
    )

    def half(curves, ox, oy, terminal, color, lift=0.0):
        pts = _s_points(curves, x, y + lift, d, ox, oy)
        cv.create_line(pts, fill=color, width=w, capstyle="butt",
                       joinstyle="round", tags=tags)
        cx = 54.0 + 0.8 * (terminal[0] + ox - 54.0)
        cy = 54.0 + 0.8 * (terminal[1] + oy - 56.0)
        px_, py_ = x + cx * k, y + lift + cy * k
        cv.create_oval(px_ - r, py_ - r, px_ + r, py_ + r,
                       fill=color, outline="", tags=tags)

    lift = max(0.8, 1.0 * k)
    for curves, (ox, oy), terminal, _ in halves:
        half(curves, ox, oy, terminal, _BRAND_SHADE, lift)
    for curves, (ox, oy), terminal, color in halves:
        half(curves, ox, oy, terminal, color)


# ---------------------------------------------------------------------------
# 基础控件
# ---------------------------------------------------------------------------
class Chip(tk.Canvas):
    """状态 chip：w08 圆角底 + 可选语义色点 + 10.5px 文字。"""

    def __init__(self, master, text, bg, dot=None, fg=None, h=22, font_px=10.5,
                 fill=None, dot_color=None):
        f = F(font_px)
        self._tw = f.measure(text)
        self._ch = px(h)
        self._pad = px(9)
        self._dotd = px(5) if (dot or dot_color) else 0
        self._gap = px(5) if self._dotd else 0
        w = self._pad * 2 + self._tw + (self._dotd + self._gap if self._dotd else 0)
        self._cw = w
        super().__init__(master, width=w, height=self._ch, bg=bg, highlightthickness=0, bd=0)
        self._bg = bg
        self._fill = fill or TH.w08
        self._text = text
        self._dot = dot_color or dot
        self._fg = fg or TH.sub
        self._f = f
        self._draw()

    def _draw(self):
        self.delete("all")
        paint_round(self, 0, 0, self._cw, self._ch, px(8), self._fill)
        x = self._pad
        if self._dot:
            ci = _circle_img(self._dotd, self._dot)
            if ci is not None:
                self.create_image(x, self._ch // 2, anchor="w", image=ci)
            else:
                self.create_oval(x, self._ch // 2 - self._dotd // 2,
                                 x + self._dotd, self._ch // 2 + self._dotd // 2,
                                 fill=self._dot, outline="")
            x += self._dotd + self._gap
        self.create_text(x, self._ch // 2, text=self._text, anchor="w", fill=self._fg, font=self._f)


class Btn(tk.Canvas):
    """按钮：primary（实色）/ ghost（w08 底）/ quiet（纯文字）。"""

    def __init__(self, master, text, cmd, bg, kind="ghost", icon=None, h=32,
                 font_px=12, padx=12, width=None, radius=7):
        self._f = F(font_px, True)
        self._ch = px(h)
        self._r = px(radius)
        self._text = text
        self._icon = icon
        self._kind = kind
        self._cmd = cmd
        self._bg = bg
        self._enabled = True
        self._hover = False
        self._press = False
        self._pad = px(padx)
        self._ic = px(14) if icon else 0
        self._gap = px(6) if icon else 0
        if width is not None:
            pwid = px(width)
        else:
            pwid = self._pad * 2 + self._f.measure(text) + (self._ic + self._gap if icon else 0)
        self._cw = pwid
        super().__init__(master, width=self._cw, height=self._ch, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._draw()

    def _resolve(self):
        k = self._kind
        if k == "primary":
            fill, fg, border = TH.accent, TH.on_accent, None
            if self._hover:
                fill = TH.accent_hi
            if self._press:
                fill = TH.accent_press
        elif k == "quiet":
            fill, border = None, None
            fg = TH.hi if (self._hover or self._press) else TH.sub
            if self._hover or self._press:
                fill = TH.w10 if self._hover else TH.w08
        else:
            fill, fg, border = TH.w08, TH.main, TH.w08
            if self._hover:
                fill, border = TH.w16, TH.w16
            if self._press:
                fill = TH.w10
        if not self._enabled:
            if k == "primary":
                return _over(TH.accent, 0.38, self._bg), _over(TH.on_accent, 0.38, self._bg), None
            if k == "quiet":
                return None, _over(TH.sub, 0.5, self._bg), None
            return (_over(TH.ink, 0.03, self._bg), _over(TH.main, 0.42, self._bg), None)
        return fill, fg, border

    def _draw(self):
        self.delete("all")
        fill, fg, border = self._resolve()
        if fill:
            paint_round(self, 0, 0, self._cw, self._ch, self._r, fill, border)
        content = self._f.measure(self._text) + (self._ic + self._gap if self._icon else 0)
        x0 = (self._cw - content) / 2.0
        if self._icon:
            draw_icon(self, self._icon, x0 + self._ic / 2.0, self._ch / 2.0, self._ic, fg)
            x0 += self._ic + self._gap
        self.create_text(x0, self._ch / 2.0, text=self._text, anchor="w", fill=fg, font=self._f)

    def set_enabled(self, flag: bool):
        flag = bool(flag)
        if flag == self._enabled:
            return
        self._enabled = flag
        self._hover = False if not flag else self._hover
        self._press = False
        self.configure(cursor="hand2" if flag else "arrow")
        self._draw()

    def set_text(self, text: str):
        self._text = text
        self._draw()

    def _on_enter(self, e):
        if not self._enabled:
            return
        self._hover = True
        self._draw()

    def _on_leave(self, e):
        self._hover = False
        self._press = False
        self._draw()

    def _on_press(self, e):
        if not self._enabled:
            return
        self._press = True
        self._draw()

    def _on_release(self, e):
        was = self._press
        self._press = False
        if not self._enabled:
            return
        self._draw()
        if was and 0 <= e.x <= self._cw and 0 <= e.y <= self._ch and self._cmd:
            self._cmd()


class WinBtn(tk.Canvas):
    """标题栏窗口按钮（46×40）：最小化 / 最大化 / 关闭。"""

    def __init__(self, master, kind, cmd):
        self._kind = kind
        self._cmd = cmd
        self._hover = False
        self._cw = px(46)
        self._ch = px(40)
        super().__init__(master, width=self._cw, height=self._ch, bg=TH.titlebar,
                         highlightthickness=0, bd=0, cursor="arrow")
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<ButtonRelease-1>", self._release)
        self._draw()

    def _draw(self):
        self.delete("all")
        W, H = self._cw, self._ch
        if self._hover:
            fill = TH.close_hover if self._kind == "close" else TH.w10
            self.create_rectangle(0, 0, W, H, fill=fill, outline="")
            col = TH.close_fg if self._kind == "close" else TH.hi
        else:
            col = TH.sub
        icon = self._kind
        size = px(12) if self._kind == "close" else px(11)
        draw_icon(self, icon, W / 2.0, H / 2.0, size, col, lw=max(1.0, 1.3 * TH.S))

    def set_icon(self, icon: str):
        self._kind = icon
        self._draw()

    def _enter(self, e):
        self._hover = True
        self.configure(cursor="hand2")
        self._draw()

    def _leave(self, e):
        self._hover = False
        self._draw()

    def _release(self, e):
        if 0 <= e.x <= self._cw and 0 <= e.y <= self._ch and self._cmd:
            self._cmd()


class Switch(tk.Canvas):
    """迷你开关 30×16：关=w20 轨道 + 浅色旋钮；开=语义色轨道 + 深色旋钮。"""

    def __init__(self, master, var: tk.BooleanVar, cmd=None, bg=None):
        self._cw = px(30)
        self._ch = px(16)
        super().__init__(master, width=self._cw, height=self._ch, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.var = var
        self._cmd = cmd
        self._t = 1.0 if var.get() else 0.0
        self._job = None
        self._d = max(6, int(round(11 * TH.S)))
        self._inset = max(2, int(round(2.5 * TH.S)))
        self.bind("<Button-1>", self._toggle)
        self._draw()

    def _draw(self):
        self.delete("all")
        on = bool(self.var.get())
        track = _round_img(self._cw, self._ch, self._ch // 2, TH.accent if on else TH.w20)
        if track is not None:
            self.create_image(0, 0, anchor="nw", image=track)
        else:
            paint_round(self, 0, 0, self._cw, self._ch, self._ch // 2, TH.accent if on else TH.w20)
        knob = _circle_img(self._d, TH.on_accent if on else TH.knob_off)
        kx = self._inset + (self._cw - self._d - 2 * self._inset) * self._t
        ky = (self._ch - self._d) / 2.0
        if knob is not None:
            self.create_image(round(kx), round(ky), anchor="nw", image=knob)
        else:
            self.create_oval(kx, ky, kx + self._d, ky + self._d,
                             fill=TH.on_accent if on else TH.knob_off, outline="")

    def _toggle(self, e=None):
        new = not self.var.get()
        self.var.set(new)
        self._animate(1.0 if new else 0.0)
        if self._cmd:
            self._cmd(new)

    def set_value(self, val, animate: bool = True):
        """代码里回写开关状态（如忙碌时拒绝切换，把开关弹回去）。"""
        self.var.set(bool(val))
        target = 1.0 if val else 0.0
        if animate:
            self._animate(target)
        else:
            self._t = target
            self._draw()

    def _animate(self, target: float):
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        start = self._t
        steps = 7
        state = {"i": 0}

        def tick():
            state["i"] += 1
            k = min(1.0, state["i"] / steps)
            ease = 1.0 - (1.0 - k) ** 3
            self._t = start + (target - start) * ease
            try:
                self._draw()
            except Exception:
                return
            if k < 1.0:
                self._job = self.after(16, tick)
            else:
                self._job = None
                self._t = target

        tick()


class Segmented(tk.Canvas):
    """分段控件（核心识别件）：滑动强调色块，选中文字用深色。"""

    def __init__(self, master, items, index=0, cmd=None, bg=None, h=30, colw=60, font_px=11.5):
        self._n = len(items)
        self._colw = px(colw)
        self._pad = px(3)
        self._ch = px(h)
        self._cw = self._colw * self._n + self._pad * 2
        super().__init__(master, width=self._cw, height=self._ch, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._items = list(items)
        self._idx = index
        self._cmd = cmd
        self._bg = bg
        self._ind_x = float(self._pad + self._colw * index)
        self._job = None
        self._f = F(font_px, True)
        self.bind("<Button-1>", self._click)
        self._render()

    def _render(self):
        self.delete("all")
        paint_round(self, 0, 0, self._cw, self._ch, px(9), TH.w12)
        paint_round(self, int(round(self._ind_x)), self._pad, self._colw,
                    self._ch - 2 * self._pad, px(7), TH.accent)
        active = int(round((self._ind_x - self._pad) / self._colw))
        active = max(0, min(self._n - 1, active))
        for i, name in enumerate(self._items):
            cx = self._pad + self._colw * i + self._colw // 2
            color = TH.on_accent if i == active else TH.sub
            self.create_text(cx, self._ch // 2, text=name, fill=color, font=self._f)

    def set(self, idx: int, notify: bool = False):
        idx = max(0, min(self._n - 1, idx))
        changed = idx != self._idx
        self._idx = idx
        target = float(self._pad + self._colw * idx)
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        start = self._ind_x
        steps = 8
        state = {"i": 0}

        def tick():
            state["i"] += 1
            k = min(1.0, state["i"] / steps)
            ease = 1.0 - (1.0 - k) ** 3
            self._ind_x = start + (target - start) * ease
            try:
                self._render()
            except Exception:
                return
            if k < 1.0:
                self._job = self.after(16, tick)
            else:
                self._job = None
                self._ind_x = target

        tick()
        if notify and changed and self._cmd:
            self._cmd(idx)

    def _click(self, e):
        idx = int((e.x - self._pad) // self._colw)
        idx = max(0, min(self._n - 1, idx))
        self.set(idx, notify=True)


class Field(tk.Canvas):
    """圆角输入框：内嵌原生 Entry，聚焦时描边染色。"""

    def __init__(self, master, variable: tk.StringVar, bg, h=30, font=None, padx=10):
        self._ch = px(h)
        self._bg = bg
        self._padx = px(padx)
        if TH.mode == "light":
            self._fill = _over("#ffffff", 0.86, bg)
            self._border = _over(TH.ink, 0.16, self._fill)
            self._selbg = _over(TH.accent, 0.90, self._fill)
        else:
            self._fill = _over(TH.ink, 0.08, bg)
            self._border = _over(TH.ink, 0.12, self._fill)
            self._selbg = _over(TH.accent, 0.45, self._fill)
        self._border_focus = _over(TH.accent, 0.75 if TH.mode == "light" else 0.65, self._fill)
        self._focused = False
        self._cw = 0
        super().__init__(master, width=10, height=self._ch, bg=bg, highlightthickness=0, bd=0)
        self.entry = tk.Entry(
            self, textvariable=variable, bg=self._fill, fg=TH.hi,
            insertbackground=TH.hi, relief="flat", bd=0, highlightthickness=0,
            font=font or F(11), selectbackground=self._selbg,
            selectforeground=TH.select_fg, disabledbackground=self._fill, disabledforeground=TH.faint,
        )
        self._win = self.create_window(self._padx, self._ch // 2, anchor="w", window=self.entry)
        self.bind("<Configure>", self._on_cfg)
        self.entry.bind("<FocusIn>", self._focus_in)
        self.entry.bind("<FocusOut>", self._focus_out)
        self.entry.bind("<Control-a>", self._select_all)
        self.entry.bind("<Control-A>", self._select_all)

    def _paint(self):
        self.delete("bgp")
        paint_round(self, 0, 0, self._cw, self._ch, px(7), self._fill,
                    self._border_focus if self._focused else self._border, tags=("bgp",))
        self.tag_lower("bgp")

    def _on_cfg(self, e):
        w = e.width
        if w <= 2:
            return
        self._cw = w
        self._paint()
        self.coords(self._win, self._padx, self._ch // 2)
        self.itemconfigure(self._win, width=max(4, w - 2 * self._padx), height=self._ch - 2)

    def _focus_in(self, e):
        self._focused = True
        if self._cw > 2:
            self._paint()

    def _focus_out(self, e):
        self._focused = False
        if self._cw > 2:
            self._paint()

    @staticmethod
    def _select_all(event):
        event.widget.selection_range(0, "end")
        event.widget.icursor("end")
        return "break"


class ElideLabel(tk.Label):
    """单行标签：放不下自动截断加省略号（请求宽度压到 1 字符，不撑破布局）。"""

    def __init__(self, master, text="", bg=None, fg=None, font=None, anchor="w"):
        self._fnt = font or F(11)
        self._full = str(text)
        super().__init__(master, text=self._full, bg=bg, fg=fg, font=self._fnt,
                         anchor=anchor, width=1)
        self.bind("<Configure>", self._fit)

    def set(self, text: str):
        self._full = str(text)
        self._fit()

    def _fit(self, event=None):
        w = self.winfo_width()
        if w <= 6:
            return
        f = self._fnt
        full = self._full
        if not full:
            if self.cget("text"):
                self.configure(text="")
            return
        if f.measure(full) <= w:
            disp = full
        else:
            lo, hi = 0, len(full)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if f.measure(full[:mid] + "…") <= w:
                    lo = mid
                else:
                    hi = mid - 1
            disp = full[:lo].rstrip() + "…"
        if self.cget("text") != disp:
            self.configure(text=disp)


class CopyBtn(tk.Canvas):
    """小复制键：点一下复制，图标短暂变成 ✓。"""

    def __init__(self, master, bg, value: str, size=22):
        s = px(size)
        super().__init__(master, width=s, height=s, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._s = s
        self._bg = bg
        self._val = str(value)
        self._hover = False
        self._ok = False
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Button-1>", self._click)
        self._draw()

    def _draw(self):
        self.delete("all")
        s = self._s
        if self._hover or self._ok:
            paint_round(self, 0, 0, s, s, px(6), TH.w16 if self._hover else TH.w08)
        col = TH.accent if self._ok else (TH.hi if self._hover else TH.faint)
        draw_icon(self, "check" if self._ok else "copy", s / 2.0, s / 2.0, px(12.5), col)

    def _enter(self, e):
        self._hover = True
        self._draw()

    def _leave(self, e):
        self._hover = False
        self._draw()

    def _click(self, e):
        try:
            self.clipboard_clear()
            self.clipboard_append(self._val)
            self._ok = True
            self._draw()
            self.after(1100, self._reset)
        except Exception:
            pass

    def _reset(self):
        self._ok = False
        try:
            self._draw()
        except Exception:
            pass


class SlimScroll(tk.Canvas):
    """自绘细滚动条（8px 轨道，w16 圆角滑块）。"""

    def __init__(self, master, target, bg, width=10):
        super().__init__(master, width=px(width), bg=bg, highlightthickness=0, bd=0)
        self.target = target
        self._bg = bg
        self._first = 0.0
        self._last = 1.0
        self._drag = None
        self._hover = False
        self.bind("<Configure>", lambda e: self._redraw())
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        try:
            target.configure(yscrollcommand=self._on_scroll)
        except Exception:
            pass

    def _on_scroll(self, first, last):
        self._first = float(first)
        self._last = float(last)
        self._redraw()

    def _geom(self):
        H = self.winfo_height()
        span = max(0.0, min(1.0, self._last - self._first))
        thumb = max(px(24), int(round(span * H)))
        thumb = min(thumb, max(1, H))
        travel = max(1, H - thumb)
        top = int(round((self._first / max(1e-9, 1.0 - span)) * travel)) if span < 1.0 else 0
        return H, span, thumb, top

    def _redraw(self):
        self.delete("all")
        H, span, thumb, top = self._geom()
        if H <= 2 or span >= 0.999:
            return
        w = px(6)
        x = (self.winfo_width() - w) // 2
        fill = TH.w20 if self._hover else TH.w16
        paint_round(self, max(0, x), top, w, thumb, w // 2, fill)

    def _press(self, e):
        H, span, thumb, top = self._geom()
        if span >= 0.999:
            return
        if top <= e.y <= top + thumb:
            self._drag = (e.y, self._first)
        else:
            travel = max(1, H - thumb)
            new_first = (e.y - thumb / 2.0) / travel * (1.0 - span)
            self.target.yview_moveto(max(0.0, min(1.0 - span, new_first)))
            self._drag = (e.y, max(0.0, min(1.0 - span, new_first)))

    def _motion(self, e):
        if not self._drag:
            return
        H, span, thumb, _ = self._geom()
        y0, f0 = self._drag
        travel = max(1, H - thumb)
        new_first = f0 + (e.y - y0) / travel * (1.0 - span)
        self.target.yview_moveto(max(0.0, min(1.0 - span, new_first)))

    def _release(self, e):
        self._drag = None

    def _enter(self, e):
        self._hover = True
        self._redraw()

    def _leave(self, e):
        self._hover = False
        self._redraw()


class ScrollArea(tk.Frame):
    """纵向滚动区域：Canvas + 内嵌 Frame + 自绘滚动条 + 滚轮。"""

    def __init__(self, master, bg):
        super().__init__(master, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.canvas.configure(yscrollincrement=px(26))
        self.sb = SlimScroll(self, self.canvas, bg, width=10)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.sb.pack(side="right", fill="y")
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window(0, 0, anchor="nw", window=self.inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.inner.bind("<Configure>", self._on_inner)
        try:
            self.winfo_toplevel().bind_all("<MouseWheel>", self._wheel, add="+")
        except Exception:
            pass

    def _on_canvas(self, e):
        self.canvas.itemconfigure(self._win, width=e.width)
        self._sync()

    def _on_inner(self, e=None):
        self._sync()

    def _sync(self):
        h = self.inner.winfo_reqheight()
        w = max(1, self.canvas.winfo_width())
        self.canvas.configure(scrollregion=(0, 0, w, h))

    def _wheel(self, e):
        try:
            if not self.winfo_exists():
                return
            w = e.widget
            inside = False
            while w is not None:
                if w is self.inner or w is self.canvas:
                    inside = True
                    break
                w = getattr(w, "master", None)
            if not inside:
                return
            self.canvas.yview_scroll(int(-e.delta / 120) * 2, "units")
        except Exception:
            pass

    def to_top(self):
        self.canvas.yview_moveto(0)


class RPanel(tk.Frame):
    """圆角面板：背景画在 Canvas 上，.inner 是内容容器（自动高度 / 可选拉伸）。"""

    def __init__(self, master, bg, fill, radius=9, outline=None, inset=(10, 10),
                 stretch=False, width=None):
        super().__init__(master, bg=bg)
        self._bg = bg
        self._fill = fill
        self._radius = px(radius)
        self._outline = outline
        self._inset = (px(inset[0]), px(inset[1]))
        self._stretch = stretch
        self._ch = 1
        self._painted = (0, 0)
        self.cv = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, height=1)
        if width is not None:
            self.cv.configure(width=px(width))
        self.cv.pack(fill="both", expand=True)
        self.inner = tk.Frame(self.cv, bg=fill)
        self._win = self.cv.create_window(0, 0, anchor="nw", window=self.inner)
        self.cv.bind("<Configure>", self._on_cv)
        self.inner.bind("<Configure>", self._on_inner)

    def _on_cv(self, e):
        w, h = e.width, e.height
        if w <= 2 or h <= 2:
            return
        ix, iy = self._inset
        self.cv.coords(self._win, ix, iy)
        if self._stretch:
            self.cv.itemconfigure(self._win, width=max(1, w - 2 * ix),
                                  height=max(1, h - 2 * iy))
        else:
            self.cv.itemconfigure(self._win, width=max(1, w - 2 * ix))
        self._paint(w, h)

    def _on_inner(self, e=None):
        if self._stretch:
            return
        iy = self._inset[1]
        need = max(1, self.inner.winfo_reqheight() + 2 * iy)
        if need != self._ch:
            self._ch = need
            self.cv.configure(height=need)
            w = self.cv.winfo_width()
            if w > 2:
                self._paint(w, need)

    def _paint(self, w, h):
        if (w, h) == self._painted:
            return
        self._painted = (w, h)
        self.cv.delete("bgp")
        paint_round(self.cv, 0, 0, w, h, min(self._radius, h // 2, w // 2),
                    self._fill, self._outline, tags=("bgp",))
        self.cv.tag_lower("bgp")


# ---------------------------------------------------------------------------
# 主程序界面
# ---------------------------------------------------------------------------
W_LEFT = 360  # 左栏逻辑宽度


class App:
    def __init__(self, root: tk.Tk, initial: str | None = None):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        # 取消信号用 Event（线程安全），绝不把 tk 变量递给后台线程
        self.cancel_evt = threading.Event()
        self._cancellable = False

        # 分析结果缓存：拆一个 200MB+ 的分发包要展开一次 APK，
        # 「分析」后紧接着「拆分」就别重复展开了。
        self._pkg: sp.Package | None = None
        self._det: sp.Detection | None = None
        self._key: str | None = None
        self.result: dict | None = None

        self._wrap_labels: list = []
        self._dialog = None
        self._tab_idx = 0
        self._maximized = False
        self._normal_geom = (0, 0, 0, 0)
        self._rs = None
        self._hwnd = None
        self._drop_hook = None
        self._toast_timer = None
        self._toast_esc = None
        self._log_lines: list = []
        self._status_tone = "idle"

        self.var_input = tk.StringVar()
        self.var_out = tk.StringVar()
        self.var_status = tk.StringVar(value="就绪 · 请选择待拆分文件")
        self.var_report = tk.BooleanVar(value=True)
        self.var_injected = tk.BooleanVar(value=False)
        self.var_payload = tk.BooleanVar(value=False)
        self.var_light = tk.BooleanVar(value=(getattr(TH, "mode", "dark") == "light"))

        self._setup_window()
        self.build_ui()
        self._update_header()
        self.show_tab(0)
        if initial and Path(initial).is_file():
            self.var_input.set(str(Path(initial)))
            self.auto_output()
            self._update_header()

        self.root.after(80, self.poll)

    # -----------------------------------------------------------------------
    # 窗口外壳（自绘标题栏：无边框窗口 + 任务栏登记 + 边缘拖拽缩放）
    # -----------------------------------------------------------------------
    def _setup_window(self):
        r = self.root
        S = TH.S
        r.overrideredirect(True)
        r.configure(bg=TH.base)
        r.title(f"SplitPatch · 集成包拆分器  v{sp.__version__}")
        w, h = round(1220 * S), round(790 * S)
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - round(18 * S))
        r.geometry(f"{w}x{h}+{x}+{y}")
        r.minsize(round(980 * S), round(650 * S))
        self._normal_geom = (x, y, w, h)
        self._apply_native_style()
        self._apply_window_icon()

    def _apply_window_icon(self):
        """窗口 / 任务栏图标：同目录 icon.png（没有就静默跳过）。"""
        try:
            base = tk.PhotoImage(file=str(Path(__file__).with_name("icon.png")))
        except Exception:
            return
        imgs = [base]
        for factor in (8, 16):       # 256 → 32 / 16，任务栏与 Alt-Tab 两档
            try:
                imgs.append(base.subsample(factor))
            except Exception:
                pass
        self._win_icons = imgs
        try:
            self.root.iconphoto(True, *imgs)
        except Exception:
            pass
        # Tk 把图标挂在窗口类上；再显式 WM_SETICON 一次，任务栏 / Alt-Tab 一定拿得到
        try:
            u = ctypes.windll.user32
            hwnd = self._hwnd or u.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            u.GetClassLongPtrW.restype = ctypes.c_void_p
            u.GetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u.SendMessageW.restype = ctypes.c_void_p
            u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                       ctypes.c_void_p, ctypes.c_void_p]
            big = u.GetClassLongPtrW(hwnd, -14)    # GCLP_HICON
            small = u.GetClassLongPtrW(hwnd, -34)  # GCLP_HICONSM
            for slot, handle in ((1, big), (0, small)):   # ICON_BIG / ICON_SMALL
                if handle:
                    u.SendMessageW(hwnd, 0x0080, slot, handle)
        except Exception:
            pass

    def _apply_native_style(self):
        """无边框窗口也要出现在任务栏 / Alt-Tab 里。"""
        try:
            self.root.update_idletasks()
            u = ctypes.windll.user32
            hwnd = u.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            GWL_EXSTYLE = -20
            st = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
            u.SetWindowLongW(hwnd, GWL_EXSTYLE, (st | 0x40000) & ~0x80)  # WS_EX_APPWINDOW
            try:
                # Win11：让无边框窗口也带系统圆角（不支持则静默忽略）
                pref = ctypes.c_int(2)  # DWMWCP_ROUND
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
            except Exception:
                pass
            u.ShowWindow(hwnd, 0)
            u.ShowWindow(hwnd, 5)
            self._hwnd = hwnd
            if self._drop_hook is None:
                self._drop_hook = _install_file_drop(hwnd, self._on_drop_files)
        except Exception:
            self._hwnd = None

    def _work_area(self):
        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                        ("r", ctypes.c_long), ("b", ctypes.c_long)]
        rc = RECT()
        try:
            ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0)
            if rc.r > rc.l and rc.b > rc.t:
                return rc.l, rc.t, rc.r, rc.b
        except Exception:
            pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def minimize(self):
        if self._hwnd:
            try:
                ctypes.windll.user32.ShowWindow(self._hwnd, 6)  # SW_MINIMIZE
                return
            except Exception:
                pass
        self.root.iconify()

    def toggle_max(self):
        r = self.root
        if self._maximized:
            x, y, w, h = self._normal_geom
            r.geometry(f"{w}x{h}+{x}+{y}")
        else:
            self._normal_geom = (r.winfo_x(), r.winfo_y(), r.winfo_width(), r.winfo_height())
            l, t, rr, b = self._work_area()
            r.geometry(f"{rr - l}x{b - t}+{l}+{t}")
        self._maximized = not self._maximized
        if hasattr(self, "win_max"):
            self.win_max.set_icon("restore" if self._maximized else "max")

    def _tb_press(self, e):
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _tb_motion(self, e):
        if self._maximized or not getattr(self, "_drag", None):
            return
        x = e.x_root - self._drag[0]
        y = e.y_root - self._drag[1]
        self.root.geometry(f"+{x}+{y}")
        nx, ny, nw, nh = self._normal_geom
        self._normal_geom = (x, y, nw, nh)

    def _install_grips(self):
        """窗口边缘的透明拖拽条（左/右/下 + 两个下角）。"""
        body = self.body
        g = px(5)
        corners = px(12)
        minw, minh = round(980 * TH.S), round(650 * TH.S)
        left_w = px(W_LEFT)

        def begin(edge):
            def h(e):
                if self._maximized:
                    return
                r = self.root
                self._rs = (edge, e.x_root, e.y_root, r.winfo_x(), r.winfo_y(),
                            r.winfo_width(), r.winfo_height())
            return h

        def motion(e):
            if not self._rs:
                return
            edge, rx, ry, x0, y0, w0, h0 = self._rs
            dx, dy = e.x_root - rx, e.y_root - ry
            nx, ny, nw, nh = x0, y0, w0, h0
            if "w" in edge:
                nx = min(x0 + dx, x0 + w0 - minw)
                nw = w0 + (x0 - nx)
            if "e" in edge:
                nw = max(minw, w0 + dx)
            if "s" in edge:
                nh = max(minh, h0 + dy)
            self.root.geometry(f"{nw}x{nh}+{nx}+{ny}")

        def end(e):
            self._rs = None

        def mk(parent, **place):
            f = tk.Frame(parent, bd=0, highlightthickness=0)
            f.place(**place)
            return f

        strips = [
            (mk(body, x=0, y=0, width=g, relheight=1.0), TH.left, "sb_h_double_arrow", "w"),
            (mk(body, relx=1.0, x=-g, y=0, width=g, relheight=1.0), TH.base, "sb_h_double_arrow", "e"),
            (mk(body, x=0, rely=1.0, y=-g, width=left_w, height=g), TH.left, "sb_v_double_arrow", "s"),
            (mk(body, x=left_w, rely=1.0, y=-g, relwidth=1.0, width=-left_w, height=g),
             TH.base, "sb_v_double_arrow", "s"),
            (mk(body, x=0, rely=1.0, y=-corners, width=corners, height=corners),
             TH.left, "size_ne_sw", "sw"),
            (mk(body, relx=1.0, x=-corners, rely=1.0, y=-corners, width=corners, height=corners),
             TH.base, "size_nw_se", "se"),
        ]
        for f, bg, cursor, edge in strips:
            f.configure(bg=bg, cursor=cursor)
            f.bind("<Button-1>", begin(edge))
            f.bind("<B1-Motion>", motion)
            f.bind("<ButtonRelease-1>", end)

    # -----------------------------------------------------------------------
    # 界面
    # -----------------------------------------------------------------------
    def build_ui(self):
        r = self.root

        # ---- 标题栏 40px ----
        self.titlebar = tk.Canvas(r, height=px(40), bg=TH.titlebar,
                                  highlightthickness=0, bd=0)
        self.titlebar.pack(fill="x")
        self._paint_titlebar()
        self.titlebar.bind("<Configure>", lambda e: self._paint_titlebar())
        self.titlebar.bind("<Button-1>", self._tb_press)
        self.titlebar.bind("<B1-Motion>", self._tb_motion)
        self.titlebar.bind("<Double-Button-1>", lambda e: self.toggle_max())
        self.win_min = WinBtn(self.titlebar, "min", self.minimize)
        self.win_max = WinBtn(self.titlebar, "max", self.toggle_max)
        self.win_close = WinBtn(self.titlebar, "close", self.on_close)
        for i, b in enumerate((self.win_min, self.win_max, self.win_close)):
            b.place(relx=1.0, x=-px(46) * (3 - i), y=0)

        # ---- 工具栏 52px：只留一个主按钮 + 幽灵按钮 ----
        bar = tk.Frame(r, bg=TH.base, height=px(52))
        bar.pack(fill="x")
        bar.pack_propagate(False)
        self.btn_split = Btn(bar, "开始拆分", self.start_split, TH.base, kind="primary", icon="play")
        self.btn_split.pack(side="left", padx=(px(14), px(8)), pady=px(10))
        self.btn_analyze = Btn(bar, "分析结构", self.analyze, TH.base, kind="ghost", icon="scan")
        self.btn_analyze.pack(side="left", padx=(0, px(8)), pady=px(10))
        self.btn_cancel = Btn(bar, "取消", self.request_cancel, TH.base, kind="ghost", icon="x")
        self.btn_cancel.pack(side="left", padx=(0, px(8)), pady=px(10))
        self.btn_open = Btn(bar, "打开输出目录", self.open_output, TH.base, kind="ghost", icon="folder")
        self.btn_open.pack(side="left", padx=(0, px(8)), pady=px(10))
        self.btn_report = Btn(bar, "查看报告", self.open_report, TH.base, kind="ghost", icon="doc")
        self.btn_report.pack(side="left", padx=(0, px(8)), pady=px(10))
        for b in (self.btn_cancel, self.btn_open, self.btn_report):
            b.set_enabled(False)
        self.auto_bar = bar
        Chip(bar, "纯本地处理 · 不联网", bg=TH.base, dot_color=TH.accent).pack(side="right", padx=(0, px(14)))
        tk.Frame(r, bg=TH.w08, height=1).pack(fill="x")

        # ---- 状态栏 28px（先于主体 pack，保证贴底） ----
        st = tk.Frame(r, bg=TH.w06, height=px(28))
        st.pack(side="bottom", fill="x")
        st.pack_propagate(False)
        tk.Frame(st, bg=TH.w08, height=1).pack(side="top", fill="x")
        self.pbar = tk.Frame(st, bg=TH.accent)
        self._dot = tk.Canvas(st, width=px(14), height=px(16), bg=TH.w06,
                              highlightthickness=0, bd=0)
        self._dot.pack(side="left", padx=(px(9), px(4)))
        self._set_dot(TH.accent)
        tk.Label(st, textvariable=self.var_status, bg=TH.w06, fg=TH.sub,
                 font=F(10.5), anchor="w").pack(side="left")
        self.lbl_pct = tk.Label(st, text="", bg=TH.w06, fg=TH.hi, font=F(10.5, True))
        self.lbl_pct.pack(side="right", padx=(0, px(12)))
        tk.Label(st, text="纯本地静态解包，不联网 · 仅处理你有权处理的安装包",
                 bg=TH.w06, fg=TH.faint, font=F(10)).pack(side="right", padx=(0, px(14)))

        # ---- 主体：左配置 / 右概览·日志 ----
        self.body = tk.Frame(r, bg=TH.base)
        self.body.pack(fill="both", expand=True)
        self._build_left()
        self._build_right()
        self._install_grips()

    def _paint_titlebar(self):
        tb = self.titlebar
        tb.delete("bgp")
        w = tb.winfo_width()
        h = px(40)
        if w <= 2:
            return
        tb.create_rectangle(0, h - 1, w, h, fill=TH.w08, outline="", tags="bgp")
        # 应用图标：方案 03「断开的 S」（与 Android 图标同源）
        d = px(20)
        ix, iy = px(12), (h - d) // 2
        draw_app_mark(tb, ix, iy, d, tags=("bgp",))
        # 标题 + 版本
        title = "SplitPatch · 集成包拆分器"
        ft = F(12, True); fv = F(10.5)
        tx = ix + d + px(9)
        ty = h // 2
        tb.create_text(tx, ty, text=title, anchor="w", fill=TH.main, font=ft, tags="bgp")
        tb.create_text(tx + ft.measure(title) + px(8), ty, text=f"v{sp.__version__}",
                       anchor="w", fill=TH.faint, font=fv, tags="bgp")

    def _build_left(self):
        left = tk.Frame(self.body, bg=TH.left, width=px(W_LEFT))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.left = left

        hd = tk.Frame(left, bg=TH.left)
        hd.pack(fill="x", padx=px(14), pady=(px(14), px(10)))
        tk.Label(hd, text="处理配置", bg=TH.left, fg=TH.mid, font=F(11, True)).pack(side="left")
        tk.Label(hd, text="单文件", bg=TH.left, fg=TH.faint, font=F(10)).pack(side="right")

        # 卡片 ① 待拆分文件
        c1 = RPanel(left, bg=TH.left, fill=TH.left_card, radius=9, inset=(10, 10))
        c1.pack(fill="x", padx=px(14), pady=(0, px(10)))
        c1.inner.columnconfigure(0, weight=1)
        tk.Label(c1.inner, text="① 待拆分文件", bg=TH.left_card, fg=TH.label,
                 font=F(10, True), anchor="w").grid(row=0, column=0, columnspan=3, sticky="w")
        self.entry_in = Field(c1.inner, self.var_input, bg=TH.left_card)
        self.entry_in.grid(row=1, column=0, sticky="ew", pady=(px(6), 0))
        Btn(c1.inner, "浏览…", self.choose_input, TH.left_card, kind="ghost", h=30,
            font_px=11, padx=10).grid(row=1, column=1, padx=(px(6), 0), pady=(px(6), 0))

        # 卡片 ② 输出目录
        c2 = RPanel(left, bg=TH.left, fill=TH.left_card, radius=9, inset=(10, 10))
        c2.pack(fill="x", padx=px(14), pady=(0, px(12)))
        c2.inner.columnconfigure(0, weight=1)
        tk.Label(c2.inner, text="② 输出目录", bg=TH.left_card, fg=TH.label,
                 font=F(10, True), anchor="w").grid(row=0, column=0, columnspan=3, sticky="w")
        self.entry_out = Field(c2.inner, self.var_out, bg=TH.left_card)
        self.entry_out.grid(row=1, column=0, sticky="ew", pady=(px(6), 0))
        Btn(c2.inner, "浏览…", self.choose_output, TH.left_card, kind="ghost", h=30,
            font_px=11, padx=10).grid(row=1, column=1, padx=(px(6), 0), pady=(px(6), 0))
        self.btn_auto = Btn(c2.inner, "自动", self.auto_output, TH.left_card, kind="ghost",
                            h=30, font_px=11, padx=8)
        self.btn_auto.grid(row=1, column=2, padx=(px(6), 0), pady=(px(6), 0))

        # 选项（迷你开关行）
        tk.Label(left, text="选项", bg=TH.left, fg=TH.mid, font=F(11, True),
                 anchor="w").pack(fill="x", padx=px(16), pady=(px(4), px(4)))
        for title, hint, var in [
            ("生成 HTML 拆分报告", "结构、校验值、注入组件一页看完", self.var_report),
            ("一并导出注入组件（loader / so / config）", "仅重新集成或研究补丁时需要", self.var_injected),
            ("无原版时导出散文件（仅供分析）", "没有内嵌原版时逐条导出，便于排查", self.var_payload),
        ]:
            rowf = tk.Frame(left, bg=TH.left)
            rowf.pack(fill="x", padx=px(16), pady=(px(3), px(6)))
            Switch(rowf, var, bg=TH.left).pack(side="left", anchor="n", pady=(px(2), 0),
                                              padx=(px(2), px(10)))
            txt = tk.Frame(rowf, bg=TH.left)
            txt.pack(side="left", fill="x", expand=True)
            tk.Label(txt, text=title, bg=TH.left, fg=TH.main, font=F(12, True),
                     anchor="w").pack(fill="x")
            tk.Label(txt, text=hint, bg=TH.left, fg=TH.sub, font=F(10), anchor="w",
                     justify="left", wraplength=px(268)).pack(fill="x", pady=(px(1), 0))

        foot = tk.Frame(left, bg=TH.left)
        foot.pack(side="bottom", fill="x", padx=px(14), pady=(px(4), px(10)))
        tk.Frame(foot, bg=TH.w08, height=1).pack(fill="x", pady=(0, px(8)))
        trow = tk.Frame(foot, bg=TH.left)
        trow.pack(fill="x", pady=(0, px(7)))
        tk.Label(trow, text="浅色界面", bg=TH.left, fg=TH.sub,
                 font=F(10.5)).pack(side="left")
        self.sw_theme = Switch(trow, self.var_light, cmd=self._on_theme_toggle, bg=TH.left)
        self.sw_theme.pack(side="right")
        tk.Label(foot, text="小提示：把 .apk / .zip 直接拖进窗口也能加载，或把路径粘贴进上面的输入框。",
                 bg=TH.left, fg=TH.faint, font=F(10), anchor="w", justify="left",
                 wraplength=px(300)).pack(fill="x")

    def _build_right(self):
        right = tk.Frame(self.body, bg=TH.base)
        right.pack(side="left", fill="both", expand=True)
        self.right = right

        # 详情头：图标 + 名称 + 路径 + 分段控件
        head = tk.Frame(right, bg=TH.base)
        head.pack(fill="x", padx=px(18), pady=(px(16), px(10)))
        self.head_icon = tk.Canvas(head, width=px(42), height=px(42), bg=TH.base,
                                   highlightthickness=0, bd=0)
        self.head_icon.pack(side="left")
        tcol = tk.Frame(head, bg=TH.base)
        tcol.pack(side="left", fill="x", expand=True, padx=(px(12), px(10)))
        self.head_name = ElideLabel(tcol, "未加载文件", bg=TH.base, fg=TH.hi, font=F(16, True))
        self.head_name.pack(fill="x", anchor="w")
        self.head_sub = ElideLabel(tcol, "从左侧选择待拆分的安装包", bg=TH.base, fg=TH.sub, font=F(10.5))
        self.head_sub.pack(fill="x", anchor="w", pady=(px(2), 0))
        self.tab = Segmented(head, ["概览", "日志"], index=0, cmd=self._on_tab, bg=TH.base)
        self.tab.pack(side="right", anchor="n", pady=(px(2), 0))

        self.content = tk.Frame(right, bg=TH.base)
        self.content.pack(fill="both", expand=True)

        # 空状态（未分析 / 无数据）
        self.empty_view = tk.Frame(self.content, bg=TH.base)
        self._build_empty(self.empty_view)

        # 概览（可滚动）
        self.ov_area = ScrollArea(self.content, TH.base)
        self.ov = tk.Frame(self.ov_area.inner, bg=TH.base)
        self.ov.pack(fill="x", padx=px(18), pady=(0, px(16)))
        self.ov.bind("<Configure>", self._on_ov_cfg)

        # 日志
        self.log_view = tk.Frame(self.content, bg=TH.base)
        lp = RPanel(self.log_view, bg=TH.base, fill=TH.logbg, radius=9, outline=TH.w06,
                    inset=(12, 10), stretch=True)
        lp.pack(fill="both", expand=True, padx=px(18), pady=(0, px(14)))
        self.txt = tk.Text(lp.inner, bg=TH.logbg, fg=TH.main, insertbackground=TH.main,
                           relief="flat", bd=0, highlightthickness=0, font=F(10.5, mono=True),
                           wrap="word", padx=px(2), pady=px(2), state="disabled",
                           selectbackground=_over(TH.accent, 0.35, TH.logbg))
        self.txt.pack(side="left", fill="both", expand=True)
        SlimScroll(lp.inner, self.txt, TH.logbg, width=10).pack(side="right", fill="y")
        for tag, color in [("ok", TH.accent), ("warn", TH.warm), ("bad", TH.hot),
                           ("muted", TH.sub), ("info", TH.main), ("blue", TH.blue)]:
            self.txt.tag_configure(tag, foreground=color)

        if self._log_lines:
            self._restore_log()
        else:
            self.log("就绪。选一个修补后的 .apk，或装着它的 .zip / .apks / .xapk。", "muted")
            self.log("小提示：把文件直接拖进窗口、或把路径粘贴进左侧输入框都行。", "muted")

    def _build_empty(self, parent):
        box = tk.Frame(parent, bg=TH.base)
        box.pack(expand=True)
        gly = tk.Canvas(box, width=px(52), height=px(52), bg=TH.base, highlightthickness=0, bd=0)
        gly.pack()
        paint_round(gly, 0, 0, px(52), px(52), px(14), TH.w06, TH.w08)
        draw_icon(gly, "doc", px(26), px(26), px(24), TH.sub)
        tk.Label(box, text="还没有可查看的检测结果", bg=TH.base, fg=TH.main,
                 font=F(13, True)).pack(pady=(px(10), px(4)))
        tk.Label(box, text="从左侧「浏览…」选一个安装包，或把 .apk / .zip 直接拖进窗口，\n点「分析结构」先看结构，或直接「开始拆分」一步到位。",
                 bg=TH.base, fg=TH.sub, font=F(11), justify="center").pack()
        Btn(box, "选择文件…", self.choose_input, TH.base, kind="primary",
            icon="folder").pack(pady=(px(12), 0))

    def _update_header(self):
        hi = self.head_icon
        hi.delete("all")
        size = px(42)
        loaded = self._det is not None or self.result is not None
        if loaded:
            paint_round(hi, 0, 0, size, size, px(11), TH.accent_soft)
            draw_icon(hi, "doc", size / 2.0, size / 2.0, px(20), TH.accent)
        else:
            paint_round(hi, 0, 0, size, size, px(11), TH.w06, TH.w08)
            draw_icon(hi, "doc", size / 2.0, size / 2.0, px(20), TH.sub)
        src = self.var_input.get().strip()
        if src:
            self.head_name.set(Path(src).name)
            self.head_sub.set(str(src))
        else:
            self.head_name.set("未加载文件")
            self.head_sub.set("从左侧选择待拆分的安装包")

    # -----------------------------------------------------------------------
    # 概览渲染
    # -----------------------------------------------------------------------
    def _on_ov_cfg(self, e):
        w = e.width - px(20)
        for lbl in self._wrap_labels:
            try:
                if lbl.winfo_exists():
                    lbl.configure(wraplength=max(px(160), w))
            except Exception:
                pass

    def _section(self, parent, title, note=None, top=18):
        wrap = tk.Frame(parent, bg=TH.base)
        wrap.pack(fill="x", pady=(px(top), 0))
        hrow = tk.Frame(wrap, bg=TH.base)
        hrow.pack(fill="x", pady=(0, px(8)))
        tk.Label(hrow, text=title, bg=TH.base, fg=TH.mid, font=F(11, True)).pack(side="left")
        if note:
            tk.Label(hrow, text=note, bg=TH.base, fg=TH.faint, font=F(10)).pack(
                side="left", padx=(px(8), 0))
        body = tk.Frame(wrap, bg=TH.base)
        body.pack(fill="x")
        return body

    def _para(self, parent, text, fg=None, bullet=None, top=0, bold=False):
        row = tk.Frame(parent, bg=TH.base)
        row.pack(fill="x", pady=(px(top), px(4)))
        if bullet:
            c = tk.Canvas(row, width=px(12), height=px(16), bg=TH.base,
                          highlightthickness=0, bd=0)
            c.pack(side="left", anchor="n", pady=(px(4), 0))
            ci = _circle_img(px(5), bullet)
            if ci is not None:
                c.create_image(px(1), 0, anchor="nw", image=ci)
            else:
                c.create_oval(px(1), 0, px(1) + px(5), px(5), fill=bullet, outline="")
            pad = (px(6), 0)
        else:
            pad = (0, 0)
        lbl = tk.Label(row, text=text, bg=TH.base, fg=fg or TH.sub,
                       font=F(10.5, bold), justify="left", anchor="w", wraplength=px(540))
        lbl.pack(side="left", fill="x", expand=True, padx=pad)
        self._wrap_labels.append(lbl)
        return lbl

    def _chip_row(self, parent, items, top=0):
        row = tk.Frame(parent, bg=TH.base)
        row.pack(fill="x", anchor="w", pady=(px(top), px(2)))
        for text, dot in items:
            Chip(row, text, bg=TH.base, dot_color=dot).pack(side="left", padx=(0, px(6)))
        return row

    def _tile(self, parent, label, value, sub):
        p = RPanel(parent, bg=TH.base, fill=TH.card, radius=9, inset=(10, 9))
        p.inner.columnconfigure(0, weight=1)
        tk.Label(p.inner, text=label, bg=TH.card, fg=TH.label, font=F(10, True),
                 anchor="w").grid(row=0, column=0, sticky="w")
        ElideLabel(p.inner, value, bg=TH.card, fg=TH.hi, font=F(15, True)).grid(
            row=1, column=0, sticky="ew", pady=(px(2), 0))
        ElideLabel(p.inner, sub, bg=TH.card, fg=TH.sub, font=F(10)).grid(
            row=2, column=0, sticky="ew", pady=(px(3), 0))
        return p

    def _kv(self, parent, label, value, mono=False, value_color=None, chips=None,
            copy_value=None):
        row = RPanel(parent, bg=TH.base, fill=TH.card, radius=8, inset=(12, 7))
        row.pack(fill="x", pady=(0, px(6)))
        inner = row.inner
        inner.grid_columnconfigure(1, weight=1)
        inner.grid_columnconfigure(0, minsize=px(72))
        tk.Label(inner, text=label, bg=TH.card, fg=TH.label, font=F(10, True),
                 anchor="w").grid(row=0, column=0, sticky="w", padx=(0, px(10)))
        ElideLabel(inner, value, bg=TH.card, fg=value_color or TH.main,
                   font=F(10.5 if mono else 11, mono=mono)).grid(row=0, column=1, sticky="ew")
        col = 2
        if chips:
            cf = tk.Frame(inner, bg=TH.card)
            cf.grid(row=0, column=col, sticky="e", padx=(px(8), 0))
            col += 1
            for text, dot in chips:
                Chip(cf, text, bg=TH.card, dot_color=dot, h=20, font_px=10,
                     fill=_over(TH.ink, 0.08, TH.card)).pack(side="left", padx=(px(4), 0))
        if copy_value is not None:
            CopyBtn(inner, TH.card, copy_value).grid(row=0, column=col, sticky="e",
                                                     padx=(px(6), 0))
        return row

    def render_overview(self):
        self._update_header()
        for ch in list(self.ov.winfo_children()):
            ch.destroy()
        self._wrap_labels = []
        det = self._det
        res = self.result
        if det is None and res is None:
            self._update_header()
            return
        ov = self.ov
        pkg = self._pkg

        # ---- chips 行 ----
        chips = []
        if det is not None:
            if det.found:
                chips.append((f"框架 · {det.framework}", TH.accent))
                chips.append((f"模式 · {det.mode}", TH.blue))
                chips.append((f"{det.total_entries} 条目", None))
                if det.origin_entry:
                    chips.append((f"原版 · {self._origin_size()}", TH.accent))
                else:
                    chips.append(("未内嵌原版", TH.warm))
            else:
                chips.append(("未识别为集成注入结构", TH.warm))
        if res is not None:
            sig = res.get("signature")
            if sig:
                m = sig.get("match", "unknown")
                if m == "match":
                    chips.append(("签名一致", TH.accent))
                elif m == "mismatch":
                    chips.append(("签名不一致", TH.hot))
                else:
                    chips.append(("签名无法自动核对", TH.warm))
        if chips:
            self._chip_row(ov, chips)

        # ---- 未识别：解释 + 诊断 ----
        if det is not None and not det.found:
            body = self._section(ov, "诊断", None, top=14)
            self._para(body, "这个包里没有发现 LSPatch / NPatch 的集成注入结构，"
                             "可能不是集成模式打包，或者用了其它框架。仍可点「开始拆分」"
                             "生成一份诊断报告，或切到「日志」查看逐条识别记录。", fg=TH.sub)

        # ---- 概览指标卡 ----
        if det is not None and det.found:
            body = self._section(ov, "概览", "根据中央目录与注入结构识别")
            grid = tk.Frame(body, bg=TH.base)
            grid.pack(fill="x")
            cols = 3
            for c in range(cols):
                grid.columnconfigure(c, weight=1, uniform="tile")
            module_n = len(det.module_entries)
            tiles = [
                ("打包框架", det.framework, "由 config.json / 注入目录识别"),
                ("打包模式", det.mode, "集成模式 / 本地模式"),
                ("注入目录", det.prefix or "—", f"共 {len(det.injected_entries)} 个注入条目"),
                ("中央目录", f"{det.total_entries} 条", "修补包 ZIP 条目总数"),
                ("内嵌原版", self._origin_size() if det.origin_entry else "未内嵌",
                 "可字节级还原" if det.origin_entry else "无法还原，需另找原版"),
                ("内置模块", f"{module_n} 个", "随包内置的补丁模块"),
            ]
            for i, (lab, val, sub) in enumerate(tiles):
                r_i, c_i = divmod(i, cols)
                padx = (0 if c_i == 0 else px(3), 0 if c_i == cols - 1 else px(3))
                self._tile(grid, lab, val, sub).grid(
                    row=r_i, column=c_i, sticky="ew", padx=padx, pady=(0, px(6)))

            # ---- 包内结构 ----
            body = self._section(ov, "包内结构", "拆分后生成的文件")
            has_row = False
            if det.origin_entry and pkg is not None and pkg.zf is not None:
                try:
                    zi = pkg.zf.getinfo(det.origin_entry)
                    name = Path(det.origin_entry).name
                    self._kv(body, "原版软件", name, mono=True,
                             chips=[(sp._mb(zi.file_size), None)], copy_value=name)
                    has_row = True
                except Exception:
                    pass
            if not has_row:
                self._kv(body, "原版软件", "未内嵌 · 无法还原，需另找原版",
                         value_color=TH.warm)
            mods = det.module_entries
            if mods and pkg is not None and pkg.zf is not None:
                for m in mods:
                    try:
                        zi = pkg.zf.getinfo(m)
                        size = sp._mb(zi.file_size)
                    except Exception:
                        size = "—"
                    name = Path(m).name
                    self._kv(body, "内置模块", name, mono=True,
                             chips=[(size, None)], copy_value=name)
            else:
                self._kv(body, "内置模块", "0 个 · 本地模式或已被移除",
                         value_color=TH.label)

        # ---- 签名核对（拆分完成后） ----
        if res is not None and res.get("signature"):
            sig = res["signature"]
            body = self._section(ov, "签名核对", "还原出的原版 APK 与原厂证书比对")
            m = sig.get("match", "unknown")
            if m == "match":
                txt, col = "一致 ✓ 原版签名与原厂证书匹配", TH.accent
            elif m == "mismatch":
                txt, col = "不一致 ✗ 请核对原厂证书", TH.hot
            else:
                txt, col = "无法自动核对", TH.warm
            self._kv(body, "核对结论", txt, value_color=col)
            if sig.get("reason"):
                self._kv(body, "判断依据", sig["reason"], value_color=TH.sub)
            self._kv(body, "签名方案", " / ".join(sig.get("schemes") or []) or "无签名", mono=True)
            expected = sig.get("expected_cert")
            if expected:
                self._kv(body, "原厂证书", sp._cert_label(expected), mono=True,
                         copy_value=expected)
            for c in sig.get("restored_certs", []):
                self._kv(body, "还原包证书", sp._cert_label(c), mono=True, copy_value=c)

        # ---- 输出结果（拆分完成后） ----
        if res is not None:
            outs = res.get("outputs", [])
            body = self._section(ov, "输出结果", f"共 {len(outs)} 个文件")
            self._kv(body, "输出目录", res.get("output_dir", ""), mono=True,
                     copy_value=res.get("output_dir", ""))
            for it in outs:
                label = "原版软件" if it.get("role") == "original" else "内置模块"
                crc_ok = bool(it.get("crc_ok"))
                self._kv(body, label, it.get("name", ""), mono=True,
                         chips=[(sp._mb(it.get("size", 0)), None),
                                ("CRC ✓" if crc_ok else "CRC ✗", TH.accent if crc_ok else TH.hot)],
                         copy_value=it.get("name", ""))

        # ---- 诊断与提示 ----
        notes = list(det.notes) if det is not None else []
        warns = list(res.get("warnings", [])) if res is not None else []
        if notes or warns:
            body = self._section(ov, "诊断与提示", None)
            for w in warns:
                self._para(body, w, fg=TH.warm, bullet=TH.warm)
            for n in notes:
                self._para(body, n, fg=TH.sub, bullet=TH.idle)

    def _origin_size(self) -> str:
        det = self._det
        if det is None or not det.origin_entry or self._pkg is None or self._pkg.zf is None:
            return "—"
        try:
            return sp._mb(self._pkg.zf.getinfo(det.origin_entry).file_size)
        except Exception:
            return "—"

    # -----------------------------------------------------------------------
    # 标签页 / 状态栏
    # -----------------------------------------------------------------------
    def _on_tab(self, idx: int):
        self._tab_idx = idx
        if idx == 1:
            self.empty_view.pack_forget()
            self.ov_area.pack_forget()
            self.log_view.pack(fill="both", expand=True)
        else:
            self.log_view.pack_forget()
            if self._det is None and self.result is None:
                self.ov_area.pack_forget()
                self.empty_view.pack(fill="both", expand=True)
            else:
                self.empty_view.pack_forget()
                self.ov_area.pack(fill="both", expand=True)

    def show_tab(self, idx: int):
        idx = 0 if idx == 0 else 1
        if self.tab._idx != idx:
            self.tab.set(idx, notify=False)
        self._on_tab(idx)

    def _set_dot(self, color: str):
        self._dot.delete("all")
        d = px(6)
        ci = _circle_img(d, color)
        if ci is not None:
            self._dot.create_image(px(4), (px(16) - d) // 2, anchor="nw", image=ci)
        else:
            self._dot.create_oval(px(4), 2, px(4) + d, 2 + d, fill=color, outline="")

    def set_status(self, text: str, tone: str = "idle"):
        self.var_status.set(text)
        self._status_tone = tone
        color = {"ok": TH.accent, "info": TH.blue, "warn": TH.warm,
                 "bad": TH.hot}.get(tone, TH.idle)
        self._set_dot(color)

    def set_progress(self, frac: float | None):
        """0..1 显示进度线；None 隐藏。"""
        if frac is None:
            self.pbar.place_forget()
            self.lbl_pct.configure(text="")
            return
        frac = max(0.0, min(1.0, frac))
        self.pbar.place(x=0, y=0, relwidth=max(0.012, frac), height=max(2, px(2)))
        self.pbar.lift()
        self.lbl_pct.configure(text=f"{int(round(frac * 100))}%")

    # -----------------------------------------------------------------------
    # 主题切换（深色 / 浅色两套令牌；切换时整窗按新令牌重建并保留现场）
    # -----------------------------------------------------------------------
    def _on_theme_toggle(self, on: bool):
        mode = "light" if on else "dark"
        if self.busy:
            # 处理中不重建界面：把开关拨回去并提示
            self.var_light.set(not on)
            try:
                self.sw_theme.set_value(not on)
            except Exception:
                pass
            self.set_status("正在处理 · 结束后再切换主题", "warn")
            return
        if mode == TH.mode:
            return
        # 延后一拍再重建，别在开关自己的事件回调里把控件销毁
        self.root.after(10, self._apply_theme, mode)

    def _apply_theme(self, mode: str):
        if mode not in _THEME_MODES or mode == TH.mode:
            self.var_light.set(getattr(TH, "mode", "dark") == "light")
            return
        if self.busy:
            self.var_light.set(getattr(TH, "mode", "dark") == "light")
            return
        self._cancel_toast()
        self._dialog = None
        for w in list(self.root.winfo_children()):
            try:
                w.destroy()
            except Exception:
                pass
        self._wrap_labels = []
        init_theme(self.root, mode)
        self.root.configure(bg=TH.base)
        self.var_light.set(mode == "light")
        self.build_ui()
        # 还原切换前的界面现场：按钮可用态 / 概览 / 当前标签 / 状态栏点色
        if self.result is not None:
            self.btn_open.set_enabled(True)
            if self.result.get("report_path"):
                self.btn_report.set_enabled(True)
        self.render_overview()
        self._update_header()
        self.show_tab(self._tab_idx)
        self.set_status(self.var_status.get(), self._status_tone)
        self.set_progress(None)
        save_theme_pref(mode)

    # -----------------------------------------------------------------------
    # 弹窗（应用内自绘，和整套材质统一）
    # -----------------------------------------------------------------------
    def _dialog_width(self, title: str, message: str, min_w: int, max_w: int) -> int:
        """按标题与正文的实际像素宽度收紧卡片，避免右边留一大块空白。"""
        try:
            f_msg, f_title = F(11), F(13, True)
            widest = f_title.measure(title) + px(32)
            for line in (message.split("\n") or [""]):
                widest = max(widest, f_msg.measure(line))
            need = widest + 2 * px(18) + px(6)
            return int(round(max(px(min_w), min(px(max_w), need)) / TH.S))
        except Exception:
            return max_w

    def _cancel_toast(self):
        if self._toast_timer is not None:
            try:
                self.root.after_cancel(self._toast_timer)
            except Exception:
                pass
            self._toast_timer = None
        if self._toast_esc is not None:
            try:
                self.root.unbind("<Escape>", self._toast_esc)
            except Exception:
                pass
            self._toast_esc = None

    def show_dialog(self, kind: str, title: str, message: str):
        if self._dialog is not None:
            try:
                self._dialog.destroy()
            except Exception:
                pass
            self._dialog = None
        self._cancel_toast()

        toast = (kind == "info")
        if toast:
            # 完成/提示：右下角浮层通知，不铺遮罩、不挡操作，约 10 秒自动收起
            host = self.root
            bg = TH.base
            width = self._dialog_width(title, message, 260, 370)
            card = RPanel(host, bg=bg, fill=TH.menu, radius=10, outline=TH.stroke,
                          inset=(18, 16), width=width)
            card.place(relx=1.0, rely=1.0, x=-px(16), y=-px(44), anchor="se")
            card.lift()
            self._dialog = card
        else:
            ov = tk.Frame(self.root, bg=TH.veil)
            ov.place(x=0, y=0, relwidth=1.0, relheight=1.0)
            ov.lift()
            self._dialog = ov
            width = self._dialog_width(title, message, 300, 430)
            card = RPanel(ov, bg=TH.veil, fill=TH.menu, radius=10, outline=TH.stroke,
                          inset=(18, 16), width=width)
            card.place(relx=0.5, rely=0.5, anchor="center")

        inner = card.inner
        trow = tk.Frame(inner, bg=TH.menu)
        trow.pack(fill="x")
        ic = tk.Canvas(trow, width=px(22), height=px(22), bg=TH.menu,
                       highlightthickness=0, bd=0)
        ic.pack(side="left")
        icon, col = {"info": ("check", TH.accent), "warn": ("warn", TH.warm),
                     "error": ("x", TH.hot)}.get(kind, ("check", TH.accent))
        if kind == "error":
            paint_round(ic, 0, 0, px(22), px(22), px(11), _over(TH.hot, 0.2, TH.menu))
        draw_icon(ic, icon, px(11), px(11), px(14), col)
        tk.Label(trow, text=title, bg=TH.menu, fg=TH.hi, font=F(13, True),
                 anchor="w").pack(side="left", padx=(px(8), 0))
        tk.Label(inner, text=message, bg=TH.menu, fg=TH.main, font=F(11), justify="left",
                 anchor="w", wraplength=px(width - 36)).pack(fill="x", pady=(px(10), px(14)))

        def close(e=None):
            self._cancel_toast()
            target = self._dialog if self._dialog is not None else (ov if not toast else card)
            try:
                target.destroy()
            except Exception:
                pass
            self._dialog = None

        foot = tk.Frame(inner, bg=TH.menu)
        foot.pack(fill="x")
        Btn(foot, "知道了", close, TH.menu, kind="primary", h=30, font_px=11.5,
            padx=16).pack(side="right")
        targets = (card, inner, trow, foot) if toast else (self._dialog, card, inner, trow, foot)
        for w in targets:
            w.bind("<Escape>", close)
            w.bind("<Return>", close)
        if toast:
            self._toast_timer = self.root.after(10000, close)
            try:
                self._toast_esc = self.root.bind("<Escape>", close, add="+")
            except Exception:
                self._toast_esc = None
        else:
            try:
                self._dialog.focus_force()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # 交互
    # -----------------------------------------------------------------------
    def _on_drop_files(self, paths):
        """窗口过程里被调用：只入队，界面更新留给主线程事件循环。"""
        self.q.put(("drop", paths))

    def _accept_drop(self, paths):
        if self.busy:
            self.set_status("正在处理中 · 结束后再拖入新文件", "warn")
            self.log("当前任务还在跑，先不接收拖入的文件。", "warn")
            return
        files = [Path(p) for p in paths]
        exts = {".apk", ".zip", ".apks", ".xapk"}
        pick = next((p for p in files if p.is_file() and p.suffix.lower() in exts), None)
        if pick is None:
            pick = next((p for p in files if p.is_file()), None)
        if pick is None:
            self.set_status("拖入的不是文件 · 请拖 .apk / .zip / .apks / .xapk", "warn")
            self.log("拖入的内容里没有可用文件（需要 .apk / .zip / .apks / .xapk）。", "warn")
            return
        self.var_input.set(str(pick))
        self.auto_output()
        self.clear_detection()
        self._update_header()
        self.log(f"已拖入：{pick}", "info")
        if len(files) > 1:
            self.log(f"一次拖入了 {len(files)} 项，只取第一个可用的文件。", "muted")
        self.set_status("已加载拖入的文件 · 可点「分析结构」或「开始拆分」", "info")

    def choose_input(self):
        p = filedialog.askopenfilename(
            title="选择待拆分的文件",
            filetypes=[("安装包 / 分发包", "*.apk *.zip *.apks *.xapk"),
                       ("APK", "*.apk"), ("所有文件", "*.*")],
        )
        if not p:
            return
        self.var_input.set(p)
        self.auto_output()
        self.clear_detection()
        self.log(f"已选择：{p}", "muted")

    def choose_output(self):
        p = filedialog.askdirectory(title="选择输出目录")
        if p:
            self.var_out.set(p)

    def auto_output(self):
        src = self.var_input.get().strip()
        if not src:
            return
        p = Path(src)
        self.var_out.set(str(p.parent / f"{sp._safe_stem(p.name)}_拆分结果"))

    def clear_detection(self):
        self._release_pkg()
        self.result = None
        self._det = None
        self.btn_open.set_enabled(False)
        self.btn_report.set_enabled(False)
        self.set_progress(None)
        self.render_overview()
        self.show_tab(0)

    def _release_pkg(self):
        if self._pkg:
            try:
                self._pkg.close()
            except Exception:
                pass
        self._pkg = None
        self._det = None
        self._key = None

    def _input_key(self, path: str) -> str:
        p = Path(path)
        try:
            return f"{p}|{p.stat().st_size}|{p.stat().st_mtime_ns}"
        except OSError:
            return str(p)

    def analyze(self):
        self._start(self._work_analyze)

    def start_split(self):
        self._start(self._work_split, cancellable=True)

    def request_cancel(self):
        """点了取消：只置位，真正的停止由后台线程在下一个分块处发现。"""
        if not (self.busy and self._cancellable):
            return
        self.cancel_evt.set()
        self.btn_cancel.set_enabled(False)
        self.set_status("正在取消…", "warn")
        self.log("已请求取消：最多再写 1 MB 就会停下，正在写的文件会被删掉。", "warn")

    def _start(self, target, cancellable=False):
        if self.busy:
            return
        src = self.var_input.get().strip()
        if not src or not Path(src).is_file():
            self.show_dialog("warn", "还没选文件", "请先在「待拆分文件」里选一个 .apk 或分发包。")
            return
        if not self.var_out.get().strip():
            self.auto_output()
        # tkinter 的变量/控件只能在主线程碰。后台线程一律只拿这份纯 Python 快照，
        # 否则会抛 "main thread is not in main loop"（甚至随机崩溃）。
        ctx = {
            "path": src,
            "outdir": self.var_out.get().strip(),
            "export_injected": bool(self.var_injected.get()),
            "export_payload": bool(self.var_payload.get()),
            "make_report": bool(self.var_report.get()),
            "cancel": self.cancel_evt.is_set,
        }
        self.cancel_evt.clear()
        self._cancellable = cancellable
        self.set_busy(True)
        self.log("─" * 46, "muted")
        threading.Thread(target=target, args=(ctx,), daemon=True).start()

    def set_busy(self, flag: bool):
        self.busy = flag
        en = not flag
        self.btn_analyze.set_enabled(en)
        self.btn_split.set_enabled(en)
        self.btn_auto.set_enabled(en)
        # 只有「拆分」能取消；分析阶段按钮保持禁用，免得点了没反应
        self.btn_cancel.set_enabled(flag and self._cancellable)
        if flag:
            self.set_progress(0.0)
            self.set_status("处理中…", "info")
        else:
            self.set_progress(None)

    # -----------------------------------------------------------------------
    # 后台线程（只往队列里丢消息，绝不碰控件）
    # -----------------------------------------------------------------------
    def _emit(self, msg: str, tag: str = "info"):
        self.q.put(("log", (msg, tag)))

    def _progress(self):
        state = {"last": -1.0}

        def cb(text: str, pct: float):
            # 大文件每读 1MB 会回调一次，节流一下免得刷屏
            if pct - state["last"] >= 0.01 or pct >= 1.0:
                state["last"] = pct
                self.q.put(("progress", (text, pct)))
        return cb

    def _work_analyze(self, ctx: dict):
        try:
            path = ctx["path"]
            self._release_pkg()
            self._emit("正在展开并读取中央目录…")
            pkg = sp.open_package(path, log=self._emit)
            det = sp.detect(pkg)
            self._pkg, self._det, self._key = pkg, det, self._input_key(path)
            self.q.put(("detect", det))
            for n in det.notes:
                self._emit(f"  · {n}", "muted")
            self.q.put(("done_analyze", None))
        except sp.SplitError as exc:
            # 可预期的失败（空间不足、包格式不对）不需要堆栈，直接给一句人话
            self.q.put(("error", (str(exc), "")))
        except Exception as exc:
            self.q.put(("error", (str(exc), traceback.format_exc())))

    def _work_split(self, ctx: dict):
        try:
            path = ctx["path"]
            key = self._input_key(path)
            if self._det is None or self._key != key:
                self._release_pkg()
                self._emit("正在展开并读取中央目录…")
                pkg = sp.open_package(path, log=self._emit)
                det = sp.detect(pkg)
                self._pkg, self._det, self._key = pkg, det, key
                self.q.put(("detect", det))
            pkg, det = self._pkg, self._det
            assert pkg is not None and det is not None

            self._emit(f"框架：{det.framework}　模式：{det.mode}", "ok")
            self._emit(f"内嵌原版：{det.origin_entry or '（无）'}")
            self._emit(f"内置模块：{len(det.module_entries)} 个")
            if not det.found:
                self._emit("没检测到集成注入结构，仍会生成一份诊断报告。", "warn")
            for n in det.notes:
                self._emit(f"  · {n}", "muted")

            result = sp.split(
                pkg, det, Path(ctx["outdir"]),
                export_injected=ctx["export_injected"],
                export_payload=ctx["export_payload"],
                make_report=ctx["make_report"],
                cancel=ctx["cancel"],
                log=self._emit,
                progress=self._progress(),
            )
            self.q.put(("done_split", result))
        except sp.SplitCancelled:
            self.q.put(("cancelled", None))
        except sp.SplitError as exc:
            self.q.put(("error", (str(exc), "")))
        except Exception as exc:
            self.q.put(("error", (str(exc), traceback.format_exc())))

    # -----------------------------------------------------------------------
    # 主线程消费队列
    # -----------------------------------------------------------------------
    def poll(self):
        try:
            for _ in range(300):
                kind, payload = self.q.get_nowait()
                self._handle(kind, payload)
        except queue.Empty:
            pass
        try:
            self.root.after(80, self.poll)
        except Exception:
            pass

    def _handle(self, kind, payload):
        if kind == "log":
            self.log(*payload)
        elif kind == "progress":
            text, pct = payload
            self.set_progress(pct)
            self.set_status(text, "info")
        elif kind == "drop":
            self._accept_drop(payload)
        elif kind == "detect":
            self._det = payload
            self.render_overview()
            if not self.busy or self._tab_idx == 0:
                self.show_tab(0)
        elif kind == "done_analyze":
            self.set_busy(False)
            self.set_status("分析完成 · 点「开始拆分」即可导出", "ok")
            self.log("分析完成 ✓ 已缓存展开结果，拆分时不会重复解压。", "ok")
            self.render_overview()
        elif kind == "cancelled":
            self.set_busy(False)
            self.set_status("已取消", "warn")
            self.log("已取消 · 未生成清单，输出目录可能不完整；"
                     "已完成的大文件会保留，正在写的那一个已删除。", "warn")
            self.show_tab(1)
        elif kind == "done_split":
            self.set_busy(False)
            self.result = payload
            self.btn_open.set_enabled(True)
            if payload.get("report_path"):
                self.btn_report.set_enabled(True)
            originals = [i for i in payload["outputs"] if i["role"] == "original"]
            modules = [i for i in payload["outputs"] if i["role"] == "module"]
            self.set_status(f"拆分完成 · 原版 {len(originals)} 个 / 模块 {len(modules)} 个", "ok")
            self.log(f"拆分完成 ✓ 输出目录：{payload['output_dir']}", "ok")
            for i in originals + modules:
                self.log(f"  [{i['role']}] {i['name']}　{sp._mb(i['size'])}　"
                         f"CRC {'✓' if i['crc_ok'] else '✗'}", "ok")
            sig = payload.get("signature")
            if sig:
                tag = {"match": "ok", "mismatch": "bad"}.get(sig["match"], "warn")
                txt = {"match": "一致 ✓", "mismatch": "不一致 ✗"}.get(sig["match"], "无法自动核对")
                self.log(f"  签名核对：{txt} · {sig['reason']}", tag)
            for w in payload["warnings"]:
                self.log(f"  ⚠ {w}", "warn")
            self.render_overview()
            self.show_tab(0)
            self.show_dialog(
                "info", "拆分完成",
                f"原版软件：{len(originals)} 个\n内置模块：{len(modules)} 个\n\n"
                f"输出目录：\n{payload['output_dir']}",
            )
        elif kind == "error":
            msg, tb = payload
            self.set_busy(False)
            self.set_status("出错了，详见日志", "bad")
            self.log(f"错误：{msg}", "bad")
            if tb.strip():
                self.log(tb.strip(), "muted")
            self.show_tab(1)
            self.show_dialog("error", "拆分失败", msg)

    def log(self, msg: str, tag: str = "info"):
        text = str(msg)
        self._log_lines.append((text, tag))
        self._insert_log(text, tag)

    def _insert_log(self, text: str, tag: str):
        self.txt.config(state="normal")
        self.txt.insert("end", text + "\n", tag)
        self.txt.see("end")
        self.txt.config(state="disabled")

    def _restore_log(self):
        self.txt.config(state="normal")
        for text, tag in self._log_lines:
            self.txt.insert("end", text + "\n", tag)
        self.txt.see("end")
        self.txt.config(state="disabled")

    # -----------------------------------------------------------------------
    def open_output(self):
        p = Path(self.var_out.get().strip())
        if not p.exists() and self.result:
            p = Path(self.result["output_dir"])
        if p.exists():
            os.startfile(str(p))  # noqa: Windows only
        else:
            self.show_dialog("info", "还没有输出", "先点「开始拆分」生成结果吧。")

    def open_report(self):
        if not self.result or not self.result.get("report_path"):
            self.show_dialog("info", "没有报告", "本次拆分没有生成 HTML 报告。")
            return
        p = Path(self.result["report_path"])
        if p.exists():
            os.startfile(str(p))
        else:
            self.show_dialog("warn", "找不到报告", str(p))

    def on_close(self):
        self._cancel_toast()
        self._release_pkg()  # 清理展开到临时目录的 APK
        self.root.destroy()


def main():
    # --check：只验证解释器 / tkinter / 引擎是否齐备，不弹窗口（排障用）
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        print(f"Python {sys.version.split()[0]} | tkinter {tk.TkVersion} "
              f"| SplitPatch engine v{sp.__version__}")
        print("Environment OK.")
        return
    root = tk.Tk()
    init_theme(root, resolve_initial_theme())
    initial = sys.argv[1] if len(sys.argv) > 1 else None
    App(root, initial)
    root.mainloop()


if __name__ == "__main__":
    main()
