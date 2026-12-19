package top.nkbe.splitpatch;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.DocumentsContract;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;
import android.widget.Toast;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;

/**
 * SplitPatch Android 版界面（方案 B：Material 3 风格单页 + 底部固定操作条）。
 *
 * 全部 UI 用代码构建（不引布局 XML / 不引 AndroidX），配色在 Ui.java。
 * 流程：SAF 选文件 → 复制到私有缓存（ZIP 需要随机访问）→ 后台线程拆分
 *      → 结果写入 下载/SplitPatch/（Android 10+ 用 MediaStore，无需任何权限）
 *      → 结果卡片可点击单分享，也有「分享全部结果」按钮。
 *
 * 页面状态：EMPTY / READING / READY / RUNNING / CANCELLING / DONE / ERROR / CANCELLED。
 * 底部操作条永远固定，不随内容滚动；运行日志默认折叠，展开后独立滚动。
 *
 * 零权限：不选 READ/WRITE_EXTERNAL_STORAGE，安装时不会弹权限框。
 */
public class MainActivity extends Activity {

    private static final int REQ_PICK = 1001;

    private static final int S_EMPTY = 0;
    private static final int S_READING = 1;
    private static final int S_READY = 2;
    private static final int S_RUNNING = 3;
    private static final int S_CANCELLING = 4;
    private static final int S_DONE = 5;
    private static final int S_ERROR = 6;
    private static final int S_CANCELLED = 7;

    private static final String PREFS = "splitpatch_ui";
    private static final String PREF_LIGHT = "light";

    // ---- 引擎状态 -------------------------------------------------------
    private final java.util.concurrent.atomic.AtomicBoolean cancelFlag =
            new java.util.concurrent.atomic.AtomicBoolean(false);   // 跨线程的取消信号
    private final StringBuilder logBuf = new StringBuilder();

    private volatile File workFile;     // 后台线程写、主线程读，必须 volatile
    private volatile String sourceLabel;  // 用户选中的原始文件名（缓存里叫 input.apk）
    private volatile boolean busy = false;
    private volatile long fileSize = -1;
    private final ArrayList<Uri> exportedUris = new ArrayList<Uri>();
    private final ArrayList<ResultItem> resultItems = new ArrayList<ResultItem>();

    // ---- UI 状态（仅在主线程读写） --------------------------------------
    private int state = S_EMPTY;
    private int step = 0;                 // 步骤条当前步：0 选包 / 1 拆分 / 2 结果
    private int progressValue = 0;
    private String progressText = "就绪";
    private String errorTitle = "拆分失败";
    private String errorMessage = "";
    private String doneText = "";
    private boolean logExpanded = false;
    private boolean optInjected = false;
    private boolean optManifest = true;
    private boolean optReport = false;
    private boolean lightTheme = false;
    private int logLineCount = 0;

    // ---- 视图 -----------------------------------------------------------
    private Ui ui;
    private LinearLayout root;
    private LinearLayout stepperSlot;
    private LinearLayout content;
    private LinearLayout fileSlot;
    private LinearLayout optionsSlot;
    private LinearLayout progressSlot;
    private LinearLayout resultsSlot;
    private LinearLayout logSlot;
    private LinearLayout bottomInner;
    private ScrollView scroller;
    private ScrollView logScroll;
    private TextView tvLog;
    private TextView tvLogHint;
    private LinearLayout logHead;
    private TextView tvProgressTitle;
    private TextView tvProgressPct;
    private ProgressBar progressBar;
    private TextView themeToggle;
    private Switch swInjected, swManifest, swReport;

    /** 一条结果（原版 / 模块 / 注入组件 / 附加文件）。 */
    private static final class ResultItem {
        String role;
        String name;
        String sha;
        String sub;
        long size;
        boolean crcOk;
        boolean hasCrc;
        int entries = -1;
        Uri uri;
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        SplitCore.tempBase = getCacheDir();   // Android 上 java.io.tmpdir 未必可写
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        lightTheme = prefs.getBoolean(PREF_LIGHT, false);
        ui = new Ui(this, lightTheme);
        applySystemBars();
        buildUi();
        renderState();
        cleanCache();   // 上次被杀 / 崩溃留下的输入副本，别让它常驻
        log("就绪。点「选择安装包」，挑一个修补后的 .apk 或装着它的 .zip。");
        log("仅对你有权处理的安装包使用 · 纯本地静态解包，不联网。");
        if (savedInstanceState == null) handleIncomingIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIncomingIntent(intent);
    }

    // ------------------------------------------------------------------
    // 主题 / 系统栏
    // ------------------------------------------------------------------
    private void applySystemBars() {
        getWindow().setStatusBarColor(ui.p.bg);
        getWindow().setNavigationBarColor(ui.p.bg);
        int flags = 0;
        if (lightTheme) {
            flags = View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        }
        getWindow().getDecorView().setSystemUiVisibility(flags);
    }

    private void toggleTheme() {
        if (isBusyState() || busy) return;
        lightTheme = !lightTheme;
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(PREF_LIGHT, lightTheme).apply();
        ui.setTheme(lightTheme);
        applySystemBars();
        buildUi();
        renderState();
        scroller.post(new Runnable() {
            public void run() { scroller.scrollTo(0, 0); }
        });
    }

    private boolean isBusyState() {
        return state == S_READING || state == S_RUNNING || state == S_CANCELLING;
    }

    // ------------------------------------------------------------------
    // 界面搭建
    // ------------------------------------------------------------------
    private void buildUi() {
        root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(ui.p.bg);
        root.setFitsSystemWindows(true);   // 内容别顶进状态栏

        LinearLayout top = new LinearLayout(this);
        top.setOrientation(LinearLayout.VERTICAL);
        top.setPadding(ui.dp(16), ui.dp(8), ui.dp(16), 0);

        // 标题行：品牌 + 主题切换
        LinearLayout brandRow = new LinearLayout(this);
        brandRow.setOrientation(LinearLayout.HORIZONTAL);
        brandRow.setGravity(Gravity.CENTER_VERTICAL);
        TextView leaf = ui.text("🌿", 15, ui.p.accentText, false);
        leaf.setGravity(Gravity.CENTER);
        leaf.setIncludeFontPadding(false);
        leaf.setBackground(ui.round(ui.p.primarySoft, 10));
        brandRow.addView(leaf, new LinearLayout.LayoutParams(ui.dp(32), ui.dp(32)));
        TextView title = ui.text("SplitPatch", 20, ui.p.fg, true);
        LinearLayout.LayoutParams titleLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        titleLp.leftMargin = ui.dp(9);
        brandRow.addView(title, titleLp);
        View brandGap = new View(this);
        brandRow.addView(brandGap, new LinearLayout.LayoutParams(0, 1, 1f));
        themeToggle = ui.button("☾", Ui.GHOST, true);
        themeToggle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f);
        themeToggle.setPadding(0, 0, 0, 0);
        themeToggle.setMinHeight(0);
        themeToggle.setMinimumHeight(0);
        brandRow.addView(themeToggle, new LinearLayout.LayoutParams(ui.dp(42), ui.dp(42)));
        themeToggle.setOnClickListener(new View.OnClickListener() {
            public void onClick(View v) { toggleTheme(); }
        });
        top.addView(brandRow, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        TextView subtitle = ui.text("把 LSPatch / NPatch 集成模式打包的软件，拆成「原版软件」和「内置模块」",
                11.5f, ui.p.muted, false);
        subtitle.setLineSpacing(ui.dp(2), 1f);
        LinearLayout.LayoutParams subLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        subLp.topMargin = ui.dp(8);
        top.addView(subtitle, subLp);

        stepperSlot = new LinearLayout(this);
        stepperSlot.setOrientation(LinearLayout.VERTICAL);
        LinearLayout.LayoutParams stepLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        stepLp.topMargin = ui.dp(12);
        stepLp.bottomMargin = ui.dp(8);
        top.addView(stepperSlot, stepLp);
        root.addView(top, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        // 可滚动内容区
        scroller = new ScrollView(this);
        scroller.setFillViewport(true);
        scroller.setClipToPadding(false);
        root.addView(scroller, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(ui.dp(16), ui.dp(6), ui.dp(16), ui.dp(24));
        scroller.addView(content, new ScrollView.LayoutParams(
                ScrollView.LayoutParams.MATCH_PARENT, ScrollView.LayoutParams.WRAP_CONTENT));

        fileSlot = newSlot();
        optionsSlot = newSlot();
        progressSlot = newSlot();
        resultsSlot = newSlot();
        logSlot = newSlot();
        content.addView(fileSlot, wide(0, 10));
        content.addView(optionsSlot, wide(0, 10));
        content.addView(progressSlot, wide(0, 10));
        content.addView(resultsSlot, wide(0, 0));
        content.addView(logSlot, wide(0, 0));

        TextView foot = ui.text("还原包是修补器内嵌的原始字节，签名状态以「签名核对」结果为准；"
                + "若已装签名不同的修补版，需先卸载再安装。", 10.5f, ui.p.subtle, false);
        foot.setLineSpacing(ui.dp(2), 1f);
        content.addView(foot, wide(12, 0));

        buildOptionsUi();

        // 固定底部操作条
        LinearLayout bottomBar = new LinearLayout(this);
        bottomBar.setOrientation(LinearLayout.VERTICAL);
        bottomBar.setBackgroundColor(ui.p.bar);
        bottomBar.setElevation(ui.dp(8));
        View divider = new View(this);
        divider.setBackgroundColor(ui.p.barLine);
        bottomBar.addView(divider, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, Math.max(1, ui.dp(1))));
        bottomInner = new LinearLayout(this);
        bottomInner.setOrientation(LinearLayout.VERTICAL);
        bottomInner.setPadding(ui.dp(16), ui.dp(10), ui.dp(16), ui.dp(12));
        bottomBar.addView(bottomInner, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        root.addView(bottomBar, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        setContentView(root);
    }

    private LinearLayout newSlot() {
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.VERTICAL);
        return l;
    }

    private LinearLayout.LayoutParams wide(int top, int bottom) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = ui.dp(top);
        lp.bottomMargin = ui.dp(bottom);
        return lp;
    }

    private void buildOptionsUi() {
        optionsSlot.removeAllViews();
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(ui.roundStroke(ui.p.card, 16, ui.p.outline, 1));
        card.setPadding(ui.dp(12), ui.dp(12), ui.dp(12), ui.dp(6));

        TextView label = ui.text("导出选项", 10, ui.p.muted, true);
        label.setLetterSpacing(0.08f);
        card.addView(label, wide(0, 4));

        swInjected = optionRow(card, "一并导出注入组件",
                "loader / so / config · 仅重新集成或研究补丁时需要", optInjected, 0);
        optionDivider(card);
        swManifest = optionRow(card, "同时导出 manifest.json 清单",
                "记录来源、大小、SHA-256 与 CRC 校验，便于核对", optManifest, 1);
        optionDivider(card);
        swReport = optionRow(card, "同时导出 HTML 拆分报告",
                "结构、校验值、签名一页看完，可离线打开", optReport, 2);
        optionsSlot.addView(card);
    }

    private Switch optionRow(LinearLayout parent, String title, String hint,
                             boolean checked, final int which) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setMinimumHeight(ui.dp(52));
        row.setPadding(ui.dp(4), ui.dp(8), ui.dp(2), ui.dp(8));
        row.setBackground(ui.ripple(ui.p.card, 10, 0, 0, ui.p.ripple));
        row.setClickable(true);
        // 实际可访问控件是里面的 Switch，整行只负责扩大触控区
        row.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);

        LinearLayout texts = new LinearLayout(this);
        texts.setOrientation(LinearLayout.VERTICAL);
        TextView tv = ui.text(title, 12, ui.p.fg, true);
        texts.addView(tv, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        TextView th = ui.text(hint, 10.5f, ui.p.muted, false);
        th.setLineSpacing(ui.dp(1), 1f);
        LinearLayout.LayoutParams hl = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        hl.topMargin = ui.dp(2);
        texts.addView(th, hl);
        row.addView(texts, new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f));

        final Switch sw = new Switch(this);
        sw.setShowText(false);
        sw.setChecked(checked);
        sw.setThumbTintList(ui.switchThumbTint());
        sw.setTrackTintList(ui.switchTrackTint());
        sw.setContentDescription(title + "。" + hint);
        LinearLayout.LayoutParams slp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        slp.leftMargin = ui.dp(8);
        row.addView(sw, slp);
        sw.setOnCheckedChangeListener((buttonView, isChecked) -> {
            if (which == 0) optInjected = isChecked;
            else if (which == 1) optManifest = isChecked;
            else optReport = isChecked;
        });
        row.setOnClickListener(v -> sw.toggle());
        parent.addView(row, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        return sw;
    }

    private void optionDivider(LinearLayout parent) {
        View divider = new View(this);
        divider.setBackgroundColor(ui.p.outline);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, Math.max(1, ui.dp(1)));
        lp.leftMargin = ui.dp(4);
        lp.rightMargin = ui.dp(4);
        parent.addView(divider, lp);
    }

    // ------------------------------------------------------------------
    // 状态渲染（只在主线程调用）
    // ------------------------------------------------------------------
    private void renderState() {
        if (root == null) return;
        if (themeToggle != null) {
            themeToggle.setText(lightTheme ? "☀" : "☾");
            themeToggle.setContentDescription(lightTheme ? "切换到深色主题" : "切换到浅色主题");
            boolean on = !isBusyState() && !busy;
            themeToggle.setEnabled(on);
            themeToggle.setAlpha(on ? 1f : 0.38f);
        }
        renderStepper();
        renderFileSlot();
        updateOptionsState();
        renderProgressSlot();
        renderResults();
        renderLogSection();
        renderBottomBar();
    }

    private void renderStepper() {
        stepperSlot.removeAllViews();
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        final String[] labels = {"选包", "拆分", "结果"};
        int active = Math.max(0, Math.min(2, step));
        for (int i = 0; i < labels.length; i++) {
            boolean done = i < active;
            boolean here = i == active;
            LinearLayout item = new LinearLayout(this);
            item.setOrientation(LinearLayout.HORIZONTAL);
            item.setGravity(Gravity.CENTER_VERTICAL);

            TextView dot = ui.text(done ? "✓" : String.valueOf(i + 1), 10,
                    here ? ui.p.onPrimary : done ? ui.p.accentText : ui.p.muted, true);
            dot.setGravity(Gravity.CENTER);
            dot.setIncludeFontPadding(false);
            if (done) {
                dot.setBackground(ui.round(ui.p.primarySoft, 11));
            } else if (here) {
                dot.setBackground(ui.round(ui.p.primary, 11));
            } else {
                dot.setBackground(ui.roundStroke(ui.p.bg, 11, ui.p.outline, 1));
            }
            item.addView(dot, new LinearLayout.LayoutParams(ui.dp(22), ui.dp(22)));

            TextView lab = ui.text(labels[i], 10.5f,
                    here ? ui.p.fg : done ? ui.p.accentText : ui.p.muted, here);
            LinearLayout.LayoutParams labLp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            labLp.leftMargin = ui.dp(6);
            item.addView(lab, labLp);
            row.addView(item);
            if (i < labels.length - 1) {
                View line = new View(this);
                line.setBackgroundColor(i < active ? ui.p.primary : ui.p.outline);
                LinearLayout.LayoutParams ll = new LinearLayout.LayoutParams(
                        0, Math.max(1, ui.dp(1.5f)), 1f);
                ll.leftMargin = ui.dp(8);
                ll.rightMargin = ui.dp(8);
                row.addView(line, ll);
            }
        }
        stepperSlot.addView(row);
        stepperSlot.setContentDescription("步骤 " + (active + 1) + " / 3：" + labels[active]);
    }

    private void updateOptionsState() {
        boolean visible = state == S_EMPTY || state == S_READY;
        optionsSlot.setVisibility(visible ? View.VISIBLE : View.GONE);
        setSwitchEnabled(swInjected, visible);
        setSwitchEnabled(swManifest, visible);
        setSwitchEnabled(swReport, visible);
    }

    private void setSwitchEnabled(Switch sw, boolean on) {
        if (sw == null) return;
        sw.setEnabled(on);
        sw.setAlpha(on ? 1f : 0.4f);
    }

    private void renderFileSlot() {
        fileSlot.removeAllViews();
        if (state == S_DONE || state == S_ERROR || state == S_CANCELLED) {
            fileSlot.setVisibility(View.GONE);
            return;
        }
        boolean selected = sourceLabel != null && (state == S_READING || workFile != null);
        if (!selected) {
            if (state == S_EMPTY) {
                fileSlot.setVisibility(View.VISIBLE);
                fileSlot.addView(buildDropCard());
            } else {
                fileSlot.setVisibility(View.GONE);
            }
            return;
        }
        fileSlot.setVisibility(View.VISIBLE);
        fileSlot.addView(buildSelectedCard());
    }

    private LinearLayout buildDropCard() {
        LinearLayout drop = new LinearLayout(this);
        drop.setOrientation(LinearLayout.VERTICAL);
        drop.setGravity(Gravity.CENTER_HORIZONTAL);
        drop.setPadding(ui.dp(14), ui.dp(18), ui.dp(14), ui.dp(16));
        drop.setBackground(ui.rippleDashed(ui.p.card, 18, ui.p.primary, 1.5f, 5, 4,
                ui.p.ripple));
        drop.setClickable(true);
        drop.setFocusable(true);
        drop.setOnClickListener(v -> pickFile());
        drop.setContentDescription("选择安装包或分发包，支持 APK、ZIP、APKS、XAPK");

        TextView up = ui.text("⇪", 19, ui.p.accentText, true);
        up.setGravity(Gravity.CENTER);
        up.setIncludeFontPadding(false);
        up.setBackground(ui.round(ui.p.primarySoft, 20));
        drop.addView(up, new LinearLayout.LayoutParams(ui.dp(40), ui.dp(40)));

        TextView title = ui.text("点此选择安装包 / 分发包", 13, ui.p.fg, true);
        LinearLayout.LayoutParams tlp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        tlp.topMargin = ui.dp(10);
        drop.addView(title, tlp);

        TextView hint = ui.text("支持 .apk · .zip · .apks · .xapk\n"
                + "也可从文件管理器或其他应用「用 SplitPatch 打开」直达", 10.5f, ui.p.muted, false);
        hint.setGravity(Gravity.CENTER);
        hint.setLineSpacing(ui.dp(2), 1f);
        LinearLayout.LayoutParams hlp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        hlp.topMargin = ui.dp(5);
        drop.addView(hint, hlp);
        return drop;
    }

    private LinearLayout buildSelectedCard() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.HORIZONTAL);
        card.setGravity(Gravity.CENTER_VERTICAL);
        card.setPadding(ui.dp(12), ui.dp(12), ui.dp(12), ui.dp(12));
        card.setBackground(ui.roundStroke(ui.p.card, 16, ui.p.outline, 1));

        TextView badge = ui.text(shortKind(sourceLabel), 9.5f, ui.p.accentText, true);
        badge.setGravity(Gravity.CENTER);
        badge.setIncludeFontPadding(false);
        badge.setBackground(ui.round(ui.p.primarySoft, 10));
        card.addView(badge, new LinearLayout.LayoutParams(ui.dp(34), ui.dp(34)));

        LinearLayout info = new LinearLayout(this);
        info.setOrientation(LinearLayout.VERTICAL);
        TextView name = ui.text(sourceLabel == null ? "安装包" : sourceLabel,
                12, ui.p.fg, true);
        name.setSingleLine(true);
        name.setEllipsize(TextUtils.TruncateAt.MIDDLE);
        info.addView(name, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        String sub = state == S_READING ? "正在读取到应用缓存…"
                : SplitCore.humanBytes(Math.max(0, fileSize)) + " · 已就绪";
        TextView subTv = ui.text(sub, 10.5f, ui.p.muted, false);
        LinearLayout.LayoutParams slp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        slp.topMargin = ui.dp(2);
        info.addView(subTv, slp);
        LinearLayout.LayoutParams ilp = new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        ilp.leftMargin = ui.dp(10);
        card.addView(info, ilp);

        if (state == S_READY) {
            Button change = ui.button("更换", Ui.GHOST, true);
            change.setMinHeight(ui.dp(40));
            change.setMinimumHeight(ui.dp(40));
            change.setPadding(ui.dp(10), ui.dp(8), ui.dp(10), ui.dp(8));
            change.setOnClickListener(v -> pickFile());
            LinearLayout.LayoutParams clp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            clp.leftMargin = ui.dp(6);
            card.addView(change, clp);
        }
        return card;
    }

    private String shortKind(String name) {
        if (name != null) {
            int dot = name.lastIndexOf('.');
            if (dot >= 0 && dot < name.length() - 1) {
                String ext = name.substring(dot + 1).toUpperCase();
                if (ext.length() > 4) ext = ext.substring(0, 4);
                return ext;
            }
        }
        return "PKG";
    }

    private void renderProgressSlot() {
        progressSlot.removeAllViews();
        tvProgressTitle = null;
        tvProgressPct = null;
        progressBar = null;
        if (state == S_EMPTY || state == S_READY) {
            progressSlot.setVisibility(View.GONE);
            return;
        }
        progressSlot.setVisibility(View.VISIBLE);

        if (state == S_DONE) {
            LinearLayout box = new LinearLayout(this);
            box.setOrientation(LinearLayout.VERTICAL);
            box.setPadding(ui.dp(14), ui.dp(12), ui.dp(14), ui.dp(12));
            box.setBackground(ui.roundStroke(ui.p.primarySoft, 14, ui.p.primary, 1));
            TextView banner = ui.text("✓ " + doneText, 12, ui.p.accentText, true);
            banner.setLineSpacing(ui.dp(2), 1f);
            box.addView(banner);
            if (Build.VERSION.SDK_INT >= 29) {
                TextView open = ui.text("打开下载目录  ›", 11, ui.p.accentText, true);
                open.setPadding(0, ui.dp(8), 0, 0);
                open.setClickable(true);
                open.setFocusable(true);
                open.setBackground(ui.ripple(0, 8, 0, 0, ui.p.ripple));
                open.setContentDescription("打开下载目录");
                open.setOnClickListener(v -> openDownloadFolder());
                box.addView(open);
            }
            progressSlot.addView(box);
            return;
        }

        if (state == S_ERROR) {
            LinearLayout card = new LinearLayout(this);
            card.setOrientation(LinearLayout.VERTICAL);
            card.setPadding(ui.dp(14), ui.dp(12), ui.dp(14), ui.dp(12));
            card.setBackground(ui.roundStroke(ui.p.dangerSoft, 14, ui.p.danger, 1));
            card.addView(ui.text(errorTitle, 13, ui.p.danger, true));
            TextView msg = ui.text(errorMessage == null || errorMessage.isEmpty()
                    ? "发生了未知错误。" : errorMessage, 11.5f, ui.p.fg, false);
            msg.setLineSpacing(ui.dp(2), 1f);
            LinearLayout.LayoutParams mlp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            mlp.topMargin = ui.dp(6);
            card.addView(msg, mlp);
            TextView tip = ui.text("详细原因已展开在下方运行日志。", 10, ui.p.muted, false);
            LinearLayout.LayoutParams tlp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            tlp.topMargin = ui.dp(8);
            card.addView(tip, tlp);
            progressSlot.addView(card);
            return;
        }

        if (state == S_CANCELLED) {
            LinearLayout card = new LinearLayout(this);
            card.setOrientation(LinearLayout.VERTICAL);
            card.setPadding(ui.dp(14), ui.dp(12), ui.dp(14), ui.dp(12));
            card.setBackground(ui.roundStroke(ui.p.warnSoft, 14, ui.p.warn, 1));
            card.addView(ui.text("已取消", 13, ui.p.warn, true));
            TextView msg = ui.text("未生成清单，正在写的那个文件已删除。可以重新选择安装包再试。",
                    11.5f, ui.p.fg, false);
            msg.setLineSpacing(ui.dp(2), 1f);
            LinearLayout.LayoutParams mlp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            mlp.topMargin = ui.dp(6);
            card.addView(msg, mlp);
            progressSlot.addView(card);
            return;
        }

        // S_READING / S_RUNNING / S_CANCELLING：进度卡片
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setPadding(ui.dp(14), ui.dp(14), ui.dp(14), ui.dp(12));
        card.setBackground(ui.roundStroke(ui.p.card, 16, ui.p.outline, 1));

        LinearLayout top = new LinearLayout(this);
        top.setOrientation(LinearLayout.HORIZONTAL);
        top.setGravity(Gravity.CENTER_VERTICAL);
        tvProgressTitle = ui.text(progressText, 12, ui.p.fg, true);
        tvProgressTitle.setMaxLines(2);
        tvProgressTitle.setEllipsize(TextUtils.TruncateAt.END);
        top.addView(tvProgressTitle, new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        tvProgressPct = ui.text(progressValue + "%", 18, ui.p.accentText, true);
        LinearLayout.LayoutParams plp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        plp.leftMargin = ui.dp(10);
        top.addView(tvProgressPct, plp);
        card.addView(top, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        progressBar = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        progressBar.setIndeterminate(false);
        progressBar.setMax(100);
        progressBar.setProgress(progressValue);
        progressBar.setProgressDrawable(ui.progressDrawable());
        progressBar.setContentDescription("处理进度");
        LinearLayout.LayoutParams blp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, ui.dp(8));
        blp.topMargin = ui.dp(12);
        card.addView(progressBar, blp);

        String meta;
        if (state == S_READING) {
            meta = "读取完成后可选择导出选项";
        } else if (state == S_CANCELLING) {
            meta = "正在停止，当前写入的文件会被删除";
        } else {
            meta = "结果保存到 下载/SplitPatch/ · 请保持 App 在前台";
        }
        TextView mt = ui.text(meta, 10, ui.p.muted, false);
        mt.setLineSpacing(ui.dp(1), 1f);
        LinearLayout.LayoutParams mlp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        mlp.topMargin = ui.dp(10);
        card.addView(mt, mlp);
        progressSlot.addView(card);
    }

    private void updateProgressUi() {
        if (tvProgressTitle != null) tvProgressTitle.setText(progressText);
        if (tvProgressPct != null) tvProgressPct.setText(progressValue + "%");
        if (progressBar != null) progressBar.setProgress(progressValue);
    }

    private String resultDirLabel() {
        return Build.VERSION.SDK_INT >= 29 ? "下载/SplitPatch/" : "应用专属目录";
    }

    private void renderBottomBar() {
        bottomInner.removeAllViews();
        if (state == S_EMPTY) {
            addFullButton("选择安装包", Ui.PRIMARY, true, v -> pickFile());
            addBottomHint("纯本地静态解包 · 不联网 · 零权限");
        } else if (state == S_READING) {
            addFullButton("正在读取所选文件…", Ui.PRIMARY, false, null);
            addBottomHint("体积较大的安装包需要一点时间，请稍候");
        } else if (state == S_READY) {
            addFullButton("开始拆分", Ui.PRIMARY, true, v -> startSplit());
            addBottomHint("确认导出选项后开始 · 结果保存到 " + resultDirLabel());
        } else if (state == S_RUNNING) {
            Button cancel = ui.button("取消本次拆分", Ui.TONAL, true);
            cancel.setTextColor(ui.p.warn);
            cancel.setOnClickListener(v -> requestCancel());
            bottomInner.addView(cancel, new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
            addBottomHint("处理期间请保持 App 在前台");
        } else if (state == S_CANCELLING) {
            addFullButton("正在取消…", Ui.TONAL, false, null);
            addBottomHint("正在安全停止并清理临时文件");
        } else if (state == S_DONE) {
            LinearLayout row = new LinearLayout(this);
            row.setOrientation(LinearLayout.HORIZONTAL);
            if (!exportedUris.isEmpty()) {
                Button share = ui.button("分享全部结果", Ui.PRIMARY, true);
                share.setOnClickListener(v -> shareAll());
                row.addView(share, new LinearLayout.LayoutParams(0,
                        LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
                Button again = ui.button("再拆一个", Ui.TONAL, true);
                again.setOnClickListener(v -> pickFile());
                LinearLayout.LayoutParams alp = new LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
                alp.leftMargin = ui.dp(8);
                row.addView(again, alp);
            } else {
                Button again = ui.button("再拆一个", Ui.PRIMARY, true);
                again.setOnClickListener(v -> pickFile());
                row.addView(again, new LinearLayout.LayoutParams(0,
                        LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
            }
            bottomInner.addView(row, new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
            addBottomHint(exportedUris.isEmpty()
                    ? "当前系统不支持直接分享 · 文件在 " + resultDirLabel()
                    : "点任意结果卡片可单独分享 · 已保存到 " + resultDirLabel());
        } else if (state == S_ERROR) {
            addFullButton("重新选择安装包", Ui.PRIMARY, true, v -> pickFile());
            addBottomHint("详细原因见上方提示与运行日志");
        } else if (state == S_CANCELLED) {
            addFullButton("重新选择安装包", Ui.PRIMARY, true, v -> pickFile());
            addBottomHint("已取消，不会生成半成品清单");
        }
    }

    private void addFullButton(String label, int style, boolean enabled,
                               View.OnClickListener listener) {
        Button b = ui.button(label, style, enabled);
        if (listener != null) b.setOnClickListener(listener);
        bottomInner.addView(b, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
    }

    private void addBottomHint(String text) {
        TextView tv = ui.text(text, 10, ui.p.subtle, false);
        tv.setGravity(Gravity.CENTER);
        tv.setLineSpacing(ui.dp(1), 1f);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = ui.dp(7);
        bottomInner.addView(tv, lp);
    }

    private static String roleLabel(String role) {
        if ("original".equals(role)) return "原版软件";
        if ("module".equals(role)) return "内置模块";
        if ("injected".equals(role)) return "注入组件";
        return "附加文件";
    }

    private void renderResults() {
        resultsSlot.removeAllViews();
        if (resultItems.isEmpty()) {
            resultsSlot.setVisibility(View.GONE);
            return;
        }
        resultsSlot.setVisibility(View.VISIBLE);
        final String[] roles = {"original", "module", "injected", "extra"};
        final String[] titles = {"原版软件", "内置模块", "注入组件", "附加文件"};
        int groupIndex = 0;
        for (int g = 0; g < roles.length; g++) {
            int count = 0;
            for (ResultItem it : resultItems) {
                if (roles[g].equals(it.role)) count++;
            }
            if (count == 0) continue;

            TextView head = ui.text(titles[g] + " · " + count + " 项", 10, ui.p.muted, true);
            head.setLetterSpacing(0.06f);
            LinearLayout.LayoutParams hlp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            hlp.topMargin = ui.dp(groupIndex == 0 ? 0 : 10);
            hlp.bottomMargin = ui.dp(6);
            resultsSlot.addView(head, hlp);
            for (ResultItem it : resultItems) {
                if (!roles[g].equals(it.role)) continue;
                LinearLayout row = makeResultRow(it);
                LinearLayout.LayoutParams rlp = new LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
                rlp.bottomMargin = ui.dp(7);
                resultsSlot.addView(row, rlp);
            }
            groupIndex++;
        }
    }

    private LinearLayout makeResultRow(final ResultItem it) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setMinimumHeight(ui.dp(56));
        row.setPadding(ui.dp(10), ui.dp(9), ui.dp(10), ui.dp(9));
        row.setBackground(ui.ripple(ui.p.card, 14, ui.p.outline, 1, ui.p.ripple));

        TextView badge = ui.text(resultBadge(it), 9.5f, ui.p.accentText, true);
        badge.setGravity(Gravity.CENTER);
        badge.setIncludeFontPadding(false);
        badge.setBackground(ui.round(ui.p.primarySoft, 10));
        badge.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        row.addView(badge, new LinearLayout.LayoutParams(ui.dp(32), ui.dp(32)));

        LinearLayout info = new LinearLayout(this);
        info.setOrientation(LinearLayout.VERTICAL);
        TextView name = ui.text(it.name, 12, ui.p.fg, true);
        name.setSingleLine(true);
        name.setEllipsize(TextUtils.TruncateAt.MIDDLE);
        info.addView(name, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        TextView sub = ui.text(resultSubtitle(it), 10, ui.p.muted, false);
        sub.setSingleLine(true);
        sub.setEllipsize(TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams slp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        slp.topMargin = ui.dp(2);
        info.addView(sub, slp);
        LinearLayout.LayoutParams ilp = new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        ilp.leftMargin = ui.dp(9);
        row.addView(info, ilp);

        if (it.hasCrc) {
            TextView chip = ui.text(it.crcOk ? "✓ 校验通过" : "✗ 校验未通过", 8.5f,
                    it.crcOk ? ui.p.accentText : ui.p.danger, true);
            chip.setIncludeFontPadding(false);
            chip.setSingleLine(true);
            chip.setGravity(Gravity.CENTER);
            chip.setBackground(ui.round(it.crcOk ? ui.p.primarySoft : ui.p.dangerSoft, 6));
            chip.setPadding(ui.dp(6), ui.dp(3), ui.dp(6), ui.dp(3));
            chip.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
            LinearLayout.LayoutParams clp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            clp.leftMargin = ui.dp(6);
            row.addView(chip, clp);
        }
        if (it.uri != null) {
            final Uri uri = it.uri;
            row.setClickable(true);
            row.setFocusable(true);
            row.setOnClickListener(v -> shareOne(uri));
            TextView share = ui.text("↗", 14, ui.p.accentText, true);
            share.setGravity(Gravity.CENTER);
            share.setIncludeFontPadding(false);
            share.setBackground(ui.round(ui.p.cardHigh, 9));
            share.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
            LinearLayout.LayoutParams shlp = new LinearLayout.LayoutParams(ui.dp(30), ui.dp(30));
            shlp.leftMargin = ui.dp(6);
            row.addView(share, shlp);
        }

        StringBuilder cd = new StringBuilder();
        if (it.uri != null) cd.append("分享 ");
        cd.append(roleLabel(it.role)).append(" ").append(it.name)
                .append("，").append(SplitCore.humanBytes(Math.max(0, it.size)));
        if (it.hasCrc) cd.append(it.crcOk ? "，校验通过" : "，校验未通过");
        if (it.entries >= 0) cd.append("，").append(it.entries).append(" 条目");
        row.setContentDescription(cd.toString());
        return row;
    }

    private String resultBadge(ResultItem it) {
        String n = it.name == null ? "" : it.name.toLowerCase();
        if (n.endsWith(".apk")) return "APK";
        if (n.endsWith(".json")) return "{}";
        if (n.endsWith(".html") || n.endsWith(".htm")) return "</>";
        if (n.endsWith(".dex")) return "DEX";
        if (n.endsWith(".so")) return "SO";
        if (n.endsWith(".xml")) return "XML";
        if (n.endsWith(".txt") || n.endsWith(".md")) return "TXT";
        if ("extra".equals(it.role)) {
            return "附件";
        }
        return "APK";
    }

    private String resultSubtitle(ResultItem it) {
        if (it.sub != null && !it.sub.isEmpty()) return it.sub;
        StringBuilder sb = new StringBuilder(SplitCore.humanBytes(Math.max(0, it.size)));
        if (it.entries >= 0) sb.append(" · ").append(it.entries).append(" 条目");
        if (it.sha != null && !it.sha.isEmpty()) {
            sb.append(" · SHA-256 ")
                    .append(it.sha, 0, Math.min(16, it.sha.length()));
            if (it.sha.length() > 16) sb.append("…");
        }
        return sb.toString();
    }

    private void addResult(final ResultItem item) {
        runOnUiThread(new Runnable() {
            public void run() {
                if (isFinishing()) return;
                resultItems.add(item);
                renderResults();
            }
        });
    }

    private void recordOutFile(final SplitCore.OutFile f, final Uri uri) {
        final ResultItem it = new ResultItem();
        it.role = f.role;
        it.name = f.name;
        it.size = f.size;
        it.crcOk = f.crcOk;
        it.hasCrc = true;
        it.entries = f.entries;
        it.sha = f.sha256;
        it.uri = uri;
        addResult(it);
        log("  [" + roleLabel(f.role) + "] " + f.name + " "
                + SplitCore.humanBytes(Math.max(0, f.size)) + " CRC=" + (f.crcOk ? "OK" : "FAIL"));
    }

    private void recordExtra(String name, long size, Uri uri, String sub) {
        final ResultItem it = new ResultItem();
        it.role = "extra";
        it.name = name;
        it.size = size;
        it.hasCrc = false;
        it.sub = sub;
        it.uri = uri;
        addResult(it);
    }

    // ------------------------------------------------------------------
    // 日志折叠区（默认收起；展开后自己滚，不再拉动整页）
    // ------------------------------------------------------------------
    private String logHintText() {
        return logLineCount + " 条 · " + (logExpanded ? "点击收起" : "点击展开");
    }

    private void renderLogSection() {
        logSlot.removeAllViews();
        tvLog = null;
        tvLogHint = null;
        logHead = null;
        logScroll = null;

        LinearLayout head = new LinearLayout(this);
        head.setOrientation(LinearLayout.HORIZONTAL);
        head.setGravity(Gravity.CENTER_VERTICAL);
        head.setMinimumHeight(ui.dp(48));
        head.setPadding(ui.dp(12), ui.dp(10), ui.dp(12), ui.dp(10));
        head.setBackground(ui.ripple(ui.p.card, 14, ui.p.outline, 1, ui.p.ripple));
        head.setClickable(true);
        head.setFocusable(true);
        TextView arrow = ui.text(logExpanded ? "▾" : "▸", 12, ui.p.accentText, true);
        head.addView(arrow);
        TextView label = ui.text("运行日志", 12, ui.p.fg, true);
        LinearLayout.LayoutParams llp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        llp.leftMargin = ui.dp(6);
        head.addView(label, llp);
        View gap = new View(this);
        head.addView(gap, new LinearLayout.LayoutParams(0, 1, 1f));
        tvLogHint = ui.text(logHintText(), 10, ui.p.muted, false);
        head.addView(tvLogHint);
        logHead = head;
        setLogHeadDescription();
        head.setOnClickListener(v -> {
            logExpanded = !logExpanded;
            renderLogSection();
        });
        logSlot.addView(head, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        if (logExpanded) {
            logScroll = new ScrollView(this);
            logScroll.setFillViewport(false);
            logScroll.setBackground(ui.roundStroke(ui.p.input, 12, ui.p.outline, 1));
            logScroll.setPadding(ui.dp(10), ui.dp(8), ui.dp(10), ui.dp(8));
            tvLog = ui.text(logBuf.toString(), 10.5f, ui.p.muted, false);
            tvLog.setTypeface(Typeface.MONOSPACE);
            tvLog.setLineSpacing(ui.dp(2), 1f);
            tvLog.setTextIsSelectable(true);
            logScroll.addView(tvLog, new ScrollView.LayoutParams(
                    ScrollView.LayoutParams.MATCH_PARENT, ScrollView.LayoutParams.WRAP_CONTENT));
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, ui.dp(168));
            lp.topMargin = ui.dp(8);
            logSlot.addView(logScroll, lp);
            logScroll.post(new Runnable() {
                public void run() {
                    if (logScroll != null) logScroll.fullScroll(View.FOCUS_DOWN);
                }
            });
        }
    }

    private void log(final String msg) {
        if (isFinishing()) return;
        runOnUiThread(new Runnable() {
            public void run() {
                if (isFinishing()) return;
                logBuf.append(msg).append('\n');
                // 只保留最后 120 行，避免长时间运行把 TextView 撑爆
                String all = logBuf.toString();
                int lines = 0, cut = all.length();
                for (int i = all.length() - 1; i >= 0; i--) {
                    if (all.charAt(i) == '\n') {
                        lines++;
                        if (lines == 120) { cut = i + 1; break; }
                    }
                }
                if (cut < all.length()) {
                    logBuf.delete(0, cut);
                    all = logBuf.toString();
                }
                logLineCount = 0;
                for (int i = 0; i < all.length(); i++) {
                    if (all.charAt(i) == '\n') logLineCount++;
                }
                if (logLineCount == 0 && all.length() > 0) logLineCount = 1;
                if (tvLogHint != null) tvLogHint.setText(logHintText());
                setLogHeadDescription();

                if (logExpanded && tvLog != null && logScroll != null) {
                    boolean stick = !logScroll.canScrollVertically(1)
                            || logScroll.getScrollY() + logScroll.getHeight() >= tvLog.getHeight() - ui.dp(12);
                    tvLog.setText(all);
                    if (stick) {
                        logScroll.post(new Runnable() {
                            public void run() {
                                if (logScroll != null) logScroll.fullScroll(View.FOCUS_DOWN);
                            }
                        });
                    }
                }
            }
        });
    }

    private void setLogHeadDescription() {
        if (logHead != null) {
            logHead.setContentDescription((logExpanded ? "收起" : "展开") + "运行日志，共 "
                    + logLineCount + " 条");
        }
    }

    // ------------------------------------------------------------------
    // 从文件管理器 / 其他应用「打开 / 分享」直接带包进来
    // ------------------------------------------------------------------
    private void handleIncomingIntent(Intent intent) {
        if (intent == null) return;
        Uri uri = null;
        String action = intent.getAction();
        if (Intent.ACTION_VIEW.equals(action)) {
            uri = intent.getData();
        } else if (Intent.ACTION_SEND.equals(action)) {
            try {
                uri = (Uri) intent.getParcelableExtra(Intent.EXTRA_STREAM);
            } catch (Exception ignored) {
                uri = null;
            }
            if (uri == null && intent.getClipData() != null
                    && intent.getClipData().getItemCount() > 0) {
                uri = intent.getClipData().getItemAt(0).getUri();
            }
        }
        if (uri == null) return;
        if (busy || isBusyState()) {
            toast("正在处理中，完成后可重新打开文件");
            return;
        }
        try {
            int flags = intent.getFlags();
            if ((flags & Intent.FLAG_GRANT_READ_URI_PERMISSION) != 0
                    && (flags & Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION) != 0) {
                try {
                    getContentResolver().takePersistableUriPermission(
                            uri, Intent.FLAG_GRANT_READ_URI_PERMISSION);
                } catch (Exception ignored) {
                    // 临时授权也可以立即读，持久化失败不影响本次使用
                }
            }
            String name = queryName(uri);
            if (name == null || name.isEmpty()) name = uri.getLastPathSegment();
            if (name == null || name.isEmpty()) name = "input.apk";
            log("收到外部打开的安装包：" + name);
            beginRead(uri, name);
        } catch (Exception e) {
            toast("无法打开该文件：" + e.getMessage());
        }
    }

    // ------------------------------------------------------------------
    // 选文件 → 复制到私有缓存
    // ------------------------------------------------------------------
    private void pickFile() {
        if (busy || isBusyState()) return;
        Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        i.addCategory(Intent.CATEGORY_OPENABLE);
        i.setType("*/*");
        i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        try {
            startActivityForResult(i, REQ_PICK);
        } catch (Exception e) {
            toast("打不开文件选择器：" + e.getMessage());
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQ_PICK || resultCode != RESULT_OK || data == null) return;
        Uri uri = data.getData();
        if (uri == null) return;
        beginRead(uri, queryName(uri));
    }

    /** 统一的「开始读取」入口：内部文件选择器和外部「打开」Intent 共用。 */
    private void beginRead(final Uri uri, final String name) {
        if (busy || isBusyState()) return;
        sourceLabel = name;
        workFile = null;
        fileSize = -1;
        exportedUris.clear();
        resultItems.clear();
        cancelFlag.set(false);
        state = S_READING;
        step = 0;
        progressValue = 0;
        progressText = "正在读取到应用缓存…";
        errorTitle = "读取失败";
        errorMessage = "";
        doneText = "";
        renderState();
        scroller.post(new Runnable() {
            public void run() { scroller.scrollTo(0, 0); }
        });
        new Thread(new Runnable() {
            public void run() { copyInput(uri, name); }
        }).start();
    }

    /** 查询所选文件的字节数；拿不到返回 -1（部分 provider 不提供 SIZE）。 */
    private long querySize(Uri uri) {
        Cursor c = null;
        try {
            c = getContentResolver().query(uri, null, null, null, null);
            if (c != null && c.moveToFirst()) {
                int idx = c.getColumnIndex(OpenableColumns.SIZE);
                if (idx >= 0 && !c.isNull(idx)) return c.getLong(idx);
            }
        } catch (Exception ignored) {
        } finally {
            if (c != null) c.close();
        }
        return -1;
    }

    private String queryName(Uri uri) {
        Cursor c = null;
        try {
            c = getContentResolver().query(uri, null, null, null, null);
            if (c != null && c.moveToFirst()) {
                int idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (idx >= 0) {
                    String n = c.getString(idx);
                    if (n != null && !n.isEmpty()) return n;
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (c != null) c.close();
        }
        return "input.apk";
    }

    private void copyInput(final Uri uri, final String name) {
        InputStream in = null;
        OutputStream out = null;
        try {
            String ext = "";
            int dot = name.lastIndexOf('.');
            if (dot > 0) ext = name.substring(dot);
            final File dst = new File(getCacheDir(), "input" + ext.toLowerCase());
            cleanCache();   // 换文件前先清旧的，input.apk / input.zip 不会叠加
            workFile = null;   // 旧副本已删，清掉引用免得上一次的文件被误用
            // 复制前先看空间：247 MB 的包光复制就可能失败，别让用户等到一半才报错
            final long known = querySize(uri);
            final long usable = getCacheDir().getUsableSpace();
            if (known > 0 && usable > 0 && usable < known + 32L * 1048576) {
                final String msg = "所选文件约 " + SplitCore.humanBytes(known)
                        + "，缓存可用仅 " + SplitCore.humanBytes(usable)
                        + "。\n\n请清理空间后重试。";
                runOnUiThread(new Runnable() {
                    public void run() {
                        log("✗ 空间不足，已中止：" + SplitCore.humanBytes(known)
                                + " 的文件需要更多可用空间");
                        errorTitle = "可用空间不足";
                        errorMessage = msg;
                        progressValue = 0;
                        progressText = "空间不足，已中止";
                        workFile = null;
                        sourceLabel = null;
                        fileSize = -1;
                        state = S_ERROR;
                        step = 0;
                        logExpanded = true;
                        renderState();
                    }
                });
                return;
            }
            in = getContentResolver().openInputStream(uri);
            if (in == null) throw new IOException("无法读取所选文件");
            out = new FileOutputStream(dst);
            byte[] buf = new byte[1 << 16];
            long total = 0;
            int n;
            while ((n = in.read(buf)) > 0) {
                out.write(buf, 0, n);
                total += n;
                final long mb = total / 1048576;
                if (total % (16 * 1048576) < buf.length) {
                    int pct = known > 0
                            ? (int) Math.min(99, total * 100 / known)
                            : (int) Math.min(99, total / 8388608);
                    setStatus("正在读取所选文件… " + mb + " MB", pct);
                }
            }
            out.close(); out = null;
            in.close(); in = null;
            workFile = dst;
            sourceLabel = name;
            final long size = dst.length();
            fileSize = size;
            runOnUiThread(new Runnable() {
                public void run() {
                    if (isFinishing() || state != S_READING) return;
                    state = S_READY;
                    step = 1;
                    progressValue = 0;
                    progressText = "就绪 · 点「开始拆分」";
                    errorMessage = "";
                    renderState();
                    log("已读取 " + size + " 字节到应用缓存（ZIP 需要随机访问）");
                    if (size > 100L * 1048576) {
                        log("大文件：处理期间约需 " + (size * 3 / 1048576)
                                + " MB 空闲空间，请保持App在前台并耐心等待");
                    }
                }
            });
        } catch (final Exception e) {
            log("读取失败：" + e.getMessage());
            runOnUiThread(new Runnable() {
                public void run() {
                    if (isFinishing()) return;
                    errorTitle = "读取失败";
                    errorMessage = e.getMessage() == null ? String.valueOf(e) : e.getMessage();
                    progressValue = 0;
                    progressText = "读取失败";
                    workFile = null;
                    sourceLabel = null;
                    fileSize = -1;
                    state = S_ERROR;
                    step = 0;
                    logExpanded = true;
                    renderState();
                }
            });
        } finally {
            closeQuietly(in);
            closeQuietly(out);
        }
    }

    // ------------------------------------------------------------------
    // 拆分
    // ------------------------------------------------------------------
    private void startSplit() {
        if (busy || state != S_READY) return;
        if (workFile == null || !workFile.isFile()) {
            toast("请先选择安装包");
            return;
        }
        busy = true;
        cancelFlag.set(false);
        state = S_RUNNING;
        step = 1;
        progressValue = 0;
        progressText = "准备拆分…";
        errorMessage = "";
        doneText = "";
        resultItems.clear();
        exportedUris.clear();
        log("────────────────────────────");
        final File input = workFile;
        final boolean exportInjected = optInjected;
        final boolean makeManifest = optManifest;
        final boolean makeReport = optReport;
        renderState();
        scroller.post(new Runnable() {
            public void run() { scroller.scrollTo(0, 0); }
        });
        new Thread(new Runnable() {
            public void run() {
                doSplit(input, exportInjected, makeManifest, makeReport);
            }
        }).start();
    }

    private void requestCancel() {
        if (!busy || state != S_RUNNING) return;
        cancelFlag.set(true);
        state = S_CANCELLING;
        progressText = "正在取消…";
        renderState();
        log("已请求取消：最多再写 1 MB 就会停下，正在写的那一个大文件会被删除。");
    }

    private void doSplit(final File input, final boolean exportInjected,
                         final boolean makeManifest, final boolean makeReport) {
        final File outDir = new File(getCacheDir(), "split_" + System.currentTimeMillis());
        outDir.mkdirs();
        SplitCore.Options opt = new SplitCore.Options();
        opt.exportInjected = exportInjected;
        opt.makeManifest = makeManifest;
        opt.makeReport = makeReport;
        opt.sourceLabel = sourceLabel;

        SplitCore.Progress cb = new SplitCore.Progress() {
            public void on(final String text, final int percent) {
                setStatus(text, percent);
            }
            public void log(final String msg) { MainActivity.this.log(msg); }
            public boolean isCancelled() { return cancelFlag.get(); }
        };

        try {
            final SplitCore.Result r = SplitCore.split(input, outDir, opt, cb);
            log("结果：" + r.framework + " / " + r.mode);
            for (String w : r.warnings) log("⚠ " + w);

            // 导出到公共下载目录：按字节推进度，不再固定停在 96%
            int count = 0;
            long totalBytes = 0;
            for (SplitCore.OutFile f : r.files) totalBytes += Math.max(0, f.size);
            long doneBefore = 0;
            for (final SplitCore.OutFile f : r.files) {
                if (cancelFlag.get()) throw new SplitCore.CancelledException();
                final String display = f.name.replace('/', '_').replace('\\', '_');
                final String label = "正在保存 " + display;
                setStatus(label, 96 + (int) (4.0 * doneBefore / Math.max(1, totalBytes)));
                final Uri uri = exportOne(new File(f.path), display, mimeOf(display),
                        cb, label, doneBefore, totalBytes);
                doneBefore += Math.max(0, f.size);
                if (uri != null) exportedUris.add(uri);
                count++;
                recordOutFile(f, uri);
            }
            if (cancelFlag.get()) throw new SplitCore.CancelledException();
            if (makeManifest && r.manifestPath != null) {
                Uri u = exportOne(new File(r.manifestPath), "manifest.json", "application/json");
                if (u != null) exportedUris.add(u);
                count++;
                recordExtra("manifest.json", new File(r.manifestPath).length(), u,
                        "JSON 清单 · 来源、大小与 SHA-256");
            }
            if (cancelFlag.get()) throw new SplitCore.CancelledException();
            if (makeReport && r.reportPath != null) {
                Uri u = exportOne(new File(r.reportPath), "拆分报告.html", "text/html");
                if (u != null) exportedUris.add(u);
                count++;
                recordExtra("拆分报告.html", new File(r.reportPath).length(), u,
                        "HTML 报告 · 结构、校验值与签名，可离线打开");
            }
            final int total = count;
            runOnUiThread(new Runnable() {
                public void run() {
                    if (isFinishing()) return;
                    progressValue = 100;
                    progressText = "拆分完成";
                    doneText = "拆分完成 · 已保存 " + total + " 个文件到 " + resultDirLabel();
                    state = S_DONE;
                    step = 2;
                    errorMessage = "";
                    renderState();
                    scroller.post(new Runnable() {
                        public void run() { scroller.smoothScrollTo(0, 0); }
                    });
                    if (Build.VERSION.SDK_INT < 29) {
                        log("提示：当前系统版本较低，文件保存在应用专属目录 " + fallbackDir());
                    }
                }
            });
            log("完成 ✓ 共导出 " + count + " 个文件");
        } catch (final SplitCore.CancelledException ce) {
            log("已取消 · 未生成清单，正在写的那一个文件已删除");
            runOnUiThread(new Runnable() {
                public void run() {
                    if (isFinishing()) return;
                    progressValue = 0;
                    progressText = "已取消";
                    state = S_CANCELLED;
                    renderState();
                    scroller.post(new Runnable() {
                        public void run() { scroller.scrollTo(0, 0); }
                    });
                }
            });
        } catch (final Exception e) {
            log("拆分失败：" + e);
            final String msg = e.getMessage() == null ? String.valueOf(e) : e.getMessage();
            runOnUiThread(new Runnable() {
                public void run() {
                    if (isFinishing()) return;
                    progressValue = 0;
                    progressText = "拆分失败";
                    errorTitle = "拆分失败";
                    errorMessage = msg;
                    state = S_ERROR;
                    step = 1;
                    logExpanded = true;
                    renderState();
                    scroller.post(new Runnable() {
                        public void run() { scroller.scrollTo(0, 0); }
                    });
                }
            });
        } finally {
            busy = false;
            deleteRecursively(outDir);   // 缓存里的中间产物，导出后即可清掉
            // 输入副本也清掉：最大 247 MB，没理由在缓存里常驻
            final boolean cleaned = input != null && input.delete() && !input.exists();
            if (cleaned) {
                workFile = null;
                sourceLabel = null;
                fileSize = -1;
            }
            runOnUiThread(new Runnable() {
                public void run() {
                    if (isFinishing()) return;
                    renderState();
                }
            });
            if (cleaned) log("已清理缓存里的输入副本，再拆同一个包需要重新选择。");
        }
    }

    private String mimeOf(String name) {
        String n = name.toLowerCase();
        if (n.endsWith(".apk")) return "application/vnd.android.package-archive";
        if (n.endsWith(".json")) return "application/json";
        if (n.endsWith(".html")) return "text/html";
        return "application/octet-stream";
    }

    /** Android 10+ 走 MediaStore（无需权限）；低版本退到应用专属目录。 */
    private Uri exportOne(File src, String displayName, String mime) throws IOException {
        return exportOne(src, displayName, mime, null, null, 0, 0);
    }

    private Uri exportOne(File src, String displayName, String mime, SplitCore.Progress cb,
                          String label, long doneBefore, long total) throws IOException {
        if (Build.VERSION.SDK_INT >= 29) {
            ContentValues cv = new ContentValues();
            cv.put(MediaStore.Downloads.DISPLAY_NAME, displayName);
            cv.put(MediaStore.Downloads.MIME_TYPE, mime);
            cv.put(MediaStore.Downloads.RELATIVE_PATH,
                    Environment.DIRECTORY_DOWNLOADS + "/SplitPatch");
            cv.put(MediaStore.Downloads.IS_PENDING, 1);
            Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv);
            if (uri == null) throw new IOException("无法在下载目录创建文件：" + displayName);
            try {
                OutputStream out = getContentResolver().openOutputStream(uri);
                if (out == null) throw new IOException("无法写入：" + displayName);
                copyStream(new FileInputStream(src), out, cb, label, doneBefore, total);
                ContentValues done = new ContentValues();
                done.put(MediaStore.Downloads.IS_PENDING, 0);
                getContentResolver().update(uri, done, null, null);
                return uri;
            } catch (IOException e) {
                // 取消 / 写入失败：删掉 MediaStore 里这条 IS_PENDING 的半成品
                try { getContentResolver().delete(uri, null, null); } catch (Exception ignored) {}
                throw e;
            }
        }
        File dir = new File(fallbackDir(), "SplitPatch");
        dir.mkdirs();
        File outFile = new File(dir, displayName);
        try {
            copyStream(new FileInputStream(src), new FileOutputStream(outFile),
                    cb, label, doneBefore, total);
        } catch (IOException e) {
            outFile.delete();
            throw e;
        }
        return null; // 低版本返回 file:// 会在分享时触发 FileUriExposedException，故不分享
    }

    private File fallbackDir() {
        File d = getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS);
        return d != null ? d : getFilesDir();
    }

    private static void copyStream(InputStream in, OutputStream out) throws IOException {
        copyStream(in, out, null, null, 0, 0);
    }

    /**
     * 带进度的复制：每 8 MB 回调一次，把「正在保存 xx  120 / 241 MB」写进进度卡。
     */
    static void copyStream(InputStream in, OutputStream out, SplitCore.Progress cb,
                           String label, long doneBefore, long total) throws IOException {
        try {
            byte[] b = new byte[1 << 16];
            int n;
            long written = 0;
            long last = -1;
            while ((n = in.read(b)) > 0) {
                if (cb != null && cb.isCancelled()) throw new SplitCore.CancelledException();
                out.write(b, 0, n);
                written += n;
                if (cb != null && label != null && total > 0) {
                    long step = 8L * 1048576;
                    if (last < 0 || written - last >= step) {
                        last = written;
                        cb.on(SplitCore.progressText(doneBefore + written, total, label),
                                SplitCore.progressPercent(doneBefore + written, total));
                    }
                }
            }
            // 最后一段可能不足一个 step（比如 100 MB 最后 4 MB），补一次收尾，
            // 否则文案会停在 96 / 100 MB
            if (cb != null && label != null && total > 0) {
                cb.on(SplitCore.progressText(doneBefore + written, total, label),
                        SplitCore.progressPercent(doneBefore + written, total));
            }
        } finally {
            try { in.close(); } catch (Exception ignored) {}
            try { out.close(); } catch (Exception ignored) {}
        }
    }

    private static void closeQuietly(java.io.Closeable c) {
        if (c != null) try { c.close(); } catch (Exception ignored) {}
    }

    private static void deleteRecursively(File f) {
        if (f == null || !f.exists()) return;
        if (f.isDirectory()) {
            File[] kids = f.listFiles();
            if (kids != null) for (File k : kids) deleteRecursively(k);
        }
        f.delete();
    }

    // ------------------------------------------------------------------
    // 结果分享 / 下载目录 / 缓存清理
    // ------------------------------------------------------------------
    private void openDownloadFolder() {
        if (Build.VERSION.SDK_INT < 29) {
            toast("请到应用专属目录查看结果");
            return;
        }
        try {
            Uri folder = DocumentsContract.buildDocumentUri(
                    "com.android.externalstorage.documents", "primary:Download/SplitPatch");
            Intent i = new Intent(Intent.ACTION_VIEW);
            i.setDataAndType(folder, "vnd.android.document/directory");
            i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION
                    | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
            startActivity(i);
        } catch (Exception e) {
            toast("请在文件管理器中打开 Download/SplitPatch");
        }
    }

    private void shareOne(Uri uri) {
        try {
            Intent i = new Intent(Intent.ACTION_SEND);
            i.setType("*/*");
            i.putExtra(Intent.EXTRA_STREAM, uri);
            i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivity(Intent.createChooser(i, "分享文件"));
        } catch (Exception e) {
            toast("分享失败：" + e.getMessage());
        }
    }

    private void shareAll() {
        if (exportedUris.isEmpty()) return;
        try {
            Intent i = new Intent(Intent.ACTION_SEND_MULTIPLE);
            i.setType("*/*");
            i.putParcelableArrayListExtra(Intent.EXTRA_STREAM, new ArrayList<Uri>(exportedUris));
            i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivity(Intent.createChooser(i, "分享拆分结果"));
        } catch (Exception e) {
            toast("分享失败：" + e.getMessage());
        }
    }

    /** 清掉自己留下的缓存：输入副本、拆分中间目录、解包临时目录。 */
    private void cleanCache() {
        File dir = getCacheDir();
        File[] kids = dir == null ? null : dir.listFiles();
        if (kids == null) return;
        long freed = 0;
        for (File k : kids) {
            String n = k.getName();
            if (!n.startsWith("input.") && !n.startsWith("split_")
                    && !n.startsWith("splitpatch_")) continue;
            long size = k.isFile() ? k.length() : 0;
            deleteRecursively(k);
            if (!k.exists()) freed += size;
        }
        if (freed > 0) log("已清理上次残留的缓存 " + SplitCore.humanBytes(freed));
    }

    private void setStatus(final String s, final int pct) {
        if (isFinishing()) return;
        runOnUiThread(new Runnable() {
            public void run() {
                if (s != null && !s.isEmpty() && state != S_CANCELLING) {
                    progressText = s;
                }
                if (pct >= 0) {
                    progressValue = Math.max(0, Math.min(100, pct));
                }
                updateProgressUi();
            }
        });
    }

    private void toast(final String s) {
        runOnUiThread(new Runnable() {
            public void run() {
                Toast.makeText(MainActivity.this, s, Toast.LENGTH_LONG).show();
            }
        });
    }
}
