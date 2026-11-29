package top.nkbe.splitpatch;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * 导出阶段的进度回调自检（纯 JVM，不需要真机）。
 *
 * 之前导出固定停在 96%，大文件看起来像卡死。这里直接喂 100 MB 给 copyStream，
 * 检查回调次数、文本里的 MB 计数、以及百分比是否从 96 走到 100。
 *
 * 编译（需要 android.jar，因为 MainActivity 依赖 Android API）：
 *   javac -encoding UTF-8 -cp "%ANDROID_HOME%/platforms/android-35/android.jar" \
 *         -d build/classes Android/app/java/top/nkbe/splitpatch/*.java \
 *         scripts/java_smoke/top/nkbe/splitpatch/CopyProgress.java
 * 运行：
 *   java -cp "build/classes;%ANDROID_HOME%/platforms/android-35/android.jar" \
 *        top.nkbe.splitpatch.CopyProgress
 */
public class CopyProgress {

    public static void main(String[] args) throws Exception {
        final int mb = 100;
        byte[] payload = new byte[mb << 20];
        for (int i = 0; i < payload.length; i += 4096) payload[i] = (byte) i;  // 避免全零被优化

        final List<String> texts = new ArrayList<String>();
        final List<Integer> pcts = new ArrayList<Integer>();
        SplitCore.Progress cb = new SplitCore.Progress() {
            public void on(String text, int percent) {
                texts.add(text);
                pcts.add(percent);
            }
            public void log(String msg) { }
        };

        ByteArrayOutputStream sink = new ByteArrayOutputStream(payload.length);
        MainActivity.copyStream(new ByteArrayInputStream(payload), sink, cb,
                "正在保存 demo.apk", 0, payload.length);

        boolean ok = true;
        if (sink.size() != payload.length) {
            System.out.println("  ✗ 写出字节不符：" + sink.size());
            ok = false;
        }
        if (texts.isEmpty()) {
            System.out.println("  ✗ 没有任何进度回调");
            ok = false;
        } else {
            String first = texts.get(0);
            String last = texts.get(texts.size() - 1);
            System.out.println("回调次数：" + texts.size());
            System.out.println("首次：" + first + "  (" + pcts.get(0) + "%)");
            System.out.println("末次：" + last + "  (" + pcts.get(pcts.size() - 1) + "%)");
            if (first.indexOf("MB") < 0) { System.out.println("  ✗ 文案里没有 MB 计数"); ok = false; }
            if (!last.contains(mb + " / " + mb + " MB")) {
                System.out.println("  ✗ 末次文案不是满量：" + last);
                ok = false;
            }
            if (pcts.get(pcts.size() - 1) != 100) {
                System.out.println("  ✗ 收尾没有 100%：" + pcts.get(pcts.size() - 1));
                ok = false;
            }
            if (pcts.get(0) < 96 || pcts.get(pcts.size() - 1) > 100) {
                System.out.println("  ✗ 百分比越界");
                ok = false;
            }
            // 100MB / 8MB 一步 → 至少十几次回调，且百分比有递进
            if (texts.size() < 10) { System.out.println("  ✗ 回调太稀"); ok = false; }
            boolean rising = true;
            for (int i = 1; i < pcts.size(); i++) {
                if (pcts.get(i) < pcts.get(i - 1)) rising = false;
            }
            if (!rising) { System.out.println("  ✗ 百分比回退"); ok = false; }
        }

        // 小文件：不该刷屏，也不该报错
        final int[] smallCalls = {0};
        SplitCore.Progress quiet = new SplitCore.Progress() {
            public void on(String text, int percent) { smallCalls[0]++; }
            public void log(String msg) { }
        };
        MainActivity.copyStream(new ByteArrayInputStream(new byte[1024]),
                new ByteArrayOutputStream(), quiet, "正在保存 tiny.apk", 0, 1024);
        if (smallCalls[0] > 2) { System.out.println("  ✗ 小文件回调过多：" + smallCalls[0]); ok = false; }

        System.out.println(ok ? "COPY PROGRESS OK" : "COPY PROGRESS FAILED");
        if (!ok) System.exit(1);
    }
}
