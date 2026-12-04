package fanout;

import java.util.List;
import java.util.concurrent.TimeUnit;
import org.redisson.Redisson;
import org.redisson.api.BatchOptions;
import org.redisson.api.BatchResult;
import org.redisson.api.RBatch;
import org.redisson.api.RFuture;
import org.redisson.api.RedissonClient;
import org.redisson.client.codec.StringCodec;
import org.redisson.config.Config;
import org.redisson.config.ReadMode;
import org.redisson.config.SslVerificationMode;

/**
 * Redisson: one RedissonClient (cluster servers, read from MASTER, StringCodec; single server with
 * --standalone). individual = N getBucket(k).getAsync() then wait for all; batch = RBatch
 * (IN_MEMORY, non-atomic) per cap keys, the ceil(N/cap) batches executed concurrently like GLIDE's
 * ClusterBatch split. --tls uses rediss://, --tls-verify=full|ca|none (default full = STRICT).
 */
public final class RedissonEngine implements Engine {
    final RedissonClient rc;
    final String mode;
    final int cap;
    final Config cfg;

    static SslVerificationMode verify() {
        return switch (Main.s("tls-verify", "full")) {
            case "none" -> SslVerificationMode.NONE;
            case "ca" -> SslVerificationMode.CA_ONLY;
            default -> SslVerificationMode.STRICT;
        };
    }

    public RedissonEngine(List<String[]> addrs, int nClients, String mode, int cap) {
        this.mode = mode;
        this.cap = cap;
        cfg = new Config();
        cfg.setCodec(StringCodec.INSTANCE);
        if (Main.A.containsKey("redisson-netty")) cfg.setNettyThreads(Main.i("redisson-netty", 32));
        if (Main.A.containsKey("redisson-threads")) cfg.setThreads(Main.i("redisson-threads", 16));
        String scheme = Main.TLS ? "rediss://" : "redis://";
        int timeout = Main.i("timeout-ms", 1000) > 0 ? Main.i("timeout-ms", 1000) : 1000;
        if (Main.STANDALONE) {
            var ss = cfg.useSingleServer();
            ss.setAddress(scheme + addrs.get(0)[0] + ":" + addrs.get(0)[1]);
            ss.setTimeout(timeout);
            if (Main.TLS) ss.setSslVerificationMode(verify());
        } else {
            var cs = cfg.useClusterServers();
            for (String[] a : addrs) cs.addNodeAddress(scheme + a[0] + ":" + a[1]);
            cs.setReadMode(ReadMode.MASTER);
            cs.setTimeout(timeout);
            if (Main.TLS) cs.setSslVerificationMode(verify());
        }
        rc = Redisson.create(cfg);
    }

    public String config() {
        if (Main.STANDALONE) {
            var ss = cfg.useSingleServer();
            return String.format(
                    "\"timeout_ms\":%d,\"readMode\":\"single server\",\"codec\":\"StringCodec\",\"netty_threads\":%d,\"threads\":%d,"
                            + "\"connection_pool\":%d,\"retry_attempts\":%d,\"batch_cap\":%d,\"ssl\":%b,\"ssl_verification\":\"%s\",\"client_class\":\"SingleServer\"",
                    ss.getTimeout(), cfg.getNettyThreads(), cfg.getThreads(), ss.getConnectionPoolSize(), ss.getRetryAttempts(), cap,
                    Main.TLS, Main.TLS ? ss.getSslVerificationMode() : "-");
        }
        var cs = cfg.useClusterServers();
        return String.format(
                "\"timeout_ms\":%d,\"readMode\":\"MASTER\",\"codec\":\"StringCodec\",\"netty_threads\":%d,\"threads\":%d,"
                        + "\"master_pool\":%d,\"retry_attempts\":%d,\"batch_cap\":%d,\"ssl\":%b,\"ssl_verification\":\"%s\",\"client_class\":\"ClusterServers\"",
                cs.getTimeout(), cfg.getNettyThreads(), cfg.getThreads(), cs.getMasterConnectionPoolSize(),
                cs.getRetryAttempts(), cap, Main.TLS, Main.TLS ? cs.getSslVerificationMode() : "-");
    }

    public int request(int tid, String[] keys) {
        int errs = 0;
        switch (mode) {
            case "individual": {
                @SuppressWarnings("unchecked")
                RFuture<String>[] fs = new RFuture[keys.length];
                for (int k = 0; k < keys.length; k++) fs[k] = rc.<String>getBucket(keys[k]).getAsync();
                for (RFuture<String> f : fs) {
                    try {
                        f.toCompletableFuture().get();
                    } catch (Exception e) {
                        Main.err(e);
                        errs++;
                    }
                }
                return errs;
            }
            case "batch": {
                int c = cap <= 0 ? keys.length : cap;
                int nb = (keys.length + c - 1) / c;
                @SuppressWarnings("unchecked")
                RFuture<BatchResult<?>>[] fs = new RFuture[nb];
                for (int b = 0; b < nb; b++) {
                    RBatch batch = rc.createBatch(BatchOptions.defaults());
                    for (int k = b * c; k < Math.min(keys.length, (b + 1) * c); k++) batch.getBucket(keys[k]).getAsync();
                    fs[b] = batch.executeAsync();
                }
                for (RFuture<BatchResult<?>> f : fs) {
                    try {
                        f.toCompletableFuture().get(5, TimeUnit.SECONDS);
                    } catch (Exception e) {
                        Main.err(e);
                        errs++;
                    }
                }
                return errs;
            }
            default:
                throw new IllegalArgumentException("redisson mode " + mode);
        }
    }

    public void close() {
        rc.shutdown();
    }
}
