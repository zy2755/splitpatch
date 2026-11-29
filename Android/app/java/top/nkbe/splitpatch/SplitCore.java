package top.nkbe.splitpatch;

import java.io.BufferedOutputStream;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.io.RandomAccessFile;
import java.nio.charset.Charset;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collection;
import java.util.Collections;
import java.util.Comparator;
import java.util.Enumeration;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.CRC32;
import java.util.zip.Inflater;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * SplitPatch 拆分核心 —— 纯 Java，不依赖任何 Android API，也不依赖第三方库。
 *
 * 为什么不用 java.util.zip.ZipFile？
 * LSPatch / NPatch 用 apkzlib 的 NestedZip 技术，把原始 APK 以 STORED 方式整块
 * 对齐嵌入修补包，并把原包内部条目同时登记到外层中央目录，导致 ZIP 条目数据区
 * 「重叠」。ZipFile 在部分实现上会拒绝这类条目（Python 3.13+ 直接抛 zip bomb），
 * 而且我们需要对 STORED 大块做零解压、逐字节原样导出。所以这里自己解析
 * EOCD → 中央目录 → local file header，按 compress_size 定位数据区，
 * 自行处理 STORED / DEFLATED，并用中央目录 CRC32 校验。
 *
 * 同一个类既给 Android App 用，也能在桌面 JVM 上直接跑 main() 做验证。
 */
public final class SplitCore {

    private static final long EOCD_SIG = 0x06054b50L;
    private static final long CEN_SIG = 0x02014b50L;
    private static final long LOC_SIG = 0x04034b50L;
    private static final int BUF = 1 << 16;

    private SplitCore() {}

    /**
     * 展开分发包时用的临时目录。Android 上 java.io.tmpdir 未必可写，
     * 所以 App 会在启动时把它指向 getCacheDir()；桌面 JVM 留空即可。
     */
    public static File tempBase = null;

    // ---------------------------------------------------------------------
    // 对外的数据结构与回调
    // ---------------------------------------------------------------------
    public interface Progress {
        void on(String text, int percent);
        void log(String msg);
        /** 返回 true 表示用户已请求取消；不关心取消的实现可以不管。 */
        default boolean isCancelled() { return false; }
    }

    /** 用户主动取消。与真正的错误分开，界面上不该当失败弹。 */
    public static class CancelledException extends IOException {
        public CancelledException() { super("已取消"); }
        public CancelledException(String msg) { super(msg); }
    }

    public static class Options {
        public boolean exportInjected = false;
        public boolean exportPayload = false;
        public boolean makeManifest = true;
        public boolean makeReport = false;
        public boolean skipSpaceCheck = false;
        /** 清单/报告里显示的原始文件名；为空时退回 source.getName()。 */
        public String sourceLabel = null;
        /** true 时清单保留完整 config；默认折叠 originalSignature 这类长串。 */
        public boolean fullManifest = false;
    }

    public static class OutFile {
        public String role;        // original / module / injected
        public String name;
        public String path;
        public String sourceEntry;
        public long size;
        public String sha256;
        public boolean crcOk;
        public boolean apkValid;
        public int entries = -1;
        public int dexCount = -1;
        public String note;
    }

    public static class Result {
        public boolean found;
        public String framework = "未识别";
        public String mode = "未知";
        public String prefix = "";
        public String outputDir;
        public int totalEntries;
        public String configJson = "";
        public List<OutFile> files = new ArrayList<OutFile>();
        public List<String> warnings = new ArrayList<String>();
        public List<String> notes = new ArrayList<String>();
        public String manifestPath;
        public String reportPath;
        public boolean configTruncated = false;  // config 里的长串是否被折叠
        public SigInfo signature = null;
        public long spaceNeeded = 0;      // 预计写出（字节）
        public long spaceRequired = 0;    // 含余量
        public long spaceAvailable = -1;  // 探测到的可用空间，-1 表示未探测
    }

    // ---------------------------------------------------------------------
    // ZIP 底层解析
    // ---------------------------------------------------------------------
    public static class Entry {
        String name;
        int method;
        long crc, csize, usize, localOffset;
    }

    public static class Zip {
        private final RandomAccessFile raf;
        public final List<Entry> entries = new ArrayList<Entry>();

        public Zip(File f) throws IOException {
            raf = new RandomAccessFile(f, "r");
            try {
                parse();
            } catch (IOException e) {
                raf.close();
                throw e;
            }
        }

        public void close() throws IOException { raf.close(); }

        public Entry find(String name) {
            for (Entry e : entries) if (e.name.equals(name)) return e;
            return null;
        }

        private void parse() throws IOException {
            long len = raf.length();
            int tailLen = (int) Math.min(len, 65557L);
            byte[] tail = new byte[tailLen];
            raf.seek(len - tailLen);
            raf.readFully(tail);

            long cdOffset = -1, cdSize = -1;
            for (int i = tailLen - 22; i >= 0; i--) {
                if (u32(tail, i) == EOCD_SIG) {
                    int commentLen = u16(tail, i + 20);
                    if (i + 22 + commentLen > tailLen) continue;
                    cdSize = u32(tail, i + 12);
                    cdOffset = u32(tail, i + 16);
                    break;
                }
            }
            if (cdOffset < 0 || cdSize < 0 || cdOffset + cdSize > len) {
                throw new IOException("找不到有效的 ZIP 中央目录（文件可能不是 APK/ZIP）");
            }
            if (cdSize > Integer.MAX_VALUE) throw new IOException("中央目录过大");

            byte[] cd = new byte[(int) cdSize];
            raf.seek(cdOffset);
            raf.readFully(cd);

            int p = 0;
            while (p + 46 <= cd.length) {
                if (u32(cd, p) != CEN_SIG) break;
                Entry e = new Entry();
                int flags = u16(cd, p + 8);
                e.method = u16(cd, p + 10);
                e.crc = u32(cd, p + 16);
                e.csize = u32(cd, p + 20);
                e.usize = u32(cd, p + 24);
                int nameLen = u16(cd, p + 28);
                int extraLen = u16(cd, p + 30);
                int commentLen = u16(cd, p + 32);
                e.localOffset = u32(cd, p + 42);
                if (p + 46 + nameLen + extraLen + commentLen > cd.length) break;
                e.name = decodeName(cd, p + 46, nameLen, flags);
                if (e.csize == 0xFFFFFFFFL || e.usize == 0xFFFFFFFFL
                        || e.localOffset == 0xFFFFFFFFL) {
                    applyZip64(cd, p + 46 + nameLen, extraLen, e);
                }
                entries.add(e);
                p += 46 + nameLen + extraLen + commentLen;
            }
        }

        /** 按 central directory 的偏移定位 local header，流式导出条目数据。 */
        public Verify extractTo(Entry e, OutputStream out, Progress cb,
                                String label, int base, int span) throws IOException {
            raf.seek(e.localOffset);
            byte[] lh = new byte[30];
            raf.readFully(lh);
            if (u32(lh, 0) != LOC_SIG) {
                throw new IOException("local header 损坏：" + e.name);
            }
            // 必须用 local header 的长度（apkzlib 会在 extra 里塞对齐填充，
            // 与中央目录的 extra 长度不同；用错会读到脏数据）
            int nameLen = u16(lh, 26), extraLen = u16(lh, 28);
            long start = e.localOffset + 30 + nameLen + extraLen;
            raf.seek(start);

            CRC32 crc = new CRC32();
            MessageDigest sha;
            try {
                sha = MessageDigest.getInstance("SHA-256");
            } catch (Exception ex) {
                throw new IOException(ex);
            }

            long remaining = e.csize, written = 0;
            int[] lastPct = {-1};
            byte[] in = new byte[BUF], outBuf = new byte[BUF];
            if (e.method == 0) { // STORED：原样搬运，不解压、不改动一个字节
                while (remaining > 0) {
                    if (cb != null && cb.isCancelled()) throw new CancelledException();
                    int n = (int) Math.min(BUF, remaining);
                    raf.readFully(in, 0, n);
                    out.write(in, 0, n);
                    crc.update(in, 0, n);
                    sha.update(in, 0, n);
                    remaining -= n;
                    written += n;
                    report(cb, label, base, span, written, e.usize, lastPct);
                }
            } else if (e.method == 8) { // DEFLATED：raw deflate（无 zlib 头）
                Inflater inf = new Inflater(true);
                try {
                    while (remaining > 0) {
                        if (cb != null && cb.isCancelled()) throw new CancelledException();
                        int n = (int) Math.min(BUF, remaining);
                        raf.readFully(in, 0, n);
                        inf.setInput(in, 0, n);
                        written += drain(inf, outBuf, out, crc, sha);
                        remaining -= n;
                        report(cb, label, base, span, written, e.usize, lastPct);
                    }
                    // 收尾，把解压器缓冲区里剩下的字节抽干净
                    written += drain(inf, outBuf, out, crc, sha);
                    report(cb, label, base, span, written, e.usize, lastPct);
                } finally {
                    inf.end();
                }
            } else {
                throw new IOException("不支持的压缩方法 " + e.method + "：" + e.name);
            }
            return new Verify(written, crc.getValue() == e.crc, hex(sha.digest()));
        }

        /** 抽干解压器当前输入，返回本次写出的字节数；进度由外层按累计量算。 */
        private static long drain(Inflater inf, byte[] buf, OutputStream out,
                                  CRC32 crc, MessageDigest sha) throws IOException {
            long written = 0;
            while (!inf.finished() && !inf.needsInput()) {
                int got;
                try {
                    got = inf.inflate(buf);
                } catch (java.util.zip.DataFormatException e) {
                    throw new IOException("deflate 数据损坏：" + e.getMessage());
                }
                if (got <= 0) break;  // 需要更多输入 / 已结束 / 防死循环
                out.write(buf, 0, got);
                crc.update(buf, 0, got);
                sha.update(buf, 0, got);
                written += got;
            }
            return written;
        }

        public Verify extractToFile(Entry e, File dest, Progress cb,
                                    String label, int base, int span) throws IOException {
            File parent = dest.getParentFile();
            if (parent != null) parent.mkdirs();
            OutputStream out = new BufferedOutputStream(new FileOutputStream(dest), BUF);
            boolean cancelled = false;
            try {
                return extractTo(e, out, cb, label, base, span);
            } catch (CancelledException ce) {
                cancelled = true;
                throw ce;
            } finally {
                out.close();
                // 必须先关流再删：Windows 上删不了被占用的文件
                if (cancelled) dest.delete();
            }
        }

        public byte[] readSmall(Entry e) throws IOException {
            ByteArrayOutputStream bos = new ByteArrayOutputStream((int) Math.min(e.usize, 1 << 20));
            extractTo(e, bos, null, "", 0, 0);
            return bos.toByteArray();
        }
    }

    public static class Verify {
        public final long size;
        public final boolean crcOk;
        public final String sha256;
        Verify(long size, boolean crcOk, String sha256) {
            this.size = size; this.crcOk = crcOk; this.sha256 = sha256;
        }
    }

    /** 只在整数百分比变化时回调：241MB 文件按 64KB 分块有 3700+ 块，
     *  不节流会把 Android 主线程刷爆。 */
    private static void report(Progress cb, String label, int base, int span,
                               long written, long total, int[] lastPct) {
        if (cb == null || total <= 0) return;
        int pct = base + (int) (span * Math.min(1.0, written / (double) total));
        if (pct <= lastPct[0]) return;
        lastPct[0] = pct;
        cb.on(label, Math.min(100, pct));
    }

    private static int u16(byte[] b, int o) {
        return (b[o] & 0xff) | ((b[o + 1] & 0xff) << 8);
    }

    private static long u32(byte[] b, int o) {
        return (u16(b, o) & 0xffffL) | ((long) u16(b, o + 2) << 16);
    }

    private static long u64(byte[] b, int o) {
        return u32(b, o) | (u32(b, o + 4) << 32);
    }

    private static String decodeName(byte[] b, int off, int len, int flags) {
        byte[] raw = Arrays.copyOfRange(b, off, off + len);
        String s = new String(raw, StandardCharsets.UTF_8);
        // 老式压缩包可能用 GBK 且没有 UTF-8 标志位
        if ((flags & 0x800) == 0 && s.indexOf('\uFFFD') >= 0) {
            try {
                s = new String(raw, Charset.forName("GBK"));
            } catch (Exception ignored) {}
        }
        return s;
    }

    private static void applyZip64(byte[] cd, int off, int len, Entry e) {
        int p = off, end = off + len;
        while (p + 4 <= end) {
            int tag = u16(cd, p), size = u16(cd, p + 2);
            p += 4;
            if (p + size > end) break;
            if (tag == 0x0001) {
                int q = p;
                if (e.usize == 0xFFFFFFFFL && q + 8 <= p + size) { e.usize = u64(cd, q); q += 8; }
                if (e.csize == 0xFFFFFFFFL && q + 8 <= p + size) { e.csize = u64(cd, q); q += 8; }
                if (e.localOffset == 0xFFFFFFFFL && q + 8 <= p + size) e.localOffset = u64(cd, q);
            }
            p += size;
        }
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder(b.length * 2);
        for (byte x : b) sb.append(String.format("%02x", x & 0xff));
        return sb.toString();
    }

    // ---------------------------------------------------------------------
    // 输入加载：裸 APK 或分发包 ZIP
    // ---------------------------------------------------------------------
    private static class Loaded {
        File apk;
        String displayName;
        File tempDir;
        Zip zip;
    }

    private static Loaded load(File source, Progress cb) throws IOException {
        if (!source.isFile()) throw new IOException("文件不存在：" + source);
        Loaded ld = new Loaded();
        String lower = source.getName().toLowerCase();
        if (lower.endsWith(".apk")) {
            ld.apk = source;
            ld.displayName = source.getName();
            ld.zip = new Zip(source);
            return ld;
        }
        Zip outer = new Zip(source);
        List<Entry> apks = new ArrayList<Entry>();
        for (Entry e : outer.entries) {
            if (e.name.toLowerCase().endsWith(".apk")) apks.add(e);
        }
        // 手机端通过 SAF 选文件时名字可能没有扩展名；若外层没有内嵌 APK，
        // 就把它本身当修补 APK 解析，避免误报「找不到 .apk」
        if (apks.isEmpty()) {
            ld.apk = source;
            ld.displayName = source.getName();
            ld.zip = outer;
            return ld;
        }
        Collections.sort(apks, new Comparator<Entry>() {
            public int compare(Entry a, Entry b) { return Long.compare(b.usize, a.usize); }
        });
        File base = tempBase != null
                ? tempBase
                : new File(System.getProperty("java.io.tmpdir", "."));
        ld.tempDir = new File(base, "splitpatch_" + System.currentTimeMillis());
        ld.tempDir.mkdirs();
        try {
            int limit = Math.min(8, apks.size());
            File first = null;
            String firstName = null;
            for (int i = 0; i < limit; i++) {
                Entry e = apks.get(i);
                String name = new File(e.name).getName();
                File cand = new File(ld.tempDir, "candidate_" + i + ".apk");
                String label = "展开分发包：" + name + "（" + (e.usize / 1048576) + " MB）";
                cb.log(label);
                Verify v = outer.extractToFile(e, cand, cb, label, 0, 20);
                if (first == null) { first = cand; firstName = name; }
                Zip z = new Zip(cand);
                Detection d = detect(z, cb);
                if (d.found) {
                    cb.log("定位到修补包：" + name);
                    ld.apk = cand;
                    ld.displayName = name;
                    ld.zip = z;
                    return ld;
                }
                z.close();
                if (!v.crcOk) cb.log("警告：候选包 CRC 校验不通过");
            }
            // 都不带注入结构：仍返回最大的那个，交给 detect 给出诊断而不是直接失败
            cb.log("未在分发包中找到明显的集成注入结构，按主包继续分析");
            ld.apk = first;
            ld.displayName = firstName;
            ld.zip = new Zip(first);
            return ld;
        } catch (IOException e) {
            deleteRecursively(ld.tempDir);
            throw e;
        } finally {
            outer.close();
        }
    }

    // ---------------------------------------------------------------------
    // 检测注入结构
    // ---------------------------------------------------------------------
    public static class Detection {
        public boolean found;
        public String framework = "未识别";
        public String mode = "未知";
        public String prefix = "";
        public String originEntry;
        public String configEntry;
        public final List<String> modules = new ArrayList<String>();
        public final List<String> injected = new ArrayList<String>();
        public final List<String> notes = new ArrayList<String>();
        public String configJson = "";
        public int totalEntries;
        int score;
    }

    private static final String[] LOADER_NAMES = {
            "/loader.dex", "/loader.bin", "/metaloader.dex", "/mtprovider.dex"
    };

    private static boolean endsWithAny(String s, String[] suffixes) {
        for (String x : suffixes) if (s.endsWith(x)) return true;
        return false;
    }

    public static Detection detect(Zip z, Progress cb) {
        Detection d = new Detection();
        d.totalEntries = z.entries.size();
        Set<String> roots = new HashSet<String>();
        for (Entry e : z.entries) {
            String n = e.name;
            if (!n.startsWith("assets/") || n.endsWith("/")) continue;
            String root = null;
            if (n.endsWith("/origin.apk") || n.endsWith("/config.json")
                    || endsWithAny(n, LOADER_NAMES)) {
                root = n.substring(0, n.lastIndexOf('/') + 1);
            } else if (n.contains("/modules/") && n.toLowerCase().endsWith(".apk")) {
                root = n.substring(0, n.indexOf("/modules/")) + "/";
            } else if (n.contains("/so/") && n.toLowerCase().endsWith(".so")) {
                root = n.substring(0, n.indexOf("/so/")) + "/";
            }
            if (root == null) continue;
            int slashes = 0;
            for (int i = 0; i < root.length(); i++) if (root.charAt(i) == '/') slashes++;
            if (slashes >= 2) roots.add(root);  // 至少 assets/<seg>/
        }
        // 去掉被更外层 root 包含的候选
        Set<String> filtered = new HashSet<String>();
        for (String r : roots) {
            boolean covered = false;
            for (String o : roots) if (!o.equals(r) && r.startsWith(o)) { covered = true; break; }
            if (!covered) filtered.add(r);
        }

        String best = null;
        int bestScore = 0;
        for (String root : filtered) {
            int score = 0, mods = 0;
            boolean hasOrigin = false, hasConfig = false, hasLoader = false;
            for (Entry e : z.entries) {
                if (!e.name.startsWith(root)) continue;
                if (e.name.endsWith("/origin.apk")) { hasOrigin = true; score += 5; }
                if (e.name.contains("/modules/") && e.name.toLowerCase().endsWith(".apk")) {
                    mods++; score += 3;
                }
                if (e.name.endsWith("/config.json")) { hasConfig = true; score += 3; }
                if (endsWithAny(e.name, LOADER_NAMES)) { hasLoader = true; score += 2; }
            }
            String seg = root.split("/")[1].toLowerCase();
            if (seg.contains("lspatch") || seg.contains("npatch") || seg.contains("lsp")) score += 2;
            if (score > bestScore) { bestScore = score; best = root; }
        }

        if (best == null || bestScore < 3) {
            d.notes.add("未发现 LSPatch/NPatch 集成注入结构，可能不是集成模式打包的软件。");
            return d;
        }
        d.found = true;
        d.score = bestScore;
        d.prefix = best;
        for (Entry e : z.entries) {
            String n = e.name;
            if (!n.startsWith(best)) continue;
            d.injected.add(n);
            if (n.endsWith("/origin.apk")) d.originEntry = n;
            else if (n.endsWith("/config.json")) d.configEntry = n;
            else if (n.contains("/modules/") && n.toLowerCase().endsWith(".apk")) d.modules.add(n);
        }
        Collections.sort(d.modules);
        Collections.sort(d.injected);

        if (d.configEntry != null) {
            try {
                d.configJson = new String(z.readSmall(z.find(d.configEntry)),
                        StandardCharsets.UTF_8);
            } catch (Exception ex) {
                d.notes.add("config.json 读取失败：" + ex.getMessage());
            }
        }

        String seg = best.split("/")[1].toLowerCase();
        if (seg.contains("npatch")) d.framework = "NPatch";
        else if (seg.contains("lspatch") || seg.contains("lsp") || d.configJson.contains("lspConfig"))
            d.framework = "LSPatch";
        else d.framework = "LSPatch / NPatch 系（目录名已改写）";

        boolean useManager = jsonBool(d.configJson, "useManager", false);
        if (!d.modules.isEmpty() && !useManager) d.mode = "集成模式（--embed，模块已内置）";
        else if (!d.modules.isEmpty()) d.mode = "内置模块";
        else if (useManager) d.mode = "本地模式（--manager，无内置模块）";
        else d.mode = "未内置模块";

        if (d.originEntry != null) {
            Entry oe = z.find(d.originEntry);
            d.notes.add("发现内嵌原始 APK（" + (oe.usize / 1048576) + " MB，STORED 对齐存放），可字节级还原。");
            int overlap = 0;
            for (Entry e : z.entries) {
                if (e.localOffset > oe.localOffset
                        && e.localOffset < oe.localOffset + oe.csize) overlap++;
            }
            if (overlap > 0) {
                d.notes.add("内嵌原包的 " + overlap + " 个条目共享数据区（NestedZip 重叠），"
                        + "本工具用底层读取绕过 zip bomb 误判。");
            }
        } else {
            d.notes.add("该包未内嵌 origin.apk，无法字节级还原原版软件；仍可提取内置模块。");
        }
        if (jsonStr(d.configJson, "originalSignature") != null)
            d.notes.add("配置里记录了原厂签名摘要。");
        String acf = jsonStr(d.configJson, "appComponentFactory");
        if (acf != null) d.notes.add("原始 AppComponentFactory：" + acf);
        return d;
    }

    private static String jsonStr(String json, String key) {
        Matcher m = Pattern.compile("\"" + key + "\"\\s*:\\s*\"([^\"]*)\"").matcher(json);
        return m.find() ? m.group(1) : null;
    }

    private static boolean jsonBool(String json, String key, boolean def) {
        Matcher m = Pattern.compile("\"" + key + "\"\\s*:\\s*(true|false)").matcher(json);
        return m.find() ? Boolean.parseBoolean(m.group(1)) : def;
    }

    // ---------------------------------------------------------------------
    // 拆分主流程
    // ---------------------------------------------------------------------
    public static Result split(File source, File outDir, Options opt, Progress cb) throws IOException {
        if (opt == null) opt = new Options();
        Result res = new Result();
        Loaded ld = load(source, cb);
        Zip z = ld.zip;
        try {
            Detection d = detect(z, cb);
            res.found = d.found;
            res.framework = d.framework;
            res.mode = d.mode;
            res.prefix = d.prefix;
            res.totalEntries = d.totalEntries;
            res.configJson = d.configJson;
            res.notes.addAll(d.notes);
            res.outputDir = outDir.getAbsolutePath();
            cb.log("检测结果：" + d.framework + " / " + d.mode);
            cb.log("注入目录：" + (d.prefix.isEmpty() ? "（无）" : d.prefix));
            cb.log("内置模块：" + d.modules.size() + " 个");
            for (String n : d.notes) cb.log("  · " + n);

            // 0) 磁盘空间预检：必须在写任何文件之前，失败时不留半成品
            long needed = estimateOutputBytes(z, d, opt);
            SpaceInfo space = checkSpace(outDir, needed);
            res.spaceNeeded = space.needed;
            res.spaceRequired = space.required;
            res.spaceAvailable = space.available;
            if (opt.skipSpaceCheck) {
                cb.log("已跳过空间预检");
            } else if (!space.ok) {
                throw new IOException(space.message);
            } else if (space.available > 0) {
                cb.log("空间预检通过：需 " + humanBytes(space.required)
                        + "，可用 " + humanBytes(space.available));
            } else {
                cb.log("空间预检：无法读取可用空间，已跳过");
            }

            outDir.mkdirs();
            String stem = safeStem(ld.displayName);

            // 1) 原版软件：STORED 大块，逐字节原样导出
            checkCancel(cb);
            if (d.originEntry != null) {
                Entry oe = z.find(d.originEntry);
                String name = stem + "_原版.apk";
                File dest = new File(new File(outDir, "原版软件"), name);
                cb.log("还原原版软件 → " + name);
                Verify v = null;
                try {
                    v = z.extractToFile(oe, dest, cb,
                            "正在还原原版 " + (oe.usize / 1048576) + " MB", 5, 70);
                } catch (CancelledException ce) {
                    throw ce;
                } catch (Exception ex) {
                    // 原版写不出来也别把整次拆分废掉：模块照样导出
                    res.warnings.add("原版软件导出失败：" + ex.getMessage() + "；模块仍会继续导出");
                }
                if (v != null) {
                    OutFile f = makeOut("original", name, dest, oe.name, v,
                            "修补器内嵌的原始 APK 字节；签名状态见「签名核对」");
                    fillApkStats(dest, f);
                    res.files.add(f);
                    if (!v.crcOk) res.warnings.add("原版 APK 的 CRC 与中央目录不一致，请勿直接安装。");
                    if (!f.apkValid) res.warnings.add("还原出的原版 APK 不是有效 ZIP。");

                    String cfgSig = jsonStr(d.configJson, "originalSignature");
                    res.signature = inspectSignature(dest, cfgSig);
                    if ("mismatch".equals(res.signature.match)) {
                        res.warnings.add("签名核对不一致：" + res.signature.reason + "，请勿直接安装还原包。");
                    }
                    String verdict = "match".equals(res.signature.match) ? "一致 ✓"
                            : "mismatch".equals(res.signature.match) ? "不一致 ✗" : "无法自动核对";
                    String scheme = res.signature.schemes.isEmpty()
                            ? "无签名" : String.join("/", res.signature.schemes);
                    cb.log("签名核对：" + verdict + "（签名方案：" + scheme + "）");
                    if (res.signature.restoredCount == 0) cb.log("  " + res.signature.reason);
                }
            } else {
                res.warnings.add("该包未内嵌 origin.apk，无法还原原版软件；请从官方渠道获取原始安装包。");
            }

            // 2) 内置模块
            for (int i = 0; i < d.modules.size(); i++) {
                checkCancel(cb);
                String entry = d.modules.get(i);
                Entry e = z.find(entry);
                String raw = new File(entry).getName();
                String name = safeFileName(raw);
                if (!name.equals(raw)) {
                    res.warnings.add("模块名含非法字符，已改写：" + raw + " → " + name);
                }
                File dest = new File(new File(outDir, "内置模块"), name);
                cb.log("提取内置模块 " + (i + 1) + "/" + d.modules.size() + "：" + name);
                try {
                    Verify v = z.extractToFile(e, dest, cb, "提取模块 " + name, 78, 12);
                    OutFile f = makeOut("module", name, dest, e.name, v,
                            "独立的 Xposed 模块 APK，可单独安装或用于重新集成");
                    fillApkStats(dest, f);
                    res.files.add(f);
                    if (!v.crcOk) res.warnings.add("模块 " + name + " CRC 校验不通过。");
                } catch (CancelledException ce) {
                    throw ce;   // 取消不是"这个模块坏了"
                } catch (Exception ex) {
                    res.warnings.add("模块 " + name + " 导出失败：" + ex.getMessage() + "；其余模块继续");
                }
            }

            // 3) 注入组件（可选）
            if (opt.exportInjected) {
                for (String entry : d.injected) {
                    checkCancel(cb);
                    if (entry.endsWith("/") || entry.endsWith("/origin.apk")) continue;
                    if (entry.contains("/modules/") && entry.toLowerCase().endsWith(".apk")) continue;
                    Entry e = z.find(entry);
                    if (e.usize > 64L * 1048576) continue;
                    String rel = entry.substring(d.prefix.length());
                    String safe = safeRel(rel);
                    File injDir = new File(outDir, "注入组件");
                    File dest = safe == null ? null : new File(injDir, safe);
                    if (dest == null || !insideDir(injDir, dest)) {
                        res.warnings.add("跳过可疑条目（路径越界）：" + entry);
                        continue;
                    }
                    try {
                        // 注入组件都是小文件，不单独刷进度，避免每个文件都重跑一遍百分比
                        Verify v = z.extractToFile(e, dest, null, "", 0, 0);
                        res.files.add(makeOut("injected", safe, dest, e.name, v, "修补器注入的运行时组件"));
                    } catch (CancelledException ce) {
                        throw ce;   // 取消不是"导出失败"
                    } catch (Exception ex) {
                        res.warnings.add("注入组件 " + entry + " 导出失败：" + ex.getMessage());
                    }
                }
            }

            // 4) 清单 + 报告
            String label = opt.sourceLabel == null || opt.sourceLabel.isEmpty()
                    ? source.getName() : opt.sourceLabel;
            if (opt.makeManifest) {
                File mf = new File(outDir, "manifest.json");
                writeText(mf, buildManifest(res, source, ld.displayName, opt.fullManifest, label));
                res.manifestPath = mf.getAbsolutePath();
            }
            if (opt.makeReport) {
                File rp = new File(outDir, "拆分报告.html");
                writeText(rp, buildReport(res, source, ld.displayName, label));
                res.reportPath = rp.getAbsolutePath();
            }
            cb.on("拆分完成", 100);
            return res;
        } finally {
            z.close();
            if (ld.tempDir != null) deleteRecursively(ld.tempDir);
        }
    }

    /** 阶段边界上的取消检查。 */
    static void checkCancel(Progress cb) throws CancelledException {
        if (cb != null && cb.isCancelled()) throw new CancelledException();
    }

    /**
     * 估算本次拆分会写出的字节数。
     * 必须与 split() 里的导出条件逐条对齐，否则预检会低估：
     * 输出都是**解压后**的原始大小，所以直接累加 usize。
     */
    static long estimateOutputBytes(Zip z, Detection d, Options opt) {
        long total = 0;
        if (d.originEntry != null) {
            Entry e = z.find(d.originEntry);
            if (e != null) total += e.usize;
        }
        for (String m : d.modules) {
            Entry e = z.find(m);
            if (e != null) total += e.usize;
        }
        if (opt.exportInjected) {
            for (String entry : d.injected) {
                if (entry.endsWith("/") || entry.endsWith("/origin.apk")) continue;
                if (entry.contains("/modules/") && entry.toLowerCase().endsWith(".apk")) continue;
                Entry e = z.find(entry);
                if (e == null || e.usize > 64L * 1048576) continue;
                total += e.usize;
            }
        }
        return total;
    }

    /** 最近的已存在祖先目录：输出目录还没建时也能探测所在分区。 */
    static File existingAncestor(File f) {
        File cur = f;
        while (cur != null && !cur.exists()) cur = cur.getParentFile();
        return cur;
    }

    public static String humanBytes(long n) {
        if (n >= 1L << 30) return String.format(java.util.Locale.US, "%.2f GB", n / (double) (1L << 30));
        if (n >= 1048576) return String.format(java.util.Locale.US, "%.2f MB", n / 1048576.0);
        return String.format(java.util.Locale.US, "%.1f KB", n / 1024.0);
    }

    /** 空间预检结果；fulfilled=false 时 message 是给用户看的中止原因。 */
    public static class SpaceInfo {
        public long needed, margin, required, available;
        public boolean ok = true;
        public String message = "";
    }

    /** 检查输出目录所在分区的可用空间；探测不到时按放行处理。 */
    public static SpaceInfo checkSpace(File outDir, long needed) {
        SpaceInfo s = new SpaceInfo();
        s.needed = needed;
        s.margin = Math.max(32L * 1048576, needed / 20);  // 至少 32 MB，或需求的 5%
        s.required = needed + s.margin;
        File probe = existingAncestor(outDir);
        s.available = probe == null ? -1 : probe.getUsableSpace();
        if (s.available > 0 && s.available < s.required) {
            s.ok = false;
            s.message = "磁盘空间不足，已中止（未写入任何文件）。\n"
                    + "  需要约 " + humanBytes(s.required)
                    + "（输出 " + humanBytes(s.needed)
                    + " + 余量 " + humanBytes(s.margin) + "）\n"
                    + "  可用仅 " + humanBytes(s.available) + "\n"
                    + "  目标位置：" + outDir.getAbsolutePath() + "\n"
                    + "请清理空间，或选择可用空间更大的目录后重试。";
        }
        return s;
    }

    private static OutFile makeOut(String role, String name, File dest, String entry,
                                   Verify v, String note) {        OutFile f = new OutFile();
        f.role = role; f.name = name; f.path = dest.getAbsolutePath();
        f.sourceEntry = entry; f.size = v.size; f.crcOk = v.crcOk;
        f.sha256 = v.sha256; f.note = note;
        return f;
    }

    private static void fillApkStats(File apk, OutFile f) {
        Zip z = null;
        try {
            z = new Zip(apk);
            f.apkValid = true;
            f.entries = z.entries.size();
            int dex = 0;
            for (Entry e : z.entries) {
                if (e.name.matches("classes\\d*\\.dex")) dex++;
            }
            f.dexCount = dex;
        } catch (Exception ignored) {
            f.apkValid = false;
        } finally {
            if (z != null) try { z.close(); } catch (IOException ignored) {}
        }
    }

    private static final Set<String> WIN_RESERVED = new HashSet<String>(Arrays.asList(
            "CON", "PRN", "AUX", "NUL",
            "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
            "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"));

    /**
     * 把条目名压成各平台都能创建的文件名（只保留最后一段）。
     * Windows 不允许 &lt;&gt;:"/\|?* 与控制字符，也不允许结尾空格/点和 CON/NUL 这类设备名；
     * 不净化的话，一个畸形条目就能让整次拆分在写文件时失败。
     */
    static String safeFileName(String name) {
        if (name == null || name.isEmpty()) return "unnamed";
        String base = new File(name.replace('\\', '/')).getName();
        StringBuilder b = new StringBuilder(base.length());
        for (int i = 0; i < base.length(); i++) {
            char c = base.charAt(i);
            if (c < 0x20 || c == 0x7f || "<>:\"/\\|?*".indexOf(c) >= 0) b.append('_');
            else b.append(c);
        }
        String s = b.toString().trim();
        while (s.endsWith(".")) s = s.substring(0, s.length() - 1);
        if (s.isEmpty()) return "unnamed";
        int dot = s.indexOf('.');
        String stem = (dot < 0 ? s : s.substring(0, dot)).toUpperCase(Locale.ROOT);
        if (WIN_RESERVED.contains(stem)) s = "_" + s;
        return s;
    }

    static String safeStem(String name) {
        String f = safeFileName(name);
        int dot = f.lastIndexOf('.');
        return dot > 0 ? f.substring(0, dot) : f;
    }

    /** 清单里单条字符串超过这个长度就折叠（originalSignature 是整张证书的 hex）。 */
    static final int CONFIG_MAX_STR = 200;

    /** slimJson 的结果：精简后的 JSON + 是否有字段被折叠。 */
    static final class Slim {
        final String json;
        final boolean truncated;
        Slim(String json, boolean truncated) { this.json = json; this.truncated = truncated; }
    }

    /**
     * 折叠 JSON 里的超长字符串字面量，其它字节原样保留。
     * 只扫引号串、不解码转义：键名远短于阈值，被折叠的一定是值。
     */
    static Slim slimJson(String json, int maxStr) {
        if (json == null || json.isEmpty()) return new Slim("", false);
        StringBuilder out = new StringBuilder(json.length());
        boolean folded = false;
        int i = 0, n = json.length();
        while (i < n) {
            char c = json.charAt(i);
            if (c != '"') { out.append(c); i++; continue; }
            int start = i;
            i++;                                  // 跳过开头的引号
            int chars = 0;
            boolean escaped = false;
            while (i < n) {
                char d = json.charAt(i);
                if (escaped) { escaped = false; chars++; i++; }
                else if (d == '\\') { escaped = true; i++; }
                else if (d == '"') { i++; break; }
                else { chars++; i++; }
            }
            if (chars > maxStr) {
                out.append("\"<已省略 ").append(chars).append(" 字符>\"");
                folded = true;
            } else {
                out.append(json, start, i);       // 原样保留，含转义
            }
        }
        return new Slim(out.toString(), folded);
    }

    static String buildManifest(Result r, File source, String innerApk,
                                        boolean fullConfig, String label) {
        String cfg = r.configJson;
        if (!fullConfig) {
            Slim s = slimJson(cfg, CONFIG_MAX_STR);
            cfg = s.json;
            r.configTruncated = s.truncated;
        }
        StringBuilder sb = new StringBuilder();
        sb.append("{\n");
        sb.append("  \"tool\": \"SplitPatch Android\",\n");
        sb.append("  \"generated_at\": \"").append(now()).append("\",\n");
        sb.append("  \"input\": { \"name\": ").append(q(label))
                .append(", \"size\": ").append(source.length())
                .append(", \"inner_apk\": ").append(q(innerApk)).append(" },\n");
        sb.append("  \"detection\": { \"framework\": ").append(q(r.framework))
                .append(", \"mode\": ").append(q(r.mode))
                .append(", \"prefix\": ").append(q(r.prefix))
                .append(", \"total_entries\": ").append(r.totalEntries).append(" },\n");
        sb.append("  \"outputs\": [\n");
        for (int i = 0; i < r.files.size(); i++) {
            OutFile f = r.files.get(i);
            sb.append("    { \"role\": ").append(q(f.role))
                    .append(", \"name\": ").append(q(f.name))
                    .append(", \"source_entry\": ").append(q(f.sourceEntry))
                    .append(", \"size\": ").append(f.size)
                    .append(", \"sha256\": ").append(q(f.sha256))
                    .append(", \"crc_ok\": ").append(f.crcOk)
                    .append(", \"apk_valid\": ").append(f.apkValid)
                    .append(", \"entries\": ").append(f.entries).append(" }");
            if (i < r.files.size() - 1) sb.append(",");
            sb.append("\n");
        }
        sb.append("  ],\n");
        sb.append("  \"signature\": ");
        if (r.signature == null) {
            sb.append("null");
        } else {
            SigInfo g = r.signature;
            sb.append("{ \"match\": ").append(q(g.match))
              .append(", \"reason\": ").append(q(g.reason))
              .append(", \"schemes\": [");
            for (int i = 0; i < g.schemes.size(); i++) {
                if (i > 0) sb.append(", ");
                sb.append(q(g.schemes.get(i)));
            }
            sb.append("], \"expected_cn\": ").append(q(g.expectedCn))
              .append(", \"expected_sha256\": ").append(q(g.expectedSha256))
              .append(", \"expected_subject\": ").append(q(g.expectedSubject))
              .append(", \"expected_validity\": ").append(q(g.expectedValidity))
              .append(", \"restored_count\": ").append(g.restoredCount)
              .append(", \"restored_sha256\": ").append(q(g.restoredSha256))
              .append(" }");
        }
        sb.append(",\n");
        sb.append("  \"warnings\": [");
        for (int i = 0; i < r.warnings.size(); i++) {
            if (i > 0) sb.append(", ");
            sb.append(q(r.warnings.get(i)));
        }
        sb.append("],\n");
        sb.append("  \"space\": { \"needed\": ").append(r.spaceNeeded)
          .append(", \"required\": ").append(r.spaceRequired)
          .append(", \"available\": ").append(r.spaceAvailable).append(" },\n");
        sb.append("  \"config\": ").append(cfg.isEmpty() ? "{}" : cfg).append(",\n");
        sb.append("  \"config_truncated\": ").append(r.configTruncated).append("\n");
        sb.append("}\n");
        return sb.toString();
    }

    // ------------------------------------------------------------------
    // HTML 报告（与桌面版同一套视觉，自包含、离线可看）
    // ------------------------------------------------------------------

    private static final String REPORT_CSS =
            ":root{color-scheme:dark}"
            + "*{box-sizing:border-box}"
            + "body{margin:0;background:#14161b;color:#e7eaf1;"
            + "font:14px/1.7 \"Microsoft YaHei UI\",\"Segoe UI\",sans-serif}"
            + ".wrap{max-width:920px;margin:0 auto;padding:30px 20px 52px}"
            + "h1{font-size:23px;margin:0 0 4px}"
            + "h2{font-size:15px;margin:24px 0 10px;color:#8ee6c8;border-left:3px solid #4cc2a1;padding-left:10px}"
            + ".sub{color:#8b93a3;font-size:12px;margin-bottom:18px}"
            + ".grid{display:flex;flex-wrap:wrap;gap:9px}"
            + ".card{flex:1 1 170px;background:#1d2027;border:1px solid #2c313b;border-radius:10px;padding:11px 13px}"
            + ".k{color:#8b93a3;font-size:11px;margin-bottom:3px}"
            + ".v{font-size:14px;font-weight:600;word-break:break-all}"
            + "table{width:100%;border-collapse:collapse;background:#1d2027;border-radius:8px;overflow:hidden}"
            + "th,td{text-align:left;padding:8px 11px;border-bottom:1px solid #292e38;font-size:12px;vertical-align:top}"
            + "th{background:#232730;color:#a9b2c3;font-weight:600}"
            + "tr:last-child td{border-bottom:none}"
            + "code{background:#262b34;padding:1px 5px;border-radius:4px;font-size:11px;color:#b8d8ff;word-break:break-all}"
            + ".ok{color:#7ee0b8}.warn{color:#f0b455}.bad{color:#f08080}.muted{color:#8b93a3}"
            + ".note{background:#1d2027;border:1px solid #2c313b;border-left:3px solid #4cc2a1;"
            + "border-radius:8px;padding:11px 13px;margin:8px 0;color:#c7cdd9;font-size:12px}"
            + ".foot{margin-top:26px;padding-top:12px;border-top:1px solid #292e38;color:#767e8e;font-size:11px}";

    static String esc(String s) {
        if (s == null) return "";
        StringBuilder b = new StringBuilder(s.length());
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '&':  b.append("&amp;"); break;
                case '<':  b.append("&lt;"); break;
                case '>':  b.append("&gt;"); break;
                case '"':  b.append("&quot;"); break;
                case '\'': b.append("&#39;"); break;
                default:   b.append(c);
            }
        }
        return b.toString();
    }

    private static String roleName(String role) {
        if ("original".equals(role)) return "原版软件";
        if ("module".equals(role)) return "内置模块";
        if ("injected".equals(role)) return "注入组件";
        return role == null ? "" : role;
    }

    /** 导出阶段的百分比：96% 起步，整段导出只占 4 个点（拆分本身更耗时）。 */
    static int progressPercent(long done, long total) {
        if (total <= 0) return 96;
        return Math.min(100, (int) (96 + 4.0 * done / total));
    }

    /** 导出阶段的文案：大文件带 MB 计数，小文件只留文件名。 */
    static String progressText(long done, long total, String label) {
        if (label == null) return "";
        if (total < 8L * 1048576) return label;
        return label + "  " + done / 1048576 + " / " + total / 1048576 + " MB";
    }

    /** 与桌面版一致的本地时间格式（Date.toString() 会输出英文 + GMT，容易看错时区）。 */
    private static String now() {
        return new java.text.SimpleDateFormat("yyyy-MM-dd HH:mm:ss", java.util.Locale.CHINA)
                .format(new java.util.Date());
    }

    /** 生成自包含的静态报告：不引用任何外部资源，手机上离线也能打开。 */
    static String buildReport(Result r, File source, String innerApk, String label) {
        StringBuilder sb = new StringBuilder(8192);
        sb.append("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">");
        sb.append("<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">");
        sb.append("<title>SplitPatch · 拆分报告</title><style>").append(REPORT_CSS)
          .append("</style></head><body><div class=\"wrap\">");
        sb.append("<h1>🌿 SplitPatch</h1>");
        sb.append("<div class=\"sub\">拆分报告 · ")
          .append(esc(now())).append(" · Android</div>");

        sb.append("<h2>概览</h2><div class=\"grid\">");
        card(sb, "输入文件", label, "");
        card(sb, "输入大小", humanBytes(source.length()), "");
        card(sb, "打包框架", r.framework, r.found ? "ok" : "warn");
        card(sb, "打包模式", r.mode, "");
        boolean hasOrigin = hasRole(r, "original");
        card(sb, "内嵌原始 APK", hasOrigin ? "有 ✓" : "无 ✗", hasOrigin ? "ok" : "bad");
        card(sb, "内置模块数量", String.valueOf(countRole(r, "module")), "");
        sb.append("</div>");

        sb.append("<h2>拆分结果</h2>");
        if (r.files.isEmpty()) {
            sb.append("<div class=\"note\">没有可拆出的文件。</div>");
        } else {
            sb.append("<table><tr><th>类别</th><th>文件</th><th>大小</th><th>校验</th></tr>");
            for (OutFile f : r.files) {
                sb.append("<tr><td><b>").append(esc(roleName(f.role))).append("</b></td>");
                sb.append("<td><code>").append(esc(f.name)).append("</code></td>");
                sb.append("<td>").append(humanBytes(f.size)).append("</td>");
                sb.append("<td>").append(f.crcOk
                        ? "<span class=\"ok\">CRC ✓</span>"
                        : "<span class=\"bad\">CRC ✗</span>");
                if ("original".equals(f.role) || "module".equals(f.role)) {
                    sb.append("<br>").append(f.apkValid
                            ? "<span class=\"ok\">APK 完整</span>"
                            : "<span class=\"warn\">需检查</span>");
                }
                sb.append("</td></tr>");
            }
            sb.append("</table>");
        }

        if (!r.files.isEmpty()) {
            sb.append("<h2>文件指纹（SHA-256）</h2><table><tr><th>文件</th><th>哈希</th></tr>");
            for (OutFile f : r.files) {
                sb.append("<tr><td>").append(esc(f.name)).append("</td><td><code>")
                  .append(esc(f.sha256)).append("</code></td></tr>");
            }
            sb.append("</table>");
        }

        SigInfo g = r.signature;
        if (g != null) {
            String cls = "match".equals(g.match) ? "ok"
                    : "mismatch".equals(g.match) ? "bad" : "warn";
            String txt = "match".equals(g.match) ? "一致 ✓"
                    : "mismatch".equals(g.match) ? "不一致 ✗" : "无法自动核对";
            sb.append("<h2>签名核对</h2><div class=\"grid\">");
            card(sb, "核对结论", txt, cls);
            card(sb, "还原包签名方案", g.schemes.isEmpty() ? "无签名" : joinSlash(g.schemes), "");
            card(sb, "原厂证书（config 记录）", g.expectedCn.isEmpty() ? "未记录" : g.expectedCn, "");
            sb.append("</div><div class=\"note\">").append(esc(g.reason)).append("</div>");
            if (!g.expectedSha256.isEmpty()) {
                sb.append("<table><tr><th>项</th><th>值</th></tr>");
                row(sb, "Subject", g.expectedSubject);
                row(sb, "有效期", g.expectedValidity);
                row(sb, "SHA-256", g.expectedSha256);
                sb.append("</table>");
            }
        }

        sb.append("<h2>磁盘空间</h2><div class=\"grid\">");
        card(sb, "预计写出", humanBytes(r.spaceNeeded), "");
        card(sb, "含余量", humanBytes(r.spaceRequired), "");
        card(sb, "可用空间", r.spaceAvailable < 0 ? "未探测" : humanBytes(r.spaceAvailable),
                r.spaceAvailable >= r.spaceRequired ? "ok" : "warn");
        sb.append("</div>");

        if (!r.warnings.isEmpty()) {
            sb.append("<h2>注意事项</h2>");
            for (String w : r.warnings) {
                sb.append("<div class=\"note warn\">⚠ ").append(esc(w)).append("</div>");
            }
        }

        sb.append("<div class=\"foot\">本工具仅做静态解包与文件还原，不修改、不绕过任何软件的授权或签名校验逻辑。")
          .append("请只对你有权处理的安装包使用。<br>报告生成于本地，不含任何外部资源。</div>");
        sb.append("</div></body></html>");
        return sb.toString();
    }

    private static void card(StringBuilder sb, String k, String v, String cls) {
        sb.append("<div class=\"card\"><div class=\"k\">").append(esc(k))
          .append("</div><div class=\"v ").append(cls).append("\">")
          .append(esc(v)).append("</div></div>");
    }

    private static void row(StringBuilder sb, String k, String v) {
        sb.append("<tr><td>").append(esc(k)).append("</td><td><code>")
          .append(esc(v)).append("</code></td></tr>");
    }

    private static boolean hasRole(Result r, String role) {
        for (OutFile f : r.files) if (role.equals(f.role)) return true;
        return false;
    }

    private static int countRole(Result r, String role) {
        int n = 0;
        for (OutFile f : r.files) if (role.equals(f.role)) n++;
        return n;
    }

    private static String joinSlash(List<String> parts) {
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < parts.size(); i++) {
            if (i > 0) b.append("/");
            b.append(parts.get(i));
        }
        return b.toString();
    }

    /**
     * JSON 字符串转义。RFC 8259 要求所有 U+0000–U+001F 必须转义，
     * 否则 manifest.json 不是合法 JSON（文件名里出现制表符就够了）。
     */
    static String q(String s) {
        if (s == null) return "\"\"";
        StringBuilder b = new StringBuilder(s.length() + 2);
        b.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"':  b.append("\\\""); break;
                case '\\': b.append("\\\\"); break;
                case '\n': b.append("\\n");  break;
                case '\r': b.append("\\r");  break;
                case '\t': b.append("\\t");  break;
                case '\b': b.append("\\b");  break;
                case '\f': b.append("\\f");  break;
                default:
                    if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
                    else b.append(c);
            }
        }
        return b.append('"').toString();
    }

    private static void writeText(File f, String text) throws IOException {
        f.getParentFile().mkdirs();
        OutputStream out = new FileOutputStream(f);
        try {
            out.write(text.getBytes(StandardCharsets.UTF_8));
        } finally {
            out.close();
        }
    }

    /** 签名核对结果。 */
    public static class SigInfo {
        public String match = "unknown";     // match / mismatch / unknown
        public String reason = "";
        public final List<String> schemes = new ArrayList<String>();
        public String expectedCn = "";
        public String expectedSha256 = "";
        public String expectedSubject = "";
        public String expectedValidity = "";
        public int restoredCount = 0;
        public String restoredSha256 = "";
    }

    /**
     * 核对还原出的 APK 签名与修补配置里记录的原厂证书（config.originalSignature）。
     * 只做身份比对（证书字节/指纹），不做签名验签。
     */
    private static SigInfo inspectSignature(File apk, String configHex) {
        SigInfo s = new SigInfo();
        byte[] expected = null;
        if (configHex != null && configHex.length() > 0) {
            try {
                expected = hexToBytes(configHex);
                s.expectedSha256 = sha256Hex(expected);
                X509Certificate c = parseCert(expected);
                if (c != null) {
                    s.expectedCn = cnOf(c);
                    s.expectedSubject = c.getSubjectDN().getName();
                    s.expectedValidity = c.getNotBefore() + " ~ " + c.getNotAfter();
                }
            } catch (Exception ignored) {
                expected = null;
            }
        }

        List<byte[]> certs = new ArrayList<byte[]>();
        // v1：META-INF/*.RSA|DSA|EC（PKCS#7）
        try {
            ZipFile zf = new ZipFile(apk);
            try {
                Enumeration<? extends ZipEntry> en = zf.entries();
                while (en.hasMoreElements()) {
                    ZipEntry e = en.nextElement();
                    String n = e.getName().toUpperCase();
                    if (n.startsWith("META-INF/")
                            && (n.endsWith(".RSA") || n.endsWith(".DSA") || n.endsWith(".EC"))) {
                        if (!s.schemes.contains("v1")) s.schemes.add("v1");
                        certs.addAll(pkcs7Certs(readAllBytes(zf.getInputStream(e))));
                    }
                }
            } finally {
                zf.close();
            }
        } catch (Exception ignored) {
        }

        // v2 / v3 / v3.1：APK Signing Block
        try {
            Map<Integer, byte[]> pairs = readSigningBlock(apk);
            byte[] v2 = pairs.get(0x7109871A);
            if (v2 != null) {
                s.schemes.add("v2");
                certs.addAll(v2Certs(v2));
            }
            byte[] v3 = pairs.get(0xF05368C0);
            if (v3 != null) {
                s.schemes.add("v3");
                certs.addAll(v2Certs(v3));
            }
            // v3.1 = 密钥轮换，商店分发的 App 大量在用；signed data 布局与 v3 相同
            byte[] v31 = pairs.get(0x1B93AD61);
            if (v31 != null) {
                s.schemes.add("v3.1");
                certs.addAll(v2Certs(v31));
            }
        } catch (Exception ignored) {
        }

        Set<String> seen = new HashSet<String>();
        for (byte[] der : certs) {
            String fp = sha256Hex(der);
            if (!seen.add(fp)) continue;
            s.restoredCount++;
            if (s.restoredSha256.isEmpty()) s.restoredSha256 = fp;
        }

        if (expected == null) {
            s.reason = "config.json 未记录原厂证书（originalSignature），无法核对";
        } else if (s.restoredCount == 0) {
            s.reason = "还原包内没有签名——修补器保存原版时已剥离 META-INF 与签名块，"
                    + "无法自动核对；原厂证书指纹见下，可与官方包比对";
        } else if (seen.contains(s.expectedSha256)) {
            s.match = "match";
            s.reason = "还原包签名证书与 config 记录的原厂证书一致";
        } else {
            s.match = "mismatch";
            s.reason = "还原包签名证书与 config 记录的原厂证书不一致";
        }
        return s;
    }

    private static X509Certificate parseCert(byte[] der) {
        try {
            return (X509Certificate) CertificateFactory.getInstance("X.509")
                    .generateCertificate(new ByteArrayInputStream(der));
        } catch (Exception e) {
            return null;
        }
    }

    private static List<byte[]> pkcs7Certs(byte[] data) {
        List<byte[]> out = new ArrayList<byte[]>();
        try {
            CertificateFactory cf = CertificateFactory.getInstance("X.509");
            Collection<? extends Certificate> list =
                    cf.generateCertificates(new ByteArrayInputStream(data));
            for (Certificate c : list) {
                try {
                    out.add(c.getEncoded());
                } catch (Exception ignored) {
                }
            }
        } catch (Exception ignored) {
        }
        return out;
    }

    private static String cnOf(X509Certificate c) {
        Matcher m = Pattern.compile("CN=([^,]+)").matcher(c.getSubjectDN().getName());
        return m.find() ? m.group(1) : "";
    }

    private static byte[] readAllBytes(java.io.InputStream in) throws IOException {
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = in.read(buf)) > 0) bos.write(buf, 0, n);
        in.close();
        return bos.toByteArray();
    }

    private static byte[] hexToBytes(String s) {
        int n = s.length() / 2;
        byte[] out = new byte[n];
        for (int i = 0; i < n; i++) {
            out[i] = (byte) Integer.parseInt(s.substring(i * 2, i * 2 + 2), 16);
        }
        return out;
    }

    private static String sha256Hex(byte[] data) {
        try {
            byte[] d = MessageDigest.getInstance("SHA-256").digest(data);
            StringBuilder sb = new StringBuilder(d.length * 2);
            for (byte b : d) {
                sb.append(Character.forDigit((b >> 4) & 0xF, 16))
                  .append(Character.forDigit(b & 0xF, 16));
            }
            return sb.toString();
        } catch (Exception e) {
            return "";
        }
    }

    /** 读 APK Signing Block（中央目录与 EOCD 之间），返回 {pair_id: value}。 */
    private static Map<Integer, byte[]> readSigningBlock(File apk) throws IOException {
        Map<Integer, byte[]> pairs = new LinkedHashMap<Integer, byte[]>();
        long size = apk.length();
        int span = (int) Math.min(size, 1 << 20);
        byte[] tail = new byte[span];
        RandomAccessFile raf = new RandomAccessFile(apk, "r");
        try {
            raf.seek(size - span);
            raf.readFully(tail);
        } finally {
            raf.close();
        }
        byte[] magic = "APK Sig Block 42".getBytes(StandardCharsets.US_ASCII);
        int idx = lastIndexOf(tail, magic);
        if (idx < 8) return pairs;
        long size2 = leLong(tail, idx - 8);
        long startL = idx + 16L - size2 - 8L;
        if (startL < 0 || startL >= tail.length) return pairs;
        int end = idx + 16;
        int pos = (int) startL + 8;
        while (pos + 12 <= end - 8) {
            long ln = leLong(tail, pos);
            if (ln < 4 || pos + 8 + ln > end) break;
            int pid = leInt(tail, pos + 8);
            byte[] val = new byte[(int) ln - 4];
            System.arraycopy(tail, pos + 12, val, 0, val.length);
            pairs.put(pid, val);
            pos += 8 + (int) ln;
        }
        return pairs;
    }

    private static int lastIndexOf(byte[] hay, byte[] needle) {
        outer:
        for (int i = hay.length - needle.length; i >= 0; i--) {
            for (int j = 0; j < needle.length; j++) {
                if (hay[i + j] != needle[j]) continue outer;
            }
            return i;
        }
        return -1;
    }

    private static long leLong(byte[] b, int p) {
        long v = 0;
        for (int i = 7; i >= 0; i--) v = (v << 8) | (b[p + i] & 0xFFL);
        return v;
    }

    private static int leInt(byte[] b, int p) {
        return (b[p] & 0xFF) | ((b[p + 1] & 0xFF) << 8)
                | ((b[p + 2] & 0xFF) << 16) | ((b[p + 3] & 0xFF) << 24);
    }

    /** 读一个 uint32 小端长度前缀的块。 */
    private static byte[] lp(byte[] data, int[] pos) throws IOException {
        int p = pos[0];
        if (p + 4 > data.length) throw new IOException("长度前缀截断");
        int n = leInt(data, p);
        if (n < 0 || p + 4 + n > data.length) throw new IOException("长度前缀超出范围");
        byte[] out = new byte[n];
        System.arraycopy(data, p + 4, out, 0, n);
        pos[0] = p + 4 + n;
        return out;
    }

    /**
     * 解析 v2 / v3 / v3.1 签名块的 signers → signed data → certificates。
     * 三者的 signed data 布局相同（digests、certificates、附加属性）；
     * v3/v3.1 的 minSdk/maxSdk 在 signed data **之后**，不要在这里偏移。
     */
    private static List<byte[]> v2Certs(byte[] value) throws IOException {
        List<byte[]> out = new ArrayList<byte[]>();
        byte[] signers = lp(value, new int[]{0});
        int p = 0;
        while (p < signers.length) {
            int[] r = {p};
            byte[] signer = lp(signers, r);
            p = r[0];
            int[] sp = {0};
            byte[] signed = lp(signer, sp);
            // 偏移必须相对 signed 自己算，不能复用读 signer 时的游标
            int[] d = {0};
            lp(signed, d);                        // digests
            byte[] certSeq = lp(signed, d);       // certificates
            int c = 0;
            while (c < certSeq.length) {
                int[] cp = {c};
                out.add(lp(certSeq, cp));
                c = cp[0];
            }
        }
        return out;
    }

    /** 净化 ZIP 条目里的相对路径；返回 null 表示可疑、必须跳过（防 Zip Slip）。 */
    static String safeRel(String rel) {
        if (rel == null || rel.isEmpty()) return null;
        String r = rel.replace('\\', '/');
        if (r.startsWith("/")) return null;                                  // 绝对路径 / UNC
        if (r.length() >= 2 && Character.isLetter(r.charAt(0)) && r.charAt(1) == ':') {
            return null;                                                     // Windows 盘符
        }
        for (String seg : r.split("/", -1)) {
            if (seg.isEmpty() || seg.equals(".") || seg.equals("..")) return null;
            for (int i = 0; i < seg.length(); i++) {
                if (seg.charAt(i) < 32) return null;                         // 控制字符
            }
            if (!seg.equals(seg.trim())) return null;                        // 尾部空格/点会被 Windows 截断
        }
        return r;
    }

    /** 用规范路径复核 dest 确实落在 base 内（净化之外的第二道保险）。 */
    private static boolean insideDir(File base, File dest) {
        try {
            String b = base.getCanonicalPath();
            String d = dest.getCanonicalPath();
            return d.equals(b) || d.startsWith(b + File.separator);
        } catch (IOException e) {
            return false;
        }
    }

    private static void deleteRecursively(File f) {
        if (f == null || !f.exists()) return;
        if (f.isDirectory()) {
            File[] kids = f.listFiles();
            if (kids != null) for (File k : kids) deleteRecursively(k);
        }
        f.delete();
    }

    // ---------------------------------------------------------------------
    // 桌面 JVM 自测入口（Android 端不调用）
    // ---------------------------------------------------------------------
    public static void main(String[] args) {
        if (args.length < 2) {
            System.out.println("用法: java top.nkbe.splitpatch.SplitCore <input> <outdir> [--injected] [--full-manifest] [--report]");
            return;
        }
        Progress cb = new Progress() {
            public void on(String text, int percent) {
                if (!text.isEmpty()) System.out.println("[" + percent + "%] " + text);
            }
            public void log(String msg) { System.out.println(msg); }
        };
        Options opt = new Options();
        for (int i = 2; i < args.length; i++) {
            if ("--injected".equals(args[i])) opt.exportInjected = true;
            if ("--full-manifest".equals(args[i])) opt.fullManifest = true;
            if ("--report".equals(args[i])) opt.makeReport = true;
        }
        try {
            Result r = split(new File(args[0]), new File(args[1]), opt, cb);
            System.out.println("\n=== 结果 ===");
            for (OutFile f : r.files) {
                System.out.println("  [" + f.role + "] " + f.name + "  " + f.size
                        + " bytes  CRC=" + f.crcOk + "  APK=" + f.apkValid
                        + "  entries=" + f.entries + "  sha256=" + f.sha256);
            }
            System.out.println("  warnings: " + r.warnings);
        } catch (Exception e) {
            System.out.println("失败：" + e);
            e.printStackTrace(System.out);
        }
    }
}
