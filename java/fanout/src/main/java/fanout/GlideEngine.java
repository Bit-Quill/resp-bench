package fanout;

import glide.api.BaseClient;
import glide.api.GlideClient;
import glide.api.GlideClusterClient;
import glide.api.models.Batch;
import glide.api.models.ClusterBatch;
import glide.api.models.configuration.GlideClientConfiguration;
import glide.api.models.configuration.GlideClusterClientConfiguration;
import glide.api.models.configuration.NodeAddress;
import glide.api.models.configuration.ReadFrom;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;

/**
 * GLIDE: one GlideClusterClient (or GlideClient with --standalone), --clients=N with threads
 * round-robin, read from primary, TLS with --tls.
 */
public final class GlideEngine implements Engine {
    final BaseClient[] clients;
    final String mode;
    final int cap;

    public GlideEngine(List<String[]> addrs, int nClients, String mode, int cap) throws Exception {
        this.mode = mode;
        this.cap = cap;
        clients = new BaseClient[nClients];
        for (int c = 0; c < nClients; c++) {
            clients[c] = Main.STANDALONE ? standalone(addrs) : cluster(addrs);
        }
    }

    static GlideClusterClient cluster(List<String[]> addrs) throws Exception {
        var b = GlideClusterClientConfiguration.builder();
        for (String[] a : addrs) b.address(NodeAddress.builder().host(a[0]).port(Integer.parseInt(a[1])).build());
        // --timeout-ms=-1 leaves requestTimeout unset (GLIDE default 250 ms)
        if (Main.i("timeout-ms", 1000) >= 0) b.requestTimeout(Main.i("timeout-ms", 1000));
        b.readFrom(ReadFrom.PRIMARY);
        if (Main.TLS) b.useTLS(true);
        if (Main.A.containsKey("inflight")) b.inflightRequestsLimit(Main.i("inflight", 1000));
        return GlideClusterClient.createClient(b.build()).get(30, TimeUnit.SECONDS);
    }

    static GlideClient standalone(List<String[]> addrs) throws Exception {
        var b = GlideClientConfiguration.builder();
        for (String[] a : addrs) b.address(NodeAddress.builder().host(a[0]).port(Integer.parseInt(a[1])).build());
        if (Main.i("timeout-ms", 1000) >= 0) b.requestTimeout(Main.i("timeout-ms", 1000));
        b.readFrom(ReadFrom.PRIMARY);
        if (Main.TLS) b.useTLS(true);
        if (Main.A.containsKey("inflight")) b.inflightRequestsLimit(Main.i("inflight", 1000));
        return GlideClient.createClient(b.build()).get(30, TimeUnit.SECONDS);
    }

    public String config() {
        return String.format(
                "\"requestTimeout_ms\":%d,\"readFrom\":\"PRIMARY\",\"inflight_limit\":\"%s\",\"clients\":%d,\"batch_cap\":%d,"
                        + "\"tokio_workers\":\"%s\",\"callback_workers\":\"%s\",\"useTLS\":%b,\"client_class\":\"%s\"",
                Main.i("timeout-ms", 1000), Main.s("inflight", "default(1000)"), clients.length, cap,
                String.valueOf(System.getenv("GLIDE_TOKIO_WORKER_THREADS")),
                String.valueOf(System.getenv("GLIDE_CALLBACK_WORKER_THREADS")), Main.TLS,
                Main.STANDALONE ? "GlideClient" : "GlideClusterClient");
    }

    CompletableFuture<Object[]> exec(BaseClient cl, int from, int to, String[] keys) {
        if (cl instanceof GlideClusterClient cc) {
            ClusterBatch batch = new ClusterBatch(false);
            for (int k = from; k < to; k++) batch.get(keys[k]);
            return cc.exec(batch, false);
        }
        Batch batch = new Batch(false);
        for (int k = from; k < to; k++) batch.get(keys[k]);
        return ((GlideClient) cl).exec(batch, false);
    }

    public int request(int tid, String[] keys) throws Exception {
        BaseClient cl = clients[tid % clients.length];
        int errs = 0;
        switch (mode) {
            case "individual": {
                CompletableFuture<?>[] fs = new CompletableFuture<?>[keys.length];
                for (int k = 0; k < keys.length; k++) fs[k] = cl.get(keys[k]);
                for (CompletableFuture<?> f : fs) {
                    try {
                        f.get();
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
                CompletableFuture<Object[]>[] fs = new CompletableFuture[nb];
                for (int b = 0; b < nb; b++) fs[b] = exec(cl, b * c, Math.min(keys.length, (b + 1) * c), keys);
                for (CompletableFuture<Object[]> f : fs) {
                    try {
                        Object[] r = f.get();
                        for (Object o : r)
                            if (o instanceof Throwable t) {
                                Main.err(t);
                                errs++;
                            }
                    } catch (Exception e) {
                        Main.err(e);
                        errs++;
                    }
                }
                return errs;
            }
            case "mget": {
                try {
                    cl.mget(keys).get();
                } catch (Exception e) {
                    Main.err(e);
                    errs++;
                }
                return errs;
            }
            default:
                throw new IllegalArgumentException("glide mode " + mode);
        }
    }

    public void close() throws Exception {
        for (BaseClient c : clients) c.close();
    }
}
