# resp-bench Go Engine

Go implementation of the resp-bench benchmark engine. Produces NDJSON metrics
byte-compatible with the Java/Ruby/C#/Node/PHP engines so the same workloads and
driver configs drive every engine identically.

## Supported Drivers

| Driver ID          | Library                              | Status                 |
|--------------------|--------------------------------------|------------------------|
| `recording`        | in-memory (server-free)              | ✅ implemented          |
| `go-redis`         | `github.com/redis/go-redis/v9`       | ✅ implemented          |
| `valkey-glide-go`  | `github.com/valkey-io/valkey-glide/go/v2` | ✅ implemented     |

The `recording` driver runs the full engine path without a server and is used by
the unit tests. Both real drivers are fully implemented and validated against a
live Valkey server:
- **go-redis**: RESP3, retries disabled, a connection pool bounded to
  `pipeline_depth` (so `sockets_per_client == pipeline_depth`).
- **valkey-glide-go**: multiplexes all requests over a single socket, so
  `pipeline_depth` is satisfied natively and `sockets_per_client == 1` at any depth.

## Supported Commands

`get`, `set`, `ping`.

## Build & Test

```bash
make go-build     # -> go/bin/resp-bench
make go-test      # go test ./...
make go-info      # list supported drivers
```

Or directly:

```bash
cd go
go build -o bin/resp-bench ./cmd/resp-bench
go test ./...
```

## Usage

```bash
make go-run \
  DRIVER=configs/drivers/default/valkey-glide-go.json \
  WORKLOAD=configs/workloads/reference/basic-standalone-single-client-10-secs.json \
  SERVER=localhost:6379 \
  METRICS_OUTPUT=output/go.ndjson
```

```bash
./go/bin/resp-bench \
  --server localhost:6379 \
  --driver  configs/drivers/default/go-redis.json \
  --workload configs/workloads/example-workload.json \
  --metrics output/go.ndjson \
  --commit-id "$(git rev-parse HEAD)"
```

Exit code: `0` if every phase completed, `1` if any phase failed (a worker
errored) or was interrupted, `2` for usage/config errors.

## Architecture

```
go/
├── cmd/resp-bench/main.go        # CLI entry point
└── internal/
    ├── config/    # driver + workload JSON parsing (reference defaults)
    ├── client/    # BenchmarkClient interface, factory, recording + go-redis + glide drivers
    ├── command/   # GET/SET/PING (+ weighted selection helpers)
    ├── engine/    # JavaRandom, KeyGenerator, RateLimiter, CommandSelector, Benchmark
    └── metrics/   # HdrHistogram, V2 encoder, Collector, NdjsonWriter
```

Concurrency model: one client per connection, driven by `pipeline_depth` worker
goroutines that share that connection (so raising the depth adds in-flight
requests without changing which keys the connection touches). For a request-based
phase the budget is a single shared atomic counter claimed one request at a time
(not pre-divided per worker), so a slow worker never leaves the target unmet. Each
worker records into its own lock-free collector; collectors are merged after the
phase, widening the window to `min(start)`/`max(stop)`.

## Cross-Engine Parity

Parity traps this engine handles (see `docs/ADDING_LANGUAGE.md`):

- **JavaRandom**: `java.util.Random`'s 48-bit LCG, including the int32-overflow
  rejection branch in `nextInt`. Go's `int64` holds the multiply exactly, so no
  BigInt workaround is needed. Anchored by test: `Random(0).nextInt(1000)` →
  `[360, 948, 29, 447, 515, …]`.
- **Key generation**: `sequential_int` uses a counter **shared** across workers
  (a single atomic), so N workers partition the keyspace with no duplication;
  `uniform_rand` uses a **per-worker** PRNG seeded `base_seed + worker_index`.
  Keys are zero-padded to `key_size_bytes` (`%0Nd`, `N = max(1, size - prefix)`).
- **PING** does not consume a generated key.
- **HdrHistogram**: 1µs–600s, 3 sig figs. `min`/`max` return the bucket
  equivalent bounds (`ValueAtPercentile(0)`/`(100)`), matching Java's
  `getMinValue()`/`getMaxValue()`, not raw samples.
- **HDR V2 encoding**: `payload_length` is the **counts-array length only**
  (measured after the 40-byte header), or Java's decoder rejects it. The
  inflated V2 payload is byte-for-byte identical to the PHP engine's for the
  same samples (verified during development).
- **Shared request budget** and **rate-limit split** across active workers with
  the remainder distributed; a rps limit below the connection count activates
  only `rps_limit` workers instead of flooring each to 1 (which would overshoot).
  The phase row then reports that active connection count (and a `total_sockets`
  derived from it), so `connections` always matches the sockets actually opened.
- **pipeline_depth**: honored — `depth` worker goroutines per connection share
  one key generator, selector, and rate limiter, so raising the depth changes
  concurrency without changing the key stream. A pooling driver (go-redis) bounds
  its pool to the depth; a multiplexing driver (GLIDE) keeps one socket. The
  output records `pipeline_depth`, `sockets_per_client`, and `total_sockets`.
- **cps_limit**: honored — a leaky-bucket limiter throttles connection creation.
- **warmup**: exactly `warmup_requests` PINGs **per client**, before the clock,
  and a failed warmup PING fails the phase fast. The default of 1 is applied only
  when the key is absent; an explicit `0` disables warmup (matching the schema's
  "0 to disable" and the other engines).
- **TLS**: on only for an explicit `tls.enabled: true` (an empty block or one
  without `enabled` is off, matching GLIDE and the reference engines). When on,
  `ca_path` loads into the root pool and `cert_path`/`key_path` (which must be set
  together) load a client certificate; an unreadable or partial config is a hard
  error rather than silently ignored.
- **Statuses**: `COMPLETED` / `ERROR` / `INTERRUPTED` (SIGINT/SIGTERM stop the
  current phase gracefully). Anything short of `COMPLETED` yields a non-zero exit.
- **Fail-loud & robust**: a worker failure marks the phase `ERROR`; a phase where
  every request failed is `ERROR`; empty `metrics` serialize as `{}`.

## Drivers

Both real drivers are implemented and validated against a live Valkey server;
the gated live tests skip unless `VALKEY_HOST` is set:

```bash
VALKEY_HOST=localhost VALKEY_PORT=6379 go test ./internal/engine/ -run 'GoRedis|Glide'
```

- `internal/client/goredis.go` — go-redis (RESP3, retries disabled, pool bounded
  to `pipeline_depth`).
- `internal/client/glide.go` — Valkey GLIDE Go (multiplexed, one socket per client).

### Adding another driver

Implement `BenchmarkClient` (and optionally `PipelineAware` / `DetailedClient`),
register it in `internal/client/factory.go`, and time each call yourself (mirror
`GoRedisClient.measure`). Keep the `TimedResult` contract identical —
`Success()` is `Err == nil`, `LatencyMicros` in microseconds.

## Known issues

- **GLIDE OTel init race (upstream, worked around).** `valkey-glide-go` v2.5.3's
  `GetOtelInstance()` lazily initializes a process-global singleton without
  synchronization, which every command touches — so concurrent first use races.
  The Go engine forces that global to initialize once, single-threaded, via a
  `sync.Once` around the first `Ping` in `GlideClient.Connect` (connections are
  created serially), after which all concurrent callers only read the settled
  value. This is why `go test -race` is clean. If GLIDE fixes the singleton, the
  `glideOtelOnce` workaround in `internal/client/glide.go` can be removed.

## Cluster workloads (`cmd/cluster-workloads`)

A separate command for cluster-shaped workloads that the NDJSON engine does not
model: cross-slot `MGET`, `DEL` of several keys, 8-command pipelines and an
open-loop mix, driven with GLIDE Go, valkey-go or go-redis against a cluster
(default) or a standalone server (`-standalone`). Each run prints one JSON object:
calls/s, server commands/s, errors with the first error per operation, HDR
percentiles (p50 to p99.99, max, mean and a 32-point distribution) overall and per
operation, process CPU (rusage) as cores and microseconds per call, CPU per thread,
peak RSS, per-node server CPU from `INFO`, and the UTC start and end of the
measured window (to the millisecond).

| Flag | Meaning |
|---|---|
| `-driver glide\|valkeygo\|goredis` | client library (library defaults; go-redis and valkey-go cross-slot MGET/DEL are split by slot, GLIDE splits them in its core) |
| `-addrs h:p,...` | seeds (cluster) or the server (standalone) |
| `-mode prefill\|closed\|open\|smoke` | load keys, closed loop, open loop, short closed run with key distribution |
| `-conc N -getratio F` | closed loop: N goroutines, each a single-key GET (fraction F) or SET |
| `-rate R -mix set=1,setex8=1,mget=1,del8=1 -mgetkeys 8` | open loop: R calls/s over the weighted mix (`set`, `get`, `setex8` = 8 x SET EX 300 in one pipeline, `mget`, `del`, `del8`, `pipe8` = 8 x GET) |
| `-keys N -prefix P -value B` | keyspace, key prefix and value size |
| `-warmup D -duration D` | warm-up and measured window |
| `-clients K` | K client instances used round-robin (default 1 shared client) |
| `-tls` / `-tlsservername` | TLS with certificate verification; the expected name defaults to the seed's host |
| `-standalone` | standalone client of each library (cluster mode disabled) |
| `-nodestats` / `-statsaddrs` | per-node INFO probe on or off, and which nodes |

### Build against a GLIDE Go release

The binary links the GLIDE version given at build time; valkey-go and go-redis
come from `go/go.mod`.

```bash
make go-cluster-workloads                          # GLIDE version from go/go.mod -> go/bin/cluster-workloads-<version>
make go-cluster-workloads GLIDE_VERSION=v2.5.3     # -> go/bin/cluster-workloads-v2.5.3
make go-cluster-workloads GLIDE_VERSION=v2.6.1
make go-cluster-workloads GLIDE_VERSION=v2.7.0-rc1
```

Each build writes `<binary>.versions` with the module checksums (`go.sum` lines).

### Reproduce the comparison

Pin the load process like a 12-core pod and keep monitoring off those cores:

```bash
B=go/bin/cluster-workloads-v2.7.0-rc1
SEEDS=10.0.0.10:7000,10.0.0.10:7001,10.0.0.10:7002,10.0.0.10:7003,10.0.0.10:7004
# prefill: 1M x 256 B for the closed loop, 1M x 1 KiB for the open loop
$B -mode prefill -addrs $SEEDS -prefix k2: -value 256  -keys 1000000
$B -mode prefill -addrs $SEEDS -prefix k1: -value 1024 -keys 1000000
# closed loop, 90:10 GET:SET, 256 B, at 11 / 23 / 91 / 366 goroutines
GOMAXPROCS=12 taskset -c 0-11 $B -driver glide -addrs $SEEDS -mode closed -conc 366 -getratio 0.9 \
  -prefix k2: -value 256 -keys 1000000 -warmup 60s -duration 120s
# open loop at 857 / 2857 / 7143 calls/s, 1 KiB values
GOMAXPROCS=12 taskset -c 0-11 $B -driver valkeygo -addrs $SEEDS -mode open -rate 7143 \
  -mix set=1,setex8=1,mget=1,del8=1 -mgetkeys 8 -prefix k1: -value 1024 -keys 1000000 -warmup 60s -duration 120s
```

Run every driver with the same flags (`-driver glide|valkeygo|goredis`; GLIDE with
each version's binary), at least two rounds, alternating the driver order per round.

Managed services with TLS: add `-tls`. For a cluster, pass the configuration
endpoint as the only seed and the primaries to `-statsaddrs` if per-node CPU from
INFO is wanted. For cluster mode disabled, add `-standalone` and pass the primary
endpoint:

```bash
$B -driver goredis -addrs clustercfg.example.cache.amazonaws.com:6379 -tls -mode closed -conc 91 ...
$B -driver glide -addrs primary.example.cache.amazonaws.com:6379 -tls -standalone -mode open -rate 2857 ...
```
