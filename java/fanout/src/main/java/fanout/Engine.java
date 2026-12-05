package fanout;

import java.util.List;

/** One client library under test. Implementations: GlideEngine, LettuceEngine, JedisEngine, RedissonEngine. */
public interface Engine {
    /** Issue one fanout request (keys.length GETs) and wait for all replies; returns the number of errors. */
    int request(int tid, String[] keys) throws Exception;

    /** Every non-default knob in effect, as a JSON object body (no braces), for the result record. */
    String config();

    void close() throws Exception;

    static Engine create(String client, List<String[]> addrs, int nClients, String mode, int cap) throws Exception {
        String cls =
                switch (client) {
                    case "glide" -> "fanout.GlideEngine";
                    case "lettuce" -> "fanout.LettuceEngine";
                    case "jedis" -> "fanout.JedisEngine";
                    case "redisson" -> "fanout.RedissonEngine";
                    default -> throw new IllegalArgumentException("client " + client);
                };
        return (Engine)
                Class.forName(cls)
                        .getConstructor(List.class, int.class, String.class, int.class)
                        .newInstance(addrs, nClients, mode, cap);
    }
}
