package fanout;

import io.lettuce.core.KeyValue;
import io.lettuce.core.RedisClient;
import io.lettuce.core.RedisFuture;
import io.lettuce.core.RedisURI;
import io.lettuce.core.SslVerifyMode;
import io.lettuce.core.api.StatefulConnection;
import io.lettuce.core.api.StatefulRedisConnection;
import io.lettuce.core.api.async.RedisStringAsyncCommands;
import io.lettuce.core.cluster.ClusterClientOptions;
import io.lettuce.core.cluster.RedisClusterClient;
import io.lettuce.core.cluster.api.StatefulRedisClusterConnection;
import io.lettuce.core.codec.StringCodec;
import io.lettuce.core.dynamic.Commands;
import io.lettuce.core.dynamic.RedisCommandFactory;
import io.lettuce.core.dynamic.annotation.Command;
import io.lettuce.core.dynamic.batch.BatchSize;
import io.lettuce.core.dynamic.batch.CommandBatching;
import io.lettuce.core.resource.ClientResources;
import io.lettuce.core.resource.DefaultClientResources;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Lettuce: one RedisClusterClient (RedisClient with --standalone) + one shared connection (async
 * API), read from primary (Lettuce default). Modes: individual, autoflush (setAutoFlushCommands(false),
 * the calling thread flushes every cap commands), batchsize (@BatchSize(cap) command interface), mget.
 * --tls connects with SSL; --tls-verify=full|ca|none picks the peer verification (default full).
 */
public final class LettuceEngine implements Engine {
    interface BGet extends Commands {
        @Command("GET")
        RedisFuture<String> get(String key);

        @Command("GET")
        RedisFuture<String> get(String key, CommandBatching b);
    }

    @BatchSize(16)
    interface B16 extends BGet {}

    @BatchSize(32)
    interface B32 extends BGet {}

    @BatchSize(50)
    interface B50 extends BGet {}

    final ClientResources res;
    final RedisClusterClient client;
    final RedisClient sclient;
    final StatefulConnection<String, String>[] conns;
    final RedisStringAsyncCommands<String, String>[] async;
    final BGet[] batchers;
    final String mode;
    final int cap;

    static RedisURI uri(String[] a) {
        RedisURI.Builder b = RedisURI.builder().withHost(a[0]).withPort(Integer.parseInt(a[1]));
        b.withTimeout(Duration.ofMillis(Main.i("timeout-ms", 1000) > 0 ? Main.i("timeout-ms", 1000) : 1000));
        if (Main.TLS) {
            b.withSsl(true);
            b.withVerifyPeer(
                    switch (Main.s("tls-verify", "full")) {
                        case "none" -> SslVerifyMode.NONE;
                        case "ca" -> SslVerifyMode.CA;
                        default -> SslVerifyMode.FULL;
                    });
        }
        return b.build();
    }

    @SuppressWarnings("unchecked")
    public LettuceEngine(List<String[]> addrs, int nClients, String mode, int cap) {
        this.mode = mode;
        this.cap = cap;
        var rb = DefaultClientResources.builder();
        if (Main.A.containsKey("lettuce-io")) rb.ioThreadPoolSize(Main.i("lettuce-io", 4));
        res = rb.build();
        List<RedisURI> uris = new ArrayList<>();
        for (String[] a : addrs) uris.add(uri(a));
        if (Main.STANDALONE) {
            client = null;
            sclient = RedisClient.create(res, uris.get(0));
        } else {
            sclient = null;
            client = RedisClusterClient.create(res, uris);
            client.setOptions(ClusterClientOptions.builder().build());
        }
        conns = new StatefulConnection[nClients];
        async = new RedisStringAsyncCommands[nClients];
        batchers = new BGet[nClients];
        for (int c = 0; c < nClients; c++) {
            if (Main.STANDALONE) {
                StatefulRedisConnection<String, String> sc = sclient.connect(StringCodec.UTF8);
                conns[c] = sc;
                async[c] = sc.async();
            } else {
                StatefulRedisClusterConnection<String, String> cc = client.connect(StringCodec.UTF8);
                conns[c] = cc;
                async[c] = cc.async();
            }
            if (mode.equals("autoflush")) conns[c].setAutoFlushCommands(false);
            if (mode.equals("batchsize")) {
                RedisCommandFactory f = new RedisCommandFactory(conns[c]);
                batchers[c] =
                        switch (cap) {
                            case 16 -> f.getCommands(B16.class);
                            case 32 -> f.getCommands(B32.class);
                            case 50 -> f.getCommands(B50.class);
                            default -> throw new IllegalArgumentException("batchsize cap 16/32/50");
                        };
            }
        }
    }

    public String config() {
        return String.format(
                "\"timeout_ms\":%d,\"readFrom\":\"UPSTREAM(default)\",\"connections\":%d,\"io_threads\":%d,\"batch_mode\":\"%s\",\"batch_cap\":%d,"
                        + "\"ssl\":%b,\"verify_peer\":\"%s\",\"client_class\":\"%s\"",
                Main.i("timeout-ms", 1000), conns.length, res.ioThreadPoolSize(), mode, cap, Main.TLS,
                Main.TLS ? Main.s("tls-verify", "full") : "-", Main.STANDALONE ? "RedisClient" : "RedisClusterClient");
    }

    public int request(int tid, String[] keys) throws Exception {
        int ci = tid % conns.length;
        RedisStringAsyncCommands<String, String> as = async[ci];
        int errs = 0;
        switch (mode) {
            case "individual":
            case "autoflush": {
                boolean manual = mode.equals("autoflush");
                int c = cap <= 0 ? keys.length : cap;
                @SuppressWarnings("unchecked")
                RedisFuture<String>[] fs = new RedisFuture[keys.length];
                for (int k = 0; k < keys.length; k++) {
                    fs[k] = as.get(keys[k]);
                    if (manual && ((k + 1) % c == 0 || k + 1 == keys.length)) conns[ci].flushCommands();
                }
                for (RedisFuture<String> f : fs) {
                    try {
                        f.get();
                    } catch (Exception e) {
                        Main.err(e);
                        errs++;
                    }
                }
                return errs;
            }
            case "batchsize": {
                // queue N GETs on the shared @BatchSize(cap) interface; force a flush on the last one so
                // a request never waits for other threads' commands
                BGet b = batchers[ci];
                @SuppressWarnings("unchecked")
                RedisFuture<String>[] fs = new RedisFuture[keys.length];
                for (int k = 0; k < keys.length; k++)
                    fs[k] = k + 1 == keys.length ? b.get(keys[k], CommandBatching.flush()) : b.get(keys[k]);
                for (RedisFuture<String> f : fs) {
                    try {
                        f.get();
                    } catch (Exception e) {
                        Main.err(e);
                        errs++;
                    }
                }
                return errs;
            }
            case "mget": {
                try {
                    List<KeyValue<String, String>> r = as.mget(keys).get();
                    if (r.size() != keys.length) errs++;
                } catch (Exception e) {
                    Main.err(e);
                    errs++;
                }
                return errs;
            }
            default:
                throw new IllegalArgumentException("lettuce mode " + mode);
        }
    }

    public void close() {
        for (var c : conns) c.close();
        if (client != null) client.shutdown();
        if (sclient != null) sclient.shutdown();
        res.shutdown();
    }

    /** SET k:0..k:(n-1) to a value of valueSize bytes, pipelined, 8 threads (cluster or --standalone, --tls). */
    public static void prefill(List<String[]> addrs, int nKeys, int valueSize) throws Exception {
        List<RedisURI> uris = new ArrayList<>();
        for (String[] a : addrs) uris.add(uri(a));
        RedisClusterClient client = Main.STANDALONE ? null : RedisClusterClient.create(uris);
        RedisClient sclient = Main.STANDALONE ? RedisClient.create(uris.get(0)) : null;
        String value = "v".repeat(valueSize);
        int nt = 8;
        Thread[] ts = new Thread[nt];
        long t0 = System.nanoTime();
        AtomicLong done = new AtomicLong();
        for (int t = 0; t < nt; t++) {
            final int tid = t;
            ts[t] =
                    new Thread(
                            () -> {
                                StatefulConnection<String, String> conn;
                                RedisStringAsyncCommands<String, String> as;
                                if (sclient != null) {
                                    var sc = sclient.connect(StringCodec.UTF8);
                                    conn = sc;
                                    as = sc.async();
                                } else {
                                    var cc = client.connect(StringCodec.UTF8);
                                    conn = cc;
                                    as = cc.async();
                                }
                                conn.setAutoFlushCommands(false);
                                List<RedisFuture<String>> fs = new ArrayList<>();
                                for (int k = tid; k < nKeys; k += nt) {
                                    fs.add(as.set("k:" + k, value));
                                    if (fs.size() == 2000) {
                                        conn.flushCommands();
                                        for (var f : fs) {
                                            try {
                                                f.get();
                                            } catch (Exception e) {
                                                Main.err(e);
                                            }
                                        }
                                        done.addAndGet(fs.size());
                                        fs.clear();
                                    }
                                }
                                conn.flushCommands();
                                for (var f : fs) {
                                    try {
                                        f.get();
                                    } catch (Exception e) {
                                        Main.err(e);
                                    }
                                }
                                done.addAndGet(fs.size());
                                conn.close();
                            });
            ts[t].start();
        }
        for (Thread t : ts) t.join();
        double s = (System.nanoTime() - t0) / 1e9;
        System.out.printf(
                "PREFILL keys=%d value=%dB secs=%.1f rate=%.0f/s errors=%s%n", done.get(), valueSize, s, done.get() / s, Main.ERRORS);
        if (client != null) client.shutdown();
        if (sclient != null) sclient.shutdown();
    }
}
