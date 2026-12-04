package fanout;

import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.apache.commons.pool2.impl.GenericObjectPoolConfig;
import redis.clients.jedis.ClusterPipeline;
import redis.clients.jedis.Connection;
import redis.clients.jedis.DefaultJedisClientConfig;
import redis.clients.jedis.HostAndPort;
import redis.clients.jedis.JedisCluster;
import redis.clients.jedis.Response;

/**
 * Jedis: one JedisCluster (blocking, pooled; reads from primaries). individual = the calling thread
 * issues the N GETs one after another (Jedis has no async API); batch = one ClusterPipeline per
 * request holding all N GETs, one sync() (Jedis groups them per node). mget is not cross-slot in
 * Jedis cluster mode, so it is not offered.
 */
public final class JedisEngine implements Engine {
    final JedisCluster jc;
    final String mode;
    final int poolMax;
    final int attempts;

    public JedisEngine(List<String[]> addrs, int nClients, String mode, int cap) {
        this.mode = mode;
        Set<HostAndPort> nodes = new HashSet<>();
        for (String[] a : addrs) nodes.add(new HostAndPort(a[0], Integer.parseInt(a[1])));
        int timeout = Main.i("timeout-ms", 1000) > 0 ? Main.i("timeout-ms", 1000) : 1000;
        var cfg = DefaultJedisClientConfig.builder().connectionTimeoutMillis(timeout).socketTimeoutMillis(timeout).build();
        // a pooled connection per caller thread and node: size the pool to the worker thread count + headroom
        poolMax = Main.i("jedis-pool", Main.i("threads", 24) + 8);
        GenericObjectPoolConfig<Connection> pool = new GenericObjectPoolConfig<>();
        pool.setMaxTotal(poolMax);
        pool.setMaxIdle(poolMax);
        pool.setMinIdle(Main.i("threads", 24));
        attempts = Main.i("jedis-attempts", 5);
        jc = new JedisCluster(nodes, cfg, attempts, pool);
        // ClusterPipeline.sync() creates and shuts down a dedicated executor per call unless one is
        // passed in; --jedis-exec=N shares one fixed pool of N threads across all pipelines
        int ne = Main.i("jedis-exec", 0);
        exec = ne > 0 ? Executors.newFixedThreadPool(ne) : null;
    }

    final ExecutorService exec;

    public String config() {
        return String.format(
                "\"timeout_ms\":%d,\"readFrom\":\"primary(default)\",\"pool_max_per_node\":%d,\"pool_min_idle\":%d,\"max_attempts\":%d,\"batch_mode\":\"%s\",\"pipeline_executor\":\"%s\"",
                Main.i("timeout-ms", 1000), poolMax, Main.i("threads", 24), attempts,
                mode.equals("batch") ? "ClusterPipeline per request, one sync" : mode,
                exec == null ? "dedicated per sync (default)" : "shared fixed " + Main.i("jedis-exec", 0));
    }

    public int request(int tid, String[] keys) {
        int errs = 0;
        switch (mode) {
            case "individual": {
                for (String k : keys) {
                    try {
                        jc.get(k);
                    } catch (Exception e) {
                        Main.err(e);
                        errs++;
                    }
                }
                return errs;
            }
            case "batch": {
                try (ClusterPipeline p = exec == null ? jc.pipelined() : jc.pipelined(exec)) {
                    @SuppressWarnings("unchecked")
                    Response<String>[] rs = new Response[keys.length];
                    for (int k = 0; k < keys.length; k++) rs[k] = p.get(keys[k]);
                    p.sync();
                    for (Response<String> r : rs) {
                        try {
                            r.get();
                        } catch (Exception e) {
                            Main.err(e);
                            errs++;
                        }
                    }
                } catch (Exception e) {
                    Main.err(e);
                    errs += keys.length;
                }
                return errs;
            }
            default:
                throw new IllegalArgumentException("jedis mode " + mode);
        }
    }

    public void close() {
        if (exec != null) exec.shutdownNow();
        jc.close();
    }
}
