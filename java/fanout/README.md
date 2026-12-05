# Cluster fan-out harness (java/fanout)

A separate Maven module that compares Java clients on one workload: a request of N `GET`s on
random keys spread over all hash slots, where the request completes when every reply is back.
It builds one fat jar per client and version, with only that client on the classpath, so every
client runs the same harness code with nothing else loaded.

Clients: Valkey GLIDE (`GlideClusterClient` / `GlideClient`), Lettuce (`RedisClusterClient` /
`RedisClient`), Jedis (`JedisCluster` / `RedisClient`) and Redisson (cluster servers / single
server). All read from primaries.

## What it measures

- `--threads` worker threads (default 24) each loop: pick `--fanout` random keys out of `--keys`
  (`k:0` .. `k:<keys-1>`), issue them, wait for all replies, and record the whole request as one
  latency in an HdrHistogram.
- Closed loop (no `--rate`): each thread starts the next request when the previous one returns.
- Open loop (`--rate=R`, requests per second over all threads): each thread has fixed intended
  start times, and latency is measured from the intended start, so a slow reply delays the
  following requests' latency too (no coordinated omission).
- Only requests that start and finish inside the measured window (after `--warmup` seconds, for
  `--duration` seconds) are recorded.
- Client CPU is the process's utime + stime delta from `/proc/self/stat` over the window, so it
  includes the JVM, GC and, for GLIDE, the native threads. `THREADS` splits it by thread name.
- Server CPU and command counts come from `INFO cpu` and `INFO stats` on every node, read over a
  plain (or TLS) socket by the harness itself, not by the client under test. The node list is
  what `CLUSTER NODES` returns on the first seed (`--hosts` in standalone mode), or
  `--server-nodes`.
- Before the warm-up, one probe request on keys `k:0..` runs and prints its error count
  (`probe errors=` line); check it is 0.

Modes (`--mode`, default `individual`):

| Client | `individual` | batched | other |
|---|---|---|---|
| glide | N async `get` | `batch`: `ClusterBatch` / `Batch` (non-atomic) of `--cap` keys each, sent together | `mget` |
| lettuce | N async `get` on one shared connection | `autoflush`: auto-flush off, flush every `--cap` commands; `batchsize`: `@BatchSize(16/32/50)` command interface | `mget` |
| jedis | N blocking `get` one after another | `batch`: one pipeline per request, one `sync()`; `--jedis-exec=N` shares one N-thread executor across cluster pipelines | |
| redisson | N `getBucket(k).getAsync()` | `batch`: `RBatch` of `--cap` keys each, executed concurrently | |

## Build

JDK 21 and Maven. From `java/fanout`:

```bash
mvn -q package                                            # GLIDE jar at target/fanout.jar
mvn -q -Dclient=glide    -Dvalkey-glide.version=2.5.3    package
mvn -q -Dclient=lettuce  -Dlettuce.version=7.9.0.RELEASE package
mvn -q -Dclient=jedis    -Djedis.version=8.1.0           package
mvn -q -Dclient=redisson -Dredisson.version=4.8.0        package
```

The version properties and defaults are the same as in `java/pom.xml` (GLIDE `v2.7.0-rc1`, Lettuce
`7.9.0.RELEASE`, Jedis `8.1.0`, Redisson `4.8.0`). GLIDE 2.7.0-rc1 is published on Maven Central
with a leading `v` (`io.valkey:valkey-glide:v2.7.0-rc1`). `-Dclient.version=<v>` sets the version
of whichever client `-Dclient` selects.

`scripts/build-jars.sh` builds one jar per `client:version:name` entry into `jars/` (`OUT=<dir>` to
change it) and prints their sha1. The default list is the set compared here:

```bash
scripts/build-jars.sh
# same as:
JARS="glide:v2.7.0-rc1:glide-2.7.0-rc1 glide:2.6.0:glide-2.6.0 glide:2.5.3:glide-2.5.3 \
lettuce:7.9.0.RELEASE:lettuce-7.9.0 jedis:8.1.0:jedis-8.1.0 redisson:4.8.0:redisson-4.8.0" \
  scripts/build-jars.sh
```

## Reproduce the comparison

1. Prefill `k:0..k:3999999` with 512-byte values (any jar built with Lettuce; it uses Lettuce
   for the prefill):

   ```bash
   java -Xmx4g -jar jars/lettuce-7.9.0.jar --prefill --hosts=<host:port,...> --keys=4000000 --value-size=512
   ```

2. Write the matrix. Suites (24 threads, 512 B values, 4M keys, 1000 ms timeout; open loop 60 s
   warm-up + 120 s, closed loop 60 s + 180 s):

   | Suite | Workload |
   |---|---|
   | a | fanout 1, open loop 30,000 req/s |
   | b | fanout 50 individual GETs, open loop 1,000 req/s |
   | c | fanout 50 batched, open loop 1,000 req/s |
   | d | fanout 50 individual GETs, closed loop |
   | e | fanout 1, closed loop |
   | f | fanout 50 batched, closed loop |
   | g | fanout 50 individual, open loop at 500, 1000, 1500 and 2000 req/s |

   Batched means GLIDE `--mode=batch --cap=32`, Lettuce `--mode=autoflush --cap=32`, Jedis
   `--mode=batch` (plus a shared-executor `--jedis-exec=24` line for jars given as `<jar>+x`) and
   Redisson `--mode=batch --cap=32`. GLIDE fan-out 50 lines add `--inflight=5000`, because
   24 x 50 = 1200 requests in flight exceed GLIDE's default limit of 1000. Suites a-f are chosen
   with `--suites`; suite g is written for the jars given in `--sweep-jars`. Rounds are
   interleaved: round 1 of every jar, then round 2.

   ```bash
   python3 scripts/gen-matrix.py --prefix sm --suites a,b,c,d,f,e --rounds 2 \
     --jars glide-2.7.0-rc1,glide-2.6.0,glide-2.5.3,lettuce-7.9.0,jedis-8.1.0+x,redisson-4.8.0 \
     --sweep-jars glide-2.7.0-rc1,glide-2.6.0,glide-2.5.3,lettuce-7.9.0 --sweep-rounds 2 > matrix.txt
   ```

   Jar names must start with the client (`glide`, `lettuce`, `jedis`, `redisson`, or the short
   `g`, `l`, `j`, `r`). Each matrix line is `label|jar|env assignments|harness args`.

3. Run it. Each line runs one `java` process pinned with `taskset -c $CPUS` and
   `-XX:ActiveProcessorCount` set to the number of CPUs in the range (an emulated 8-core pod by
   default), `-Xmx$XMX -Xms2g`. The output of each line goes to `$RESULTS/<label>.log`, ending
   with `EXIT=<code>`. A line whose log already has a `RESULT` line is skipped, so a stopped
   matrix resumes where it stopped.

   ```bash
   HOSTS=<host:port,...> CPUS=0-7 XMX=12g JARS_DIR=jars RESULTS=results scripts/run-matrix.sh matrix.txt
   ```

   `EXTRA` is appended to every line; `POST` is run after every line with the log path as its last
   argument.

### Self-managed cluster

`HOSTS` is a list of seed nodes, for example three primaries of a 3 primary + 3 replica cluster.

### ElastiCache (TLS in transit)

- Cluster mode enabled: cluster clients against the configuration endpoint.

  ```bash
  java -Xmx4g -jar jars/lettuce-7.9.0.jar --prefill --hosts=<configuration-endpoint>:6379 --keys=4000000 --value-size=512 --tls
  HOSTS=<configuration-endpoint>:6379 EXTRA="--tls" scripts/run-matrix.sh matrix.txt
  ```

- Cluster mode disabled: each library's standalone client against the primary endpoint. All keys
  of a fan-out land on that one node.

  ```bash
  java -Xmx4g -jar jars/lettuce-7.9.0.jar --prefill --hosts=<primary-endpoint>:6379 --keys=4000000 --value-size=512 --tls --standalone
  HOSTS=<primary-endpoint>:6379 EXTRA="--tls --standalone" scripts/run-matrix.sh matrix.txt
  ```

`--tls` turns on TLS for every client and for the harness's own `INFO` / `CLUSTER NODES`
connection (JDK default trust store). `--tls-verify=full|ca|none` (default `full`) sets peer
verification for Lettuce and Redisson.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--client` | `glide` | `glide`, `lettuce`, `jedis`, `redisson` (must match the jar) |
| `--hosts` | | seed `host:port` list (standalone: the first address) |
| `--mode` | `individual` | see Modes |
| `--fanout` | 1 | keys per request |
| `--cap` | 0 | keys per batch / flush; 0 = the whole request |
| `--threads` | 24 | worker threads |
| `--rate` | 0 | requests per second over all threads; 0 = closed loop |
| `--warmup`, `--duration` | 30, 60 | seconds |
| `--keys`, `--value-size` | 4000000, 512 | keyspace (`k:<n>`) and prefill value size in bytes |
| `--clients` | 1 | client instances (GLIDE) or connections (Lettuce); threads use them round-robin |
| `--timeout-ms` | 1000 | request timeout; GLIDE `-1` leaves GLIDE's default, other clients use 1000 for values <= 0 |
| `--inflight` | GLIDE default | GLIDE `inflightRequestsLimit` |
| `--tls`, `--tls-verify` | off, `full` | see above |
| `--standalone` | off | non-cluster client against the first `--hosts` address |
| `--server-nodes` | from `CLUSTER NODES` | nodes to read `INFO` from |
| `--prefill` | | SET the keyspace and exit |
| `--label` | | copied into the record |
| `--lettuce-io` | Lettuce default | Lettuce I/O thread pool size |
| `--jedis-pool`, `--jedis-attempts`, `--jedis-exec` | threads + 8, 5, 0 | Jedis pool size per node, cluster max attempts, shared pipeline executor threads |
| `--redisson-netty`, `--redisson-threads` | Redisson defaults | Redisson Netty and callback threads |

GLIDE's native thread counts follow `GLIDE_TOKIO_WORKER_THREADS` and
`GLIDE_CALLBACK_WORKER_THREADS` when set (put them in the matrix line's env field); the record
shows the values in effect.

## Output

Every run prints these lines:

- `RESULT {json}`: the record, fields below.
- `CONFIG {json}`: every client setting in effect (timeouts, read mode, pool sizes, batch mode,
  TLS, client class).
- `HDR [[percentile, ms], ...]`: the latency distribution from p0 to max.
- `THREADS name{n=,sum=,max=} ...`: client CPU cores by thread group (`n` threads, `sum` cores,
  `max` busiest thread), groups above 0.02 cores.
- `SERVER_CPU_CORES host:port=<cores> ...`: server CPU per node over the window, from `INFO cpu`.
- `ERRORS {"<exception: message>": count}`: errors after the warm-up, by root cause.

`RESULT` fields:

| Field | Meaning |
|---|---|
| `label`, `client`, `mode`, `cap`, `fanout`, `threads`, `clients`, `rate`, `warmup_s` | the run's settings |
| `secs` | measured window length |
| `requests`, `rps` | completed requests in the window, and per second |
| `cmdps` | `rps x fanout` (GETs per second) |
| `errors` | failed GETs in the window. A failed GLIDE batch or Redisson `RBatch` counts 1 per batch; a failed Jedis pipeline counts every key in it |
| `p50_us` `p75_us` `p90_us` `p99_us` `p999_us` `p9999_us` `max_us` `mean_us` | request latency, microseconds |
| `cpu_cores`, `user_cores` | client process CPU (user + system, and user only) in cores |
| `us_per_req`, `us_per_cmd` | client CPU microseconds per request and per GET |
| `server_cmds_per_s` | commands per second summed over all server nodes |
| `tls`, `topology` | `true`/`false`, `cluster` or `standalone` |
| `window_start_utc`, `window_end_utc` | measured window, UTC, to the second (to match server-side metrics such as CloudWatch) |
| `server_nodes` | number of nodes read with `INFO` |
| `versions` | client, client version (from the build), JDK, available processors |
