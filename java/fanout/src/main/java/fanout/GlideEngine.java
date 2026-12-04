package fanout;

import glide.api.GlideClusterClient;
import glide.api.models.ClusterBatch;
import glide.api.models.configuration.GlideClusterClientConfiguration;
import glide.api.models.configuration.NodeAddress;
import glide.api.models.configuration.ReadFrom;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;

/** GLIDE: one GlideClusterClient (or --clients=N, threads round-robin), read from primary. */
public final class GlideEngine implements Engine {
    final GlideClusterClient[] clients;
    final String mode;
    final int cap;

    public GlideEngine(List<String[]> addrs, int nClients, String mode, int cap) throws Exception {
        this.mode = mode;
        this.cap = cap;
        clients = new GlideClusterClient[nClients];
        for (int c = 0; c < nClients; c++) {
            var b = GlideClusterClientConfiguration.builder();
            for (String[] a : addrs)
                b.address(NodeAddress.builder().host(a[0]).port(Integer.parseInt(a[1])).build());
            // --timeout-ms=-1 leaves requestTimeout unset (GLIDE default 250 ms)
            if (Main.i("timeout-ms", 1000) >= 0) b.requestTimeout(Main.i("timeout-ms", 1000));
            b.readFrom(ReadFrom.PRIMARY);
            if (Main.A.containsKey("inflight")) b.inflightRequestsLimit(Main.i("inflight", 1000));
            clients[c] = GlideClusterClient.createClient(b.build()).get(30, TimeUnit.SECONDS);
        }
    }

    public String config() {
        return String.format(
                "\"requestTimeout_ms\":%d,\"readFrom\":\"PRIMARY\",\"inflight_limit\":\"%s\",\"clients\":%d,\"batch_cap\":%d,"
                        + "\"tokio_workers\":\"%s\",\"callback_workers\":\"%s\"",
                Main.i("timeout-ms", 1000), Main.s("inflight", "default(1000)"), clients.length, cap,
                String.valueOf(System.getenv("GLIDE_TOKIO_WORKER_THREADS")),
                String.valueOf(System.getenv("GLIDE_CALLBACK_WORKER_THREADS")));
    }

    public int request(int tid, String[] keys) throws Exception {
        GlideClusterClient cl = clients[tid % clients.length];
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
                for (int b = 0; b < nb; b++) {
                    ClusterBatch batch = new ClusterBatch(false);
                    for (int k = b * c; k < Math.min(keys.length, (b + 1) * c); k++) batch.get(keys[k]);
                    fs[b] = cl.exec(batch, false);
                }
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
        for (GlideClusterClient c : clients) c.close();
    }
}
