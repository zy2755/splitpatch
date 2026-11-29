package top.nkbe.splitpatch;

/**
 * Java 核心的零依赖行为自检（不碰 Android API，CI 与本地都能跑）。
 *
 * 覆盖三块纯逻辑：
 *   - q()：JSON 字符串转义（RFC 8259 要求 U+0000–U+001F 必须转义）
 *   - slimJson()：清单瘦身（长证书串折叠，短串与转义原样保留）
 *   - safeFileName() / safeRel()：文件名净化与 Zip Slip 防护
 *
 * 跑法：
 *   javac --release 8 -encoding UTF-8 -d build/classes \
 *     Android/app/java/top/nkbe/splitpatch/SplitCore.java \
 *     scripts/java_smoke/top/nkbe/splitpatch/Smoke.java
 *   java -cp build/classes top.nkbe.splitpatch.Smoke
 */
public class Smoke {

    private static int passed = 0;
    private static int failed = 0;

    private static void check(String label, boolean ok) {
        if (ok) {
            passed++;
        } else {
            failed++;
            System.out.println("  ✗ " + label);
        }
    }

    private static void eq(String label, String expected, String actual) {
        boolean ok = expected == null ? actual == null : expected.equals(actual);
        if (!ok) System.out.println("  ✗ " + label + "  expected=" + expected + "  actual=" + actual);
        if (ok) passed++; else failed++;
    }

    /** 是否有裸控制字符（JSON 里不允许）。 */
    private static boolean hasRawControl(String s) {
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c < 0x20) return true;
        }
        return false;
    }

    private static String repeat(char c, int n) {
        StringBuilder b = new StringBuilder(n);
        for (int i = 0; i < n; i++) b.append(c);
        return b.toString();
    }

    public static void main(String[] args) {
        jsonEscape();
        manifestSlimming();
        fileNameSafety();
        pathSafety();
        reportSafety();
        progressCalc();

        System.out.println("Java 自检：" + passed + " 通过 / " + failed + " 失败");
        if (failed > 0) {
            System.out.println("JAVA SMOKE FAILED");
            System.exit(1);
        }
        System.out.println("JAVA SMOKE OK");
    }

    private static void jsonEscape() {
        // 控制字符必须转义，否则 manifest.json 不是合法 JSON
        String[] nasty = {"a\tb", "a\u0001b", "a\bb", "a\fb", "a\u001fb", "a\rb"};
        for (String s : nasty) {
            String out = SplitCore.q(s);
            check("q 不含裸控制字符: " + escapeForLog(s), !hasRawControl(out));
        }
        eq("q 保留 \\t", "\"a\\tb\"", SplitCore.q("a\tb"));
        eq("q 保留 \\r（不是删掉）", "\"a\\rb\"", SplitCore.q("a\rb"));
        eq("q 转义反斜杠与引号", "\"a\\\\b\\\"c\"", SplitCore.q("a\\b\"c"));
        eq("q 中文原样", "\"正常.apk\"", SplitCore.q("正常.apk"));
        eq("q 处理 null", "\"\"", SplitCore.q(null));
    }

    private static void manifestSlimming() {
        String longStr = repeat('a', 3800);
        String json = "{\"useManager\":false,\"originalSignature\":\"" + longStr + "\"}";
        SplitCore.Slim slim = SplitCore.slimJson(json, SplitCore.CONFIG_MAX_STR);

        check("slimJson 折叠了长串", slim.truncated);
        check("slimJson 去掉了原始 hex", slim.json.indexOf(longStr) < 0);
        check("slimJson 保留了字段名", slim.json.indexOf("\"originalSignature\"") >= 0);
        check("slimJson 保留了短值", slim.json.indexOf("\"useManager\":false") >= 0);

        String shortJson = "{\"useManager\":true,\"minApiVersion\":30}";
        SplitCore.Slim same = SplitCore.slimJson(shortJson, SplitCore.CONFIG_MAX_STR);
        check("短配置不标记截断", !same.truncated);
        eq("短配置原样返回", shortJson, same.json);

        // 转义序列必须原样保留（不能被折叠逻辑咬掉）
        String esc = "{\"note\":\"a\\\"b\\\\c\\nd\"}";
        SplitCore.Slim kept = SplitCore.slimJson(esc, SplitCore.CONFIG_MAX_STR);
        eq("转义序列原样保留", esc, kept.json);
        check("转义配置不标记截断", !kept.truncated);
    }

    private static void fileNameSafety() {
        eq("制表符替换", "a_b.apk", SplitCore.safeFileName("a\tb.apk"));
        eq("控制字符替换", "a_b.apk", SplitCore.safeFileName("a\u0001b.apk"));
        eq("Windows 非法字符替换", "demo_bad_.apk", SplitCore.safeFileName("demo:bad?.apk"));
        eq("路径只留文件名", "c.apk", SplitCore.safeFileName("a/b/c.apk"));
        eq("反斜杠路径只留文件名", "c.apk", SplitCore.safeFileName("a\\b\\c.apk"));
        eq("去掉结尾点", "abc", SplitCore.safeFileName("abc."));
        eq("去掉结尾空格", "abc", SplitCore.safeFileName("abc   "));
        check("CON 加下划线", SplitCore.safeFileName("CON.apk").startsWith("_"));
        check("COM1 加下划线", SplitCore.safeFileName("COM1.apk").startsWith("_"));
        eq("中文保留", "模块.apk", SplitCore.safeFileName("模块.apk"));
        eq("空名兜底", "unnamed", SplitCore.safeFileName(""));
        eq("safeStem 同规则", "a_b", SplitCore.safeStem("a\tb.apk"));
    }

    private static void pathSafety() {
        check("拒绝 ..", SplitCore.safeRel("../evil.txt") == null);
        check("拒绝中间 ..", SplitCore.safeRel("a/../../evil.txt") == null);
        check("拒绝绝对路径", SplitCore.safeRel("/etc/passwd") == null);
        check("拒绝盘符", SplitCore.safeRel("C:/evil.txt") == null);
        check("拒绝 UNC", SplitCore.safeRel("\\\\server\\share\\x") == null);
        eq("正常路径通过", "a/b.txt", SplitCore.safeRel("a/b.txt"));
    }

    /** 报告是本地 HTML，文件名/警告来自 ZIP 条目，必须转义，否则能注入脚本。 */
    private static void reportSafety() {
        eq("esc 转义标签", "&lt;img src=x&gt;", SplitCore.esc("<img src=x>"));
        eq("esc 转义 &", "a &amp; b", SplitCore.esc("a & b"));
        eq("esc 转义引号", "&quot;x&quot;", SplitCore.esc("\"x\""));
        eq("esc 处理 null", "", SplitCore.esc(null));

        SplitCore.Result r = new SplitCore.Result();
        r.found = true;
        r.framework = "LSPatch";
        r.mode = "集成模式";
        r.spaceAvailable = -1;
        SplitCore.OutFile f = new SplitCore.OutFile();
        f.role = "module";
        f.name = "<script>alert(1)</script>.apk";
        f.size = 1234;
        f.sha256 = "ab" + "cd";
        f.crcOk = true;
        r.files.add(f);
        r.warnings.add("警告里带 <b>标签</b>");

        String html = SplitCore.buildReport(r, new java.io.File("in.apk"), "in.apk", "in.apk");
        check("报告不含未转义的 script", html.indexOf("<script>") < 0);
        check("报告转义了 script 文件名", html.indexOf("&lt;script&gt;") >= 0);
        check("报告转义了警告里的标签", html.indexOf("&lt;b&gt;") >= 0);
        check("报告是完整文档", html.startsWith("<!DOCTYPE html>") && html.endsWith("</html>"));
        check("报告不含外部资源", html.indexOf("http://") < 0 && html.indexOf("https://") < 0);

        // 清单：曾经把 now() 又包了一层引号，生成 ""2026-…""，JSON 直接非法
        String mf = SplitCore.buildManifest(r, new java.io.File("in.apk"), "in.apk", false, "in.apk");
        check("清单时间字段没有双重引号", mf.indexOf("\"generated_at\": \"2") >= 0);
        check("清单时间字段不是空串", mf.indexOf("\"generated_at\": \"\"") < 0);
        check("清单结构闭合", mf.trim().endsWith("}"));
    }

    /** 导出进度的计算（不依赖 Android API，CI 也能跑）。 */
    private static void progressCalc() {
        long mb = 1048576L;
        eq("0% 时是 96", "96", String.valueOf(SplitCore.progressPercent(0, 100 * mb)));
        eq("一半时是 98", "98", String.valueOf(SplitCore.progressPercent(50 * mb, 100 * mb)));
        eq("满量时是 100", "100", String.valueOf(SplitCore.progressPercent(100 * mb, 100 * mb)));
        eq("未知总量按 96", "96", String.valueOf(SplitCore.progressPercent(0, 0)));
        eq("大文件文案带 MB", "正在保存 x  100 / 100 MB",
                SplitCore.progressText(100 * mb, 100 * mb, "正在保存 x"));
        eq("小文件不带 MB", "正在保存 x",
                SplitCore.progressText(0, mb, "正在保存 x"));
    }

    private static String escapeForLog(String s) {
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.toString();
    }
}
