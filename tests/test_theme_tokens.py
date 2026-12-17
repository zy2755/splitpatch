# -*- coding: utf-8 -*-
"""主题令牌回归：深/浅两套令牌结构一致、关键文字/语义色对比度达标、偏好可读写。

不创建 Tk 窗口，纯令牌计算；无 tkinter 的环境自动跳过。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "SplitPatch"))
try:
    import splitpatch_gui as g
except Exception:  # 无 tkinter（如部分 Linux CI）
    g = None


def _lum(h: str) -> float:
    r, gg, b = (c / 255.0 for c in g._rgb(h))
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(r) + 0.7152 * f(gg) + 0.0722 * f(b)


def _contrast(a: str, b: str) -> float:
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


@unittest.skipIf(g is None, "当前环境没有 tkinter / GUI 模块")
class ThemeTokenTests(unittest.TestCase):
    MODES = ("dark", "light")

    def test_modes_share_token_schema(self):
        for mode in self.MODES:
            t = g.theme_tokens(mode)
            self.assertEqual(t.mode, mode)
            for name in ("base", "left", "left_card", "titlebar", "card", "menu", "logbg",
                         "veil", "hi", "main", "mid", "sub", "label", "faint",
                         "accent", "accent_hi", "accent_press", "accent_soft", "on_accent",
                         "blue", "warm", "hot", "idle", "cool",
                         "close_hover", "close_fg", "knob_off", "select_fg", "ink",
                         "w04", "w06", "w08", "w10", "w12", "w16", "w20"):
                self.assertRegex(str(getattr(t, name)), r"^#[0-9a-f]{6}$", f"{mode}.{name}")

    def test_unknown_mode_falls_back_to_dark(self):
        self.assertEqual(g.theme_tokens("nope").mode, "dark")
        self.assertEqual(g.theme_tokens("").base, g.theme_tokens("dark").base)

    def test_dark_and_light_are_distinct(self):
        d, l = g.theme_tokens("dark"), g.theme_tokens("light")
        for name in ("base", "left", "left_card", "card", "menu", "logbg", "hi", "main",
                     "accent", "blue", "warm", "hot", "w08", "w20"):
            self.assertNotEqual(getattr(d, name), getattr(l, name), name)
        self.assertGreater(_lum(l.base), 0.5)  # 浅色底：亮
        self.assertLess(_lum(d.base), 0.2)     # 深色底：暗

    def test_text_contrast_both_themes(self):
        for mode in self.MODES:
            t = g.theme_tokens(mode)
            for surface in (t.base, t.card, t.menu):
                self.assertGreaterEqual(_contrast(t.hi, surface), 10.0, f"{mode} hi/{surface}")
                self.assertGreaterEqual(_contrast(t.main, surface), 8.0, f"{mode} main/{surface}")
                self.assertGreaterEqual(_contrast(t.mid, surface), 6.0, f"{mode} mid/{surface}")
            self.assertGreaterEqual(_contrast(t.sub, t.base), 4.4, f"{mode} sub/base")
            self.assertGreaterEqual(_contrast(t.label, t.base), 3.7, f"{mode} label/base")
            self.assertGreaterEqual(_contrast(t.main, t.logbg), 6.5, f"{mode} main/logbg")

    def test_semantic_colors_readable(self):
        for mode in self.MODES:
            t = g.theme_tokens(mode)
            for name in ("accent", "blue", "warm", "hot"):
                self.assertGreaterEqual(_contrast(getattr(t, name), t.base), 4.2,
                                        f"{mode} {name}/base")
                self.assertGreaterEqual(_contrast(getattr(t, name), t.menu), 4.5,
                                        f"{mode} {name}/menu")
            self.assertGreaterEqual(_contrast(t.idle, t.base), 4.0, f"{mode} idle/base")
            self.assertGreaterEqual(_contrast(t.on_accent, t.accent), 4.5, f"{mode} on_accent")
            self.assertGreaterEqual(_contrast(t.on_accent, t.accent_hi), 4.3, f"{mode} accent_hi")
            self.assertGreaterEqual(_contrast(t.close_fg, t.close_hover), 3.0, f"{mode} close")

    def test_pref_roundtrip_and_env_override(self):
        old = os.environ.get("SPLITPATCH_UI_CONFIG")
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "ui.json"
            os.environ["SPLITPATCH_UI_CONFIG"] = str(cfg)
            try:
                if cfg.exists():
                    cfg.unlink()
                self.assertIsNone(g.load_theme_pref())
                g.save_theme_pref("light")
                self.assertEqual(g.load_theme_pref(), "light")
                self.assertEqual(g.resolve_initial_theme(), "light")
                g.save_theme_pref("dark")
                self.assertEqual(g.load_theme_pref(), "dark")
                # 非法值不覆盖已有偏好，读回仍为合法值
                g.save_theme_pref("neon")
                self.assertEqual(g.load_theme_pref(), "dark")
                cfg.write_text("not json", encoding="utf-8")
                self.assertIsNone(g.load_theme_pref())
            finally:
                if old is None:
                    os.environ.pop("SPLITPATCH_UI_CONFIG", None)
                else:
                    os.environ["SPLITPATCH_UI_CONFIG"] = old


if __name__ == "__main__":
    unittest.main()
