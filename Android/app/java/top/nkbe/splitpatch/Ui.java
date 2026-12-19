package top.nkbe.splitpatch;

import android.content.Context;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.graphics.drawable.ClipDrawable;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.LayerDrawable;
import android.graphics.drawable.RippleDrawable;
import android.util.TypedValue;
import android.view.Gravity;
import android.widget.Button;
import android.widget.TextView;

/**
 * SplitPatch Android 的轻量 Design Tokens + 控件工厂。
 *
 * 只依赖平台 API（minSdk 26），不引 AndroidX / Material Components。
 * 所有颜色、圆角、字阶都从这里出，浅色 / 深色两套色板由 {@link #setTheme(boolean)} 切换。
 */
final class Ui {

    static final int PRIMARY = 0;
    static final int TONAL = 1;
    static final int GHOST = 2;

    static final class Palette {
        int bg, bar, card, cardHigh, input, outline;
        int fg, muted, subtle;
        int primary, onPrimary, primarySoft, accentText;
        int track, tonal, tonalText;
        int warn, warnSoft, danger, dangerSoft;
        int ripple, barLine;
    }

    private static Palette dark() {
        Palette p = new Palette();
        p.bg = 0xFF14161B;
        p.bar = 0xFF171A20;
        p.card = 0xFF1D2027;
        p.cardHigh = 0xFF262B34;
        p.input = 0xFF15171C;
        p.outline = 0xFF2C313B;
        p.fg = 0xFFE7EAF1;
        p.muted = 0xFF9AA3B2;
        p.subtle = 0xFF8792A2;
        p.primary = 0xFF3AA98A;
        p.onPrimary = 0xFF0D1512;
        p.primarySoft = 0xFF193A32;
        p.accentText = 0xFF7EE0B8;
        p.track = 0xFF333A46;
        p.tonal = 0xFF2B3039;
        p.tonalText = 0xFFE7EAF1;
        p.warn = 0xFFF0B455;
        p.warnSoft = 0xFF3A3020;
        p.danger = 0xFFFF8A80;
        p.dangerSoft = 0xFF3A2223;
        p.ripple = 0x33FFFFFF;
        p.barLine = 0xFF2C313B;
        return p;
    }

    private static Palette light() {
        Palette p = new Palette();
        p.bg = 0xFFF4F7F2;
        p.bar = 0xFFFFFFFF;
        p.card = 0xFFFFFFFF;
        p.cardHigh = 0xFFE7EEEA;
        p.input = 0xFFF1F5F1;
        p.outline = 0xFFD3DDD5;
        p.fg = 0xFF17241D;
        p.muted = 0xFF4F6157;
        p.subtle = 0xFF5F7166;
        p.primary = 0xFF1E7A5F;
        p.onPrimary = 0xFFFFFFFF;
        p.primarySoft = 0xFFD9F0E4;
        p.accentText = 0xFF1A6550;
        p.track = 0xFFBECBC2;
        p.tonal = 0xFFE1EDE6;
        p.tonalText = 0xFF174436;
        p.warn = 0xFF855800;
        p.warnSoft = 0xFFFFF1D2;
        p.danger = 0xFFB3261E;
        p.dangerSoft = 0xFFFCE8E6;
        p.ripple = 0x22000000;
        p.barLine = 0xFFD3DDD5;
        return p;
    }

    private static final Palette DARK = dark();
    private static final Palette LIGHT = light();

    final Context context;
    final float density;
    Palette p;

    Ui(Context context, boolean lightTheme) {
        this.context = context;
        this.density = context.getResources().getDisplayMetrics().density;
        this.p = lightTheme ? LIGHT : DARK;
    }

    void setTheme(boolean lightTheme) {
        p = lightTheme ? LIGHT : DARK;
    }

    int dp(float value) {
        return (int) (value * density + 0.5f);
    }

    // ------------------------------------------------------------------
    // 基础 drawable
    // ------------------------------------------------------------------

    GradientDrawable round(int fill, float radiusDp) {
        GradientDrawable g = new GradientDrawable();
        g.setShape(GradientDrawable.RECTANGLE);
        g.setColor(fill);
        g.setCornerRadius(dp(radiusDp));
        return g;
    }

    GradientDrawable roundStroke(int fill, float radiusDp, int stroke, float strokeDp) {
        GradientDrawable g = round(fill, radiusDp);
        g.setStroke(Math.max(1, dp(strokeDp)), stroke);
        return g;
    }

    GradientDrawable dashed(int fill, float radiusDp, int stroke, float strokeDp,
                            float dashDp, float gapDp) {
        GradientDrawable g = round(fill, radiusDp);
        g.setStroke(Math.max(1, dp(strokeDp)), stroke, dp(dashDp), dp(gapDp));
        return g;
    }

    /**
     * 带圆角裁剪的涟漪背景。stroke 传 0 表示不画描边。
     * 用 mask 让涟漪也被圆角裁掉，而不是画成方块。
     */
    RippleDrawable ripple(int fill, float radiusDp, int stroke, float strokeDp, int rippleColor) {
        GradientDrawable content = stroke == 0
                ? round(fill, radiusDp)
                : roundStroke(fill, radiusDp, stroke, strokeDp);
        return new RippleDrawable(ColorStateList.valueOf(rippleColor), content,
                round(0xFFFFFFFF, radiusDp));
    }

    /** 虚线描边的可选卡片（选包入口）。 */
    RippleDrawable rippleDashed(int fill, float radiusDp, int stroke, float strokeDp,
                                float dashDp, float gapDp, int rippleColor) {
        GradientDrawable content = dashed(fill, radiusDp, stroke, strokeDp, dashDp, gapDp);
        return new RippleDrawable(ColorStateList.valueOf(rippleColor), content,
                round(0xFFFFFFFF, radiusDp));
    }

    /** 横向进度条：圆角轨道 + 品牌绿裁剪层。 */
    Drawable progressDrawable() {
        GradientDrawable bg = round(p.track, 4);
        GradientDrawable fg = round(p.primary, 4);
        ClipDrawable clip = new ClipDrawable(fg, Gravity.START, ClipDrawable.HORIZONTAL);
        LayerDrawable layers = new LayerDrawable(new Drawable[]{bg, clip});
        layers.setId(0, android.R.id.background);
        layers.setId(1, android.R.id.progress);
        return layers;
    }

    ColorStateList switchThumbTint() {
        return new ColorStateList(
                new int[][]{{android.R.attr.state_checked}, new int[]{}},
                new int[]{0xFFFFFFFF, 0xFFC9CFDA});
    }

    ColorStateList switchTrackTint() {
        return new ColorStateList(
                new int[][]{{android.R.attr.state_checked}, new int[]{}},
                new int[]{p.primary, p.track});
    }

    // ------------------------------------------------------------------
    // 控件
    // ------------------------------------------------------------------

    TextView text(String value, float sp, int color, boolean bold) {
        TextView t = new TextView(context);
        t.setText(value);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp);
        t.setTextColor(color);
        t.setTypeface(bold ? Typeface.DEFAULT_BOLD : Typeface.DEFAULT);
        return t;
    }

    /**
     * 50dp 高的胶囊按钮（PRIMARY 实心品牌色 / TONAL 次级 / GHOST 透明）。
     * disabled 时只降透明度，不自带点击反馈。
     */
    Button button(String label, int style, boolean enabled) {
        Button b = new Button(context);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setGravity(Gravity.CENTER);
        b.setIncludeFontPadding(false);
        b.setMinHeight(dp(50));
        b.setMinimumHeight(dp(50));
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(16), dp(12), dp(16), dp(12));
        b.setStateListAnimator(null);
        b.setAlpha(enabled ? 1f : 0.38f);
        b.setEnabled(enabled);

        if (style == PRIMARY) {
            b.setTextColor(p.onPrimary);
            b.setBackground(ripple(p.primary, 26, 0, 0, 0x40FFFFFF));
        } else if (style == TONAL) {
            b.setTextColor(p.tonalText);
            b.setBackground(ripple(p.tonal, 26, p.outline, 1, p.ripple));
        } else {
            b.setTextColor(p.primary);
            b.setBackground(ripple(0, 26, 0, 0, p.ripple));
        }
        return b;
    }
}
