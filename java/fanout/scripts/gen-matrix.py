#!/usr/bin/env python3
"""Write a fan-out matrix file for scripts/run-matrix.sh.

Suites (24 worker threads, 512 B values, 4M keys, 1000 ms timeout; open loop 60 s + 120 s,
closed loop 60 s + 180 s):
  a  fanout 1, open loop 30,000 req/s
  b  fanout 50 individual GETs, open loop 1,000 req/s
  c  fanout 50 batched, open loop 1,000 req/s
  d  fanout 50 individual GETs, closed loop
  e  fanout 1, closed loop
  f  fanout 50 batched, closed loop
  g  fanout 50 individual, open loop rate sweep 500/1000/1500/2000 req/s
Batching per client: GLIDE ClusterBatch/Batch of 32, Lettuce manual flush every 32 commands,
Jedis one pipeline per request (and, for the "x" variant, a shared 24-thread pipeline executor),
Redisson RBatch of 32. GLIDE fan-out 50 runs raise the inflight limit to 5000 (24 x 50 = 1200 in
flight exceeds the default 1000).

Jar names encode the client by prefix: glide*, lettuce*, jedis*, redisson*. A trailing "+x" on a
jedis jar name adds the shared-executor variant to the batch suites.
Rounds are interleaved per suite: round 1 of every client, then round 2.

Example: gen-matrix.py --prefix sm --suites a,b,c,d,f,e --rounds 2 \
  --jars glide-2.7.0-rc1,glide-2.6.0,lettuce-7.9.0,jedis-8.1.0+x,redisson-4.8.0 \
  --sweep-jars glide-2.7.0-rc1,lettuce-7.9.0 > matrix.txt
"""
import argparse

OPEN = " --warmup=60 --duration=120"
CLOSED = " --warmup=60 --duration=180"


def kind(jar):
    for k in ("glide", "lettuce", "jedis", "redisson"):
        if jar.startswith(k):
            return k
    # short names: g*, l*, j*, r*
    return {"g": "glide", "l": "lettuce", "j": "jedis", "r": "redisson"}[jar[0]]


def f50_individual(jar):
    return f"--client={kind(jar)} --fanout=50" + (" --inflight=5000" if kind(jar) == "glide" else "")


def f50_batch(jar, shared_exec=False):
    k = kind(jar)
    if k == "glide":
        return "--client=glide --fanout=50 --mode=batch --cap=32 --inflight=5000"
    if k == "lettuce":
        return "--client=lettuce --fanout=50 --mode=autoflush --cap=32"
    if k == "jedis":
        return "--client=jedis --fanout=50 --mode=batch" + (" --jedis-exec=24" if shared_exec else "")
    return "--client=redisson --fanout=50 --mode=batch --cap=32"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--jars", required=True)
    ap.add_argument("--suites", default="a,b,c,d,f,e")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--sweep-jars", default="")
    ap.add_argument("--sweep-rounds", type=int, default=1)
    ap.add_argument("--no-shared-exec", action="store_true", help="omit the Jedis shared-executor variant")
    o = ap.parse_args()
    jars = [j.split("+")[0] for j in o.jars.split(",")]
    xjars = [j.split("+")[0] for j in o.jars.split(",") if j.endswith("+x") and not o.no_shared_exec]
    p = o.prefix
    out = []
    for s in o.suites.split(","):
        for r in range(1, o.rounds + 1):
            for j in jars + ([x + "x" for x in xjars] if s in ("c", "f") else []):
                base = j[:-1] if j.endswith("x") and j[:-1] in xjars else j
                shared = base != j
                if s == "a":
                    line = f"--client={kind(base)} --fanout=1 --rate=30000{OPEN}"
                elif s == "b":
                    line = f50_individual(base) + " --rate=1000" + OPEN
                elif s == "c":
                    line = f50_batch(base, shared) + " --rate=1000" + OPEN
                elif s == "d":
                    line = f50_individual(base) + CLOSED
                elif s == "e":
                    line = f"--client={kind(base)} --fanout=1{CLOSED}"
                elif s == "f":
                    line = f50_batch(base, shared) + CLOSED
                else:
                    raise SystemExit("unknown suite " + s)
                out.append(f"{p}-{s}-{j}-r{r}|{base}||{line}")
    if o.sweep_jars:
        for r in range(1, o.sweep_rounds + 1):
            for rate in (500, 1000, 1500, 2000):
                for j in o.sweep_jars.split(","):
                    out.append(f"{p}-g{rate}-{j}-r{r}|{j}||{f50_individual(j)} --rate={rate}{OPEN}")
    print("\n".join(out))


if __name__ == "__main__":
    main()
