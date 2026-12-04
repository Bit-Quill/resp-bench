package fanout;

import java.io.BufferedInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.atomic.AtomicLong;
import org.HdrHistogram.Histogram;

/**
 * Cluster fanout benchmark: GLIDE Java vs Lettuce, Jedis, Redisson (one engine per jar).
 *
 * <p>Each of T worker threads loops: pick N random keys (spread over all slots), issue them, wait
 * for all replies, record the whole fanout as one request latency. --rate=R makes it an open loop
 * (fixed intended start times, latency from the intended start: no coordinated omission).
 *
 * <p>Output lines: RESULT (json), CONFIG (json), HDR (percentile distribution, ms), THREADS
 * (per-thread-group CPU), SERVER_CPU_CORES (per node host:port, from INFO cpu), ERRORS.
 *
 * <p>--tls connects every client (and the INFO side channel) with TLS; --standalone uses each
 * library's non-cluster client against the first --hosts address.
 */
public final class Main {
    static final Map<String, String> A = new HashMap<>();

    static String s(String k, String d) {
        return A.getOrDefault(k, d);
    }

    static int i(String k, int d) {
        return Integer.parseInt(s(k, Integer.toString(d)));
    }

    /** --tls: every client and the INFO side channel connect with TLS. */
    static boolean TLS = false;

    /** --standalone: non-cluster client against the first --hosts address (no cross-node fanout). */
    static boolean STANDALONE = false;

    static volatile int phase = 0; // 0 warmup, 1 measure, 2 stop
    static final ConcurrentHashMap<String, AtomicLong> ERRORS = new ConcurrentHashMap<>();

    static void err(Throwable t) {
        Throwable c = t;
        while (c.getCause() != null && c != c.getCause()) c = c.getCause();
        String m = c.getClass().getSimpleName() + ": " + String.valueOf(c.getMessage());
        if (m.length() > 120) m = m.substring(0, 120);
        m = m.replace('"', '\'').replace('\\', '/');
        ERRORS.computeIfAbsent(m, x -> new AtomicLong()).incrementAndGet();
    }

    // ---------------- CPU accounting from /proc ----------------
    static long[] procTicks(Path stat) {
        try {
            String st = Files.readString(stat);
            int rp = st.lastIndexOf(')');
            String[] f = st.substring(rp + 2).split(" ");
            // fields after ')': index 0 = state(3); utime = field 14 -> idx 11; stime 15 -> idx 12
            return new long[] {Long.parseLong(f[11]), Long.parseLong(f[12])};
        } catch (Exception e) {
            return null;
        }
    }

    static String comm(Path taskDir) {
        try {
            return Files.readString(taskDir.resolve("comm")).trim();
        } catch (Exception e) {
            return "?";
        }
    }

    static Map<String, long[]> threadTicks() {
        Map<String, long[]> m = new HashMap<>();
        try (var ds = Files.newDirectoryStream(Path.of("/proc/self/task"))) {
            for (Path t : ds) {
                long[] v = procTicks(t.resolve("stat"));
                if (v != null) m.put(t.getFileName() + "|" + comm(t), v);
            }
        } catch (Exception e) {
            // ignore
        }
        return m;
    }

    static String group(String name) {
        return name.replaceAll("[0-9]+$", "").replaceAll("#$", "").replaceAll("-$", "").replaceAll("[0-9]+$", "").replaceAll("-$", "");
    }

    public static void main(String[] argv) throws Exception {
        for (String a : argv) {
            if (!a.startsWith("--")) continue;
            int eq = a.indexOf('=');
            if (eq < 0) A.put(a.substring(2), "true");
            else A.put(a.substring(2, eq), a.substring(eq + 1));
        }
        TLS = A.containsKey("tls");
        STANDALONE = A.containsKey("standalone");
        String clientName = s("client", "glide");
        String mode = s("mode", "individual");
        int threads = i("threads", 24);
        int fanout = i("fanout", 1);
        int cap = i("cap", 0);
        int nKeys = i("keys", 4_000_000);
        int warm = i("warmup", 30);
        int dur = i("duration", 60);
        int nClients = i("clients", 1);
        int valueSize = i("value-size", 512);
        double rate = Double.parseDouble(s("rate", "0"));
        List<String[]> addrs = new ArrayList<>();
        for (String h : s("hosts", "127.0.0.1:7100,127.0.0.1:7101,127.0.0.1:7102").split(","))
            addrs.add(h.split(":"));
        String serverIp = addrs.get(0)[0];

        if (A.containsKey("prefill")) {
            Class.forName("fanout.LettuceEngine")
                    .getMethod("prefill", List.class, int.class, int.class)
                    .invoke(null, addrs, nKeys, valueSize);
            return;
        }

        Engine eng = Engine.create(clientName, addrs, nClients, mode, cap);

        // sanity: one fanout request must return without error
        String[] probe = new String[Math.max(1, fanout)];
        for (int k = 0; k < probe.length; k++) probe[k] = "k:" + k;
        int pe = eng.request(0, probe);
        System.out.println("probe errors=" + pe + " " + ERRORS);
        ERRORS.clear();

        Histogram[] hs = new Histogram[threads];
        long[] reqs = new long[threads];
        long[] errs = new long[threads];
        Thread[] ts = new Thread[threads];
        for (int t = 0; t < threads; t++) {
            final int tid = t;
            hs[t] = new Histogram(60_000_000_000L, 3);
            ts[t] =
                    new Thread(
                            () -> {
                                ThreadLocalRandom r = ThreadLocalRandom.current();
                                String[] keys = new String[fanout];
                                Histogram h = hs[tid];
                                long n = 0, e = 0;
                                long intervalNs = rate > 0 ? (long) (1e9 * threads / rate) : 0;
                                long next = System.nanoTime() + (intervalNs > 0 ? r.nextLong(intervalNs) : 0);
                                while (phase < 2) {
                                    for (int k = 0; k < fanout; k++) keys[k] = "k:" + r.nextInt(nKeys);
                                    int ph = phase;
                                    long t0;
                                    if (intervalNs > 0) {
                                        long now;
                                        while ((now = System.nanoTime()) < next)
                                            java.util.concurrent.locks.LockSupport.parkNanos(next - now);
                                        t0 = next;
                                        next += intervalNs;
                                    } else t0 = System.nanoTime();
                                    int er;
                                    try {
                                        er = eng.request(tid, keys);
                                    } catch (Exception ex) {
                                        err(ex);
                                        er = 1;
                                    }
                                    long dt = System.nanoTime() - t0;
                                    if (ph == 1 && phase == 1) {
                                        h.recordValue(Math.min(dt, 59_000_000_000L));
                                        n++;
                                        e += er;
                                    }
                                }
                                reqs[tid] = n;
                                errs[tid] = e;
                            },
                            "bench-" + t);
            ts[t].start();
        }
        Thread.sleep(warm * 1000L);
        ERRORS.clear();
        // server nodes for INFO cpu/stats: --server-nodes=h:p,..., else every node CLUSTER NODES lists
        // (cluster mode) or the --hosts addresses (standalone)
        String[] nodes = A.containsKey("server-nodes") ? s("server-nodes", "").split(",") : discoverNodes(addrs);
        double[] sc0 = serverCpu(nodes);
        long[] cmds0 = serverCmds(nodes);
        Path self = Path.of("/proc/self/stat");
        long[] c0 = procTicks(self);
        Map<String, long[]> th0 = threadTicks();
        long w0 = System.nanoTime();
        String winStart = java.time.Instant.now().truncatedTo(java.time.temporal.ChronoUnit.SECONDS).toString();
        phase = 1;
        Thread.sleep(dur * 1000L);
        long w1 = System.nanoTime();
        String winEnd = java.time.Instant.now().truncatedTo(java.time.temporal.ChronoUnit.SECONDS).toString();
        long[] c1 = procTicks(self);
        Map<String, long[]> th1 = threadTicks();
        phase = 2;
        double[] sc1 = serverCpu(nodes);
        long[] cmds1 = serverCmds(nodes);
        for (Thread t : ts) t.join(30_000);
        double secs = (w1 - w0) / 1e9;

        Histogram all = new Histogram(60_000_000_000L, 3);
        long n = 0, e = 0;
        for (int t = 0; t < threads; t++) {
            all.add(hs[t]);
            n += reqs[t];
            e += errs[t];
        }
        double hz = 100.0;
        double cpuSec = ((c1[0] - c0[0]) + (c1[1] - c0[1])) / hz;
        double userSec = (c1[0] - c0[0]) / hz;
        double cores = cpuSec / secs;
        double rps = n / secs;
        double cmdps = rps * fanout;

        Map<String, double[]> grp = new TreeMap<>();
        for (var en : th1.entrySet()) {
            long[] a0 = th0.get(en.getKey());
            long d = en.getValue()[0] + en.getValue()[1] - (a0 == null ? 0 : a0[0] + a0[1]);
            String g = group(en.getKey().substring(en.getKey().indexOf('|') + 1));
            double c = d / hz / secs;
            double[] v = grp.computeIfAbsent(g, x -> new double[3]);
            v[0] += c;
            v[1] = Math.max(v[1], c);
            v[2] += 1;
        }
        StringBuilder tsb = new StringBuilder();
        grp.entrySet().stream()
                .filter(x -> x.getValue()[0] >= 0.02)
                .sorted((x, y) -> Double.compare(y.getValue()[0], x.getValue()[0]))
                .forEach(
                        x ->
                                tsb.append(
                                        String.format(
                                                "%s{n=%d,sum=%.2f,max=%.2f} ",
                                                x.getKey(), (int) x.getValue()[2], x.getValue()[0], x.getValue()[1])));

        long srvCmds = 0;
        for (int k = 0; k < nodes.length; k++) if (cmds0[k] >= 0 && cmds1[k] >= 0) srvCmds += cmds1[k] - cmds0[k];

        String label = s("label", "");
        String line =
                String.format(
                        "{\"label\":\"%s\",\"rate\":%.0f,\"client\":\"%s\",\"mode\":\"%s\",\"cap\":%d,\"fanout\":%d,\"threads\":%d,\"clients\":%d,"
                                + "\"warmup_s\":%d,\"secs\":%.1f,\"requests\":%d,\"rps\":%.0f,\"cmdps\":%.0f,\"errors\":%d,"
                                + "\"p50_us\":%.1f,\"p75_us\":%.1f,\"p90_us\":%.1f,\"p99_us\":%.1f,\"p999_us\":%.1f,\"p9999_us\":%.1f,\"max_us\":%.1f,\"mean_us\":%.1f,"
                                + "\"cpu_cores\":%.3f,\"user_cores\":%.3f,\"us_per_req\":%.2f,\"us_per_cmd\":%.3f,\"server_cmds_per_s\":%.0f,"
                                + "\"tls\":%b,\"topology\":\"%s\",\"window_start_utc\":\"%s\",\"window_end_utc\":\"%s\",\"server_nodes\":%d,"
                                + "\"versions\":\"%s\"}",
                        label, rate, clientName, mode, cap, fanout, threads, nClients, warm, secs, n, rps, cmdps, e,
                        all.getValueAtPercentile(50) / 1e3, all.getValueAtPercentile(75) / 1e3, all.getValueAtPercentile(90) / 1e3,
                        all.getValueAtPercentile(99) / 1e3, all.getValueAtPercentile(99.9) / 1e3,
                        all.getValueAtPercentile(99.99) / 1e3, all.getMaxValue() / 1e3, all.getMean() / 1e3,
                        cores, userSec / secs, cpuSec * 1e6 / Math.max(1, n), cpuSec * 1e6 / Math.max(1, n * fanout),
                        srvCmds / secs, TLS, STANDALONE ? "standalone" : "cluster", winStart, winEnd, nodes.length, versions());
        System.out.println("RESULT " + line);
        System.out.println("CONFIG {" + eng.config() + "}");
        double[] pcts = {0, 10, 20, 30, 40, 50, 60, 70, 75, 80, 85, 90, 92.5, 95, 96, 97, 97.5, 98, 98.5, 99, 99.25, 99.5,
            99.75, 99.9, 99.95, 99.99, 99.995, 99.999, 100};
        StringBuilder hb = new StringBuilder("[");
        for (int k = 0; k < pcts.length; k++)
            hb.append(k > 0 ? "," : "")
                    .append(String.format("[%s,%.4f]", pcts[k], (pcts[k] >= 100 ? all.getMaxValue() : all.getValueAtPercentile(pcts[k])) / 1e6));
        System.out.println("HDR " + hb.append("]"));
        System.out.println("THREADS " + tsb);
        StringBuilder ssb = new StringBuilder();
        for (int k = 0; k < nodes.length; k++)
            ssb.append(String.format("%s=%.2f ", nodes[k], (sc1[k] - sc0[k]) / secs));
        System.out.println("SERVER_CPU_CORES " + ssb);
        StringBuilder eb = new StringBuilder("{");
        ERRORS.forEach((k, v) -> eb.append(eb.length() > 1 ? "," : "").append('"').append(k).append("\":").append(v.get()));
        System.out.println("ERRORS " + eb.append("}"));
        try {
            eng.close();
        } catch (Exception ex) {
            // ignore
        }
        System.exit(0);
    }

    /** RESP request with a bulk-string reply (INFO, CLUSTER NODES) over one plain or TLS socket. */
    static String command(String hp, String... args) {
        String[] a = hp.split(":");
        try (Socket raw = new Socket()) {
            raw.connect(new InetSocketAddress(a[0], Integer.parseInt(a[1])), 2000);
            raw.setSoTimeout(2000);
            Socket so = TLS
                    ? ((javax.net.ssl.SSLSocketFactory) javax.net.ssl.SSLSocketFactory.getDefault())
                            .createSocket(raw, a[0], Integer.parseInt(a[1]), true)
                    : raw;
            StringBuilder req = new StringBuilder("*" + args.length + "\r\n");
            for (String x : args) req.append('$').append(x.length()).append("\r\n").append(x).append("\r\n");
            OutputStream os = so.getOutputStream();
            os.write(req.toString().getBytes(StandardCharsets.US_ASCII));
            os.flush();
            InputStream in = new BufferedInputStream(so.getInputStream());
            StringBuilder hdr = new StringBuilder();
            int ch;
            while ((ch = in.read()) != '\n' && ch >= 0) hdr.append((char) ch);
            String h = hdr.toString().trim();
            if (!h.startsWith("$") && !h.startsWith("=")) return "";
            int len = Integer.parseInt(h.substring(1));
            return new String(in.readNBytes(len), StandardCharsets.US_ASCII);
        } catch (Exception e) {
            return "";
        }
    }

    /** Every node (primaries and replicas) from CLUSTER NODES on the first seed; falls back to the seeds. */
    static String[] discoverNodes(List<String[]> addrs) {
        List<String> out = new ArrayList<>();
        if (!STANDALONE) {
            String cn = command(addrs.get(0)[0] + ":" + addrs.get(0)[1], "CLUSTER", "NODES");
            for (String l : cn.split("\r?\n")) {
                String[] f = l.trim().split(" ");
                if (f.length < 3 || f[2].contains("fail") || f[2].contains("noaddr")) continue;
                String ep = f[1];
                int at = ep.indexOf('@');
                String ipPort = at >= 0 ? ep.substring(0, at) : ep;
                int comma = ep.indexOf(',');
                String host = comma >= 0 ? ep.substring(comma + 1) : null;
                int colon = ipPort.lastIndexOf(':');
                String ip = ipPort.substring(0, colon);
                String port = ipPort.substring(colon + 1);
                if (ip.isEmpty() && host != null) ip = host;
                if (!ip.isEmpty()) out.add(ip + ":" + port);
            }
        }
        if (out.isEmpty()) for (String[] a : addrs) out.add(a[0] + ":" + a[1]);
        java.util.Collections.sort(out);
        return out.toArray(new String[0]);
    }

    /** One plain RESP INFO request over a socket (no client library, so every engine jar reads it the same way). */
    static String info(String hp, String section) {
        String[] a = hp.split(":");
        try (Socket raw = new Socket()) {
            raw.connect(new InetSocketAddress(a[0], Integer.parseInt(a[1])), 2000);
            raw.setSoTimeout(2000);
            Socket so = TLS
                    ? ((javax.net.ssl.SSLSocketFactory) javax.net.ssl.SSLSocketFactory.getDefault())
                            .createSocket(raw, a[0], Integer.parseInt(a[1]), true)
                    : raw;
            OutputStream os = so.getOutputStream();
            os.write(("*2\r\n$4\r\nINFO\r\n$" + section.length() + "\r\n" + section + "\r\n").getBytes(StandardCharsets.US_ASCII));
            os.flush();
            InputStream in = new BufferedInputStream(so.getInputStream());
            StringBuilder hdr = new StringBuilder();
            int ch;
            while ((ch = in.read()) != '\n' && ch >= 0) hdr.append((char) ch);
            int len = Integer.parseInt(hdr.toString().trim().substring(1));
            byte[] body = in.readNBytes(len);
            return new String(body, StandardCharsets.US_ASCII);
        } catch (Exception e) {
            return "";
        }
    }

    static double[] serverCpu(String[] nodes) {
        double[] r = new double[nodes.length];
        for (int k = 0; k < nodes.length; k++) {
            String inf = info(nodes[k], "cpu");
            if (inf.isEmpty()) r[k] = Double.NaN;
            for (String l : inf.split("\r?\n"))
                if (l.startsWith("used_cpu_sys:") || l.startsWith("used_cpu_user:"))
                    r[k] += Double.parseDouble(l.substring(l.indexOf(':') + 1).trim());
        }
        return r;
    }

    static long[] serverCmds(String[] nodes) {
        long[] r = new long[nodes.length];
        for (int k = 0; k < nodes.length; k++) {
            r[k] = -1;
            for (String l : info(nodes[k], "stats").split("\r?\n"))
                if (l.startsWith("total_commands_processed:")) r[k] = Long.parseLong(l.substring(l.indexOf(':') + 1).trim());
        }
        return r;
    }

    static String versions() {
        java.util.Properties p = new java.util.Properties();
        try (var in = Main.class.getResourceAsStream("/fanout-versions.properties")) {
            if (in != null) p.load(in);
        } catch (Exception e) {
            // ignore
        }
        return "client=" + p.getProperty("client") + " client_version=" + p.getProperty("client.version")
                + " jdk=" + System.getProperty("java.version")
                + " cpus=" + Runtime.getRuntime().availableProcessors();
    }
}
