package fanout;

import io.lettuce.core.KeyValue;
import io.lettuce.core.RedisFuture;
import io.lettuce.core.RedisURI;
import io.lettuce.core.cluster.ClusterClientOptions;
import io.lettuce.core.cluster.RedisClusterClient;
import io.lettuce.core.cluster.api.StatefulRedisClusterConnection;
import io.lettuce.core.cluster.api.async.RedisAdvancedClusterAsyncCommands;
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
 * Lettuce: one RedisClusterClient + one shared StatefulRedisClusterConnection (async API), read from
 * primary (Lettuce default). Modes: individual, autoflush (setAutoFlushCommands(false), the calling
 * thread flushes every cap commands), batchsize (@BatchSize(cap) command interface), mget.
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
    final StatefulRedisClusterConnection<String, String>[] conns;
    final RedisAdvancedClusterAsyncCommands<String, String>[] async;
    final BGet[] batchers;
    final String mode;
    final int cap;

    @SuppressWarnings("unchecked")
    public LettuceEngine(List<String[]> addrs, int nClients, String mode, int cap) {
        this.mode = mode;
        this.cap = cap;
        var rb = DefaultClientResources.builder();
        if (Main.A.containsKey("lettuce-io")) rb.ioThreadPoolSize(Main.i("lettuce-io", 4));
        res = rb.build();
        List<RedisURI> uris = new ArrayList<>();
        for (String[] a : addrs) {
            RedisURI u = RedisURI.create(a[0], Integer.parseInt(a[1]));
            u.setTimeout(Duration.ofMillis(Main.i("timeout-ms", 1000) > 0 ? Main.i("timeout-ms", 1000) : 1000));
            uris.add(u);
        }
        client = RedisClusterClient.create(res, uris);
        client.setOptions(ClusterClientOptions.builder().build());
        conns = new StatefulRedisClusterConnection[nClients];
        async = new RedisAdvancedClusterAsyncCommands[nClients];
        batchers = new BGet[nClients];
        for (int c = 0; c < nClients; c++) {
            conns[c] = client.connect(StringCodec.UTF8);
            if (mode.equals("autoflush")) conns[c].setAutoFlushCommands(false);
            async[c] = conns[c].async();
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
                "\"timeout_ms\":%d,\"readFrom\":\"UPSTREAM(default)\",\"connections\":%d,\"io_threads\":%d,\"batch_mode\":\"%s\",\"batch_cap\":%d",
                Main.i("timeout-ms", 1000), conns.length, res.ioThreadPoolSize(), mode, cap);
    }

    public int request(int tid, String[] keys) throws Exception {
        int ci = tid % conns.length;
        RedisAdvancedClusterAsyncCommands<String, String> as = async[ci];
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
        client.shutdown();
        res.shutdown();
    }

    /** SET k:0..k:(n-1) to a value of valueSize bytes, pipelined, 8 threads. */
    public static void prefill(List<String[]> addrs, int nKeys, int valueSize) throws Exception {
        List<RedisURI> uris = new ArrayList<>();
        for (String[] a : addrs) uris.add(RedisURI.create(a[0], Integer.parseInt(a[1])));
        RedisClusterClient client = RedisClusterClient.create(uris);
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
                                var conn = client.connect(StringCodec.UTF8);
                                conn.setAutoFlushCommands(false);
                                var as = conn.async();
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
        client.shutdown();
    }
}
