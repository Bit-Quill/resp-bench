// Command cluster-workloads drives cluster-shaped workloads (single-key closed loop and
// a multi-key open-loop mix) against a Valkey or Redis OSS cluster with GLIDE Go,
// valkey-go or go-redis.
//
// Modes:
//
//	prefill  - load N keys of a given value size (valkey-go DoMulti batches)
//	closed   - C goroutines, each a single GET or SET on a random key, wait, repeat
//	open     - fixed-rate open loop over a mix of SET, SETEX x8 pipeline, MGET,
//	           DEL and 8-command pipelines; latency measured from the intended start
//	smoke    - short closed run plus key/command distribution per node
//
// One shared client per process (or -clients K instances used round-robin) is used
// by all goroutines. Results are printed as one JSON object on stdout.
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/json"
	"flag"
	"fmt"
	"math/rand/v2"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"runtime/pprof"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/resp-bench/go/internal/metrics"
)

// Driver is the minimal command surface the workloads need.
type Driver interface {
	Get(ctx context.Context, k string) error
	Set(ctx context.Context, k, v string) error
	SetEx8(ctx context.Context, ks []string, v string, ttl time.Duration) error
	MGet(ctx context.Context, ks []string) error
	Del(ctx context.Context, k string) error
	Del8(ctx context.Context, ks []string) error
	Pipe8(ctx context.Context, ks []string) error
	Close()
	Version() string
}

var (
	fDriver   = flag.String("driver", "glide", "glide | valkeygo | goredis")
	fAddrs    = flag.String("addrs", "127.0.0.1:7000", "cluster seed addresses")
	fMode     = flag.String("mode", "closed", "prefill | closed | open | smoke")
	fConc     = flag.Int("conc", 91, "closed loop: goroutines")
	fRate     = flag.Float64("rate", 857, "open loop: API calls per second")
	fKeys     = flag.Int("keys", 1000000, "keyspace size")
	fPrefix   = flag.String("prefix", "k2:", "key prefix")
	fValSize  = flag.Int("value", 256, "value size in bytes")
	fGetRatio = flag.Float64("getratio", 0.8, "closed loop: fraction of GETs")
	fWarmup   = flag.Duration("warmup", 30*time.Second, "warm-up")
	fDur      = flag.Duration("duration", 60*time.Second, "measure window")
	fClients  = flag.Int("clients", 1, "GLIDE/valkey-go client instances, used round-robin")
	fInflight = flag.Int("inflight", 0, "GLIDE WithInflightRequestsLimit (0 = default; needs 2.6+)")
	fTimeout  = flag.Duration("reqtimeout", 0, "GLIDE request timeout (0 = default)")
	fMix      = flag.String("mix", "set=1,setex8=1,mget=1,del=1,pipe8=1", "open loop weights")
	fMgetKeys = flag.Int("mgetkeys", 10, "keys per MGET")
	fCPUProf  = flag.String("cpuprofile", "", "write a Go CPU profile over the measure window")
	fBlock    = flag.Int("blockrate", 0, "runtime.SetBlockProfileRate (0 = off)")
	fMutex    = flag.Int("mutexfrac", 0, "runtime.SetMutexProfileFraction (0 = off)")
	fProfDir  = flag.String("profdir", "", "write block/mutex/goroutine profiles here at the end")
	fLabel    = flag.String("label", "", "free-form label copied into the result")
	fPidFile  = flag.String("pidfile", "", "write our pid here once the measure window starts")
	fWorkers  = flag.Int("prefillworkers", 64, "prefill goroutines")

	fTLS           = flag.Bool("tls", false, "connect with TLS (server certificate verified against the system roots)")
	fTLSServerName = flag.String("tlsservername", "", "TLS server name to verify (default: host of the first -addrs entry when it is a DNS name)")
	fStandalone    = flag.Bool("standalone", false, "standalone (cluster mode disabled) client against the first -addrs entry")
	fNodeStats     = flag.Bool("nodestats", true, "read INFO from each node before and after the window (server CPU, commands)")
	fStatsAddrs    = flag.String("statsaddrs", "", "nodes for -nodestats (default: -addrs)")
	fFromIntended  = flag.Bool("fromintended", false, "open loop: latency from the intended start (includes scheduler lag)")
)

type opStats struct {
	name  string
	h     *metrics.HdrHistogram
	n     int64
	errs  int64
	sumUs int64 // sum of recorded latencies (for the mean)
	cmds  int64 // server-side commands per call (pipeline 8, mget N keys)
	first string
}

func newOp(name string, cmds int64) *opStats {
	return &opStats{name: name, h: metrics.NewDefaultHdrHistogram(), cmds: cmds}
}

func (o *opStats) record(lat time.Duration, err error) {
	us := lat.Microseconds()
	if us < 1 {
		us = 1
	}
	o.n++
	if err != nil {
		o.errs++
		if o.first == "" {
			o.first = err.Error()
		}
		return
	}
	o.sumUs += us
	o.h.Record(us)
}

func (o *opStats) merge(b *opStats) {
	o.h.Merge(b.h)
	o.n += b.n
	o.errs += b.errs
	o.sumUs += b.sumUs
	if o.first == "" {
		o.first = b.first
	}
}

type pct struct {
	Count    int64   `json:"count"`
	Errors   int64   `json:"errors"`
	FirstErr string  `json:"first_error,omitempty"`
	P50      float64 `json:"p50_ms"`
	P75      float64 `json:"p75_ms"`
	P90      float64 `json:"p90_ms"`
	P99      float64 `json:"p99_ms"`
	P999     float64 `json:"p999_ms"`
	P9999    float64 `json:"p9999_ms"`
	Max      float64 `json:"max_ms"`
	Mean     float64 `json:"mean_ms"`
	PerSec   float64 `json:"per_sec"`
	// Hdr is the percentile distribution [[percentile, ms], ...] for latency charts.
	Hdr [][2]float64 `json:"hdr_percentiles,omitempty"`
}

var hdrPoints = []float64{0, 5, 10, 20, 25, 30, 40, 50, 60, 70, 75, 80, 85, 90, 92.5, 95, 96, 97, 97.5,
	98, 98.5, 99, 99.25, 99.5, 99.75, 99.9, 99.95, 99.97, 99.99, 99.995, 99.999, 100}

func summarize(o *opStats, secs float64) pct {
	ms := func(v int64) float64 { return float64(v) / 1000.0 }
	p := pct{Count: o.n, Errors: o.errs, FirstErr: o.first, PerSec: float64(o.n) / secs}
	if n := o.h.TotalCount(); n > 0 {
		p.P50 = ms(o.h.ValueAtPercentile(50))
		p.P75 = ms(o.h.ValueAtPercentile(75))
		p.P90 = ms(o.h.ValueAtPercentile(90))
		p.P99 = ms(o.h.ValueAtPercentile(99))
		p.P999 = ms(o.h.ValueAtPercentile(99.9))
		p.P9999 = ms(o.h.ValueAtPercentile(99.99))
		p.Max = ms(o.h.Max())
		p.Mean = float64(o.sumUs) / float64(n) / 1000.0
		for _, q := range hdrPoints {
			v := o.h.ValueAtPercentile(q)
			if q == 0 {
				v = o.h.Min()
			} else if q == 100 {
				v = o.h.Max()
			}
			p.Hdr = append(p.Hdr, [2]float64{q, ms(v)})
		}
	}
	return p
}

// ---- CPU accounting -------------------------------------------------------

func rusageUs() int64 {
	var ru syscall.Rusage
	_ = syscall.Getrusage(syscall.RUSAGE_SELF, &ru)
	return ru.Utime.Sec*1e6 + int64(ru.Utime.Usec) + ru.Stime.Sec*1e6 + int64(ru.Stime.Usec)
}

type threadCPU struct {
	comm  string
	ticks int64
}

// threadTicks returns utime+stime ticks per tid.
func threadTicks() map[string]threadCPU {
	out := map[string]threadCPU{}
	ents, _ := os.ReadDir("/proc/self/task")
	for _, e := range ents {
		b, err := os.ReadFile(filepath.Join("/proc/self/task", e.Name(), "stat"))
		if err != nil {
			continue
		}
		s := string(b)
		l, r := strings.IndexByte(s, '('), strings.LastIndexByte(s, ')')
		if l < 0 || r < 0 {
			continue
		}
		comm := s[l+1 : r]
		f := strings.Fields(s[r+2:])
		if len(f) < 13 {
			continue
		}
		ut, _ := strconv.ParseInt(f[11], 10, 64)
		st, _ := strconv.ParseInt(f[12], 10, 64)
		out[e.Name()] = threadCPU{comm: comm, ticks: ut + st}
	}
	return out
}

type threadOut struct {
	Tid   string  `json:"tid"`
	Comm  string  `json:"comm"`
	Cores float64 `json:"cores"`
}

func threadDelta(a, b map[string]threadCPU, secs float64) ([]threadOut, map[string]float64) {
	var list []threadOut
	byComm := map[string]float64{}
	for tid, tb := range b {
		d := tb.ticks - a[tid].ticks
		c := float64(d) / 100.0 / secs
		byComm[tb.comm] += c
		if c >= 0.01 {
			list = append(list, threadOut{Tid: tid, Comm: tb.comm, Cores: c})
		}
	}
	sort.Slice(list, func(i, j int) bool { return list[i].Cores > list[j].Cores })
	if len(list) > 24 {
		list = list[:24]
	}
	return list, byComm
}

// ---- server-side stats via raw RESP (no client library involved) -----------

func info(addr, section string) map[string]string {
	out := map[string]string{}
	var c net.Conn
	var err error
	if *fTLS {
		c, err = tls.DialWithDialer(&net.Dialer{Timeout: 2 * time.Second}, "tcp", addr, tlsConfigFor(strings.Split(*fAddrs, ",")[0]))
	} else {
		c, err = net.DialTimeout("tcp", addr, 2*time.Second)
	}
	if err != nil {
		return out
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(3 * time.Second))
	fmt.Fprintf(c, "*2\r\n$4\r\nINFO\r\n$%d\r\n%s\r\n", len(section), section)
	r := bufio.NewReader(c)
	hdr, err := r.ReadString('\n')
	if err != nil || len(hdr) < 2 || hdr[0] != '$' {
		return out
	}
	n, _ := strconv.Atoi(strings.TrimSpace(hdr[1:]))
	buf := make([]byte, n+2)
	if _, err := ioReadFull(r, buf); err != nil {
		return out
	}
	for _, line := range strings.Split(string(buf), "\r\n") {
		if i := strings.IndexByte(line, ':'); i > 0 {
			out[line[:i]] = line[i+1:]
		}
	}
	return out
}

func ioReadFull(r *bufio.Reader, b []byte) (int, error) {
	n := 0
	for n < len(b) {
		m, err := r.Read(b[n:])
		n += m
		if err != nil {
			return n, err
		}
	}
	return n, nil
}

type nodeSnap struct {
	cpu  float64
	cmds int64
}

func snapNodes(addrs []string) map[string]nodeSnap {
	out := map[string]nodeSnap{}
	if !*fNodeStats {
		return out
	}
	for _, a := range addrs {
		m := info(a, "everything")
		u, _ := strconv.ParseFloat(m["used_cpu_user"], 64)
		s, _ := strconv.ParseFloat(m["used_cpu_sys"], 64)
		c, _ := strconv.ParseInt(m["total_commands_processed"], 10, 64)
		out[a] = nodeSnap{cpu: u + s, cmds: c}
	}
	return out
}

type nodeOut struct {
	Addr    string  `json:"addr"`
	Cores   float64 `json:"cores"`
	CmdsSec float64 `json:"cmds_per_sec"`
	Keys    string  `json:"keyspace,omitempty"`
}

func nodeDelta(addrs []string, a, b map[string]nodeSnap, secs float64, withKeys bool) []nodeOut {
	var out []nodeOut
	if !*fNodeStats {
		return out
	}
	for _, ad := range addrs {
		n := nodeOut{Addr: ad, Cores: (b[ad].cpu - a[ad].cpu) / secs, CmdsSec: float64(b[ad].cmds-a[ad].cmds) / secs}
		if withKeys {
			n.Keys = info(ad, "keyspace")["db0"]
		}
		out = append(out, n)
	}
	return out
}

// ---- workload ---------------------------------------------------------------

func key(r *rand.Rand) string { return *fPrefix + strconv.Itoa(r.IntN(*fKeys)) }

func keys(r *rand.Rand, n int) []string {
	ks := make([]string, n)
	for i := range ks {
		ks[i] = key(r)
	}
	return ks
}

type result struct {
	Label        string             `json:"label"`
	PeakRSSKiB   int64              `json:"peak_rss_kib"`
	Mix          string             `json:"mix,omitempty"`
	Mode         string             `json:"mode"`
	Driver       string             `json:"driver"`
	Version      string             `json:"version"`
	GoVersion    string             `json:"go_version"`
	GOMAXPROCS   int                `json:"gomaxprocs"`
	TokioWorkers string             `json:"glide_tokio_worker_threads"`
	Clients      int                `json:"clients"`
	Inflight     int                `json:"inflight_limit"`
	Conc         int                `json:"conc,omitempty"`
	Rate         float64            `json:"target_rate,omitempty"`
	GetRatio     float64            `json:"get_ratio,omitempty"`
	ValueSize    int                `json:"value_size"`
	Keys         int                `json:"keys"`
	WarmupS      float64            `json:"warmup_s"`
	MeasureS     float64            `json:"measure_s"`
	Calls        int64              `json:"calls"`
	CallsPerSec  float64            `json:"calls_per_sec"`
	CmdsPerSec   float64            `json:"server_cmds_per_sec_client_view"`
	Errors       int64              `json:"errors"`
	ClientCores  float64            `json:"client_cores"`
	UsPerCall    float64            `json:"us_per_call"`
	UsPerCmd     float64            `json:"us_per_server_cmd"`
	Ops          map[string]pct     `json:"ops"`
	All          pct                `json:"all"`
	Threads      []threadOut        `json:"threads_top"`
	ThreadsComm  map[string]float64 `json:"threads_by_comm"`
	NumThreads   int                `json:"num_threads"`
	Nodes        []nodeOut          `json:"server_nodes"`
	Started      string             `json:"started_utc"`
	WindowStart  string             `json:"window_start_utc"`
	WindowEnd    string             `json:"window_end_utc"`
	TLS          bool               `json:"tls"`
	Topology     string             `json:"topology"`
	Host         string             `json:"host"`
	Cpuset       string             `json:"cpuset"`
	DriverInfo   map[string]any     `json:"driver_info,omitempty"`
}

type infoer interface{ Info() map[string]any }

func main() {
	flag.Parse()
	addrs := strings.Split(*fAddrs, ",")
	statsAddrs := addrs
	if *fStandalone {
		statsAddrs = addrs[:1]
	}
	if *fStatsAddrs != "" {
		statsAddrs = strings.Split(*fStatsAddrs, ",")
	}
	if *fBlock > 0 {
		runtime.SetBlockProfileRate(*fBlock)
	}
	if *fMutex > 0 {
		runtime.SetMutexProfileFraction(*fMutex)
	}
	if *fMode == "prefill" {
		prefill(addrs)
		return
	}
	drivers := make([]Driver, *fClients)
	for i := range drivers {
		d, err := newDriver(*fDriver, addrs)
		if err != nil {
			fmt.Fprintln(os.Stderr, "connect:", err)
			os.Exit(2)
		}
		drivers[i] = d
	}
	var rr atomic.Uint64
	pick := func() Driver { return drivers[rr.Add(1)%uint64(len(drivers))] }
	val := strings.Repeat("v", *fValSize)

	res := result{Label: *fLabel, Mode: *fMode, Driver: *fDriver, Version: drivers[0].Version(),
		GoVersion: runtime.Version(), GOMAXPROCS: runtime.GOMAXPROCS(0), TokioWorkers: os.Getenv("GLIDE_TOKIO_WORKER_THREADS"),
		Clients: *fClients, Inflight: *fInflight, ValueSize: *fValSize, Keys: *fKeys,
		WarmupS: fWarmup.Seconds(), MeasureS: fDur.Seconds(), Started: time.Now().UTC().Format(time.RFC3339)}
	if in, ok := drivers[0].(infoer); ok {
		res.DriverInfo = in.Info()
	}
	res.Host, _ = os.Hostname()
	if b, err := os.ReadFile("/proc/self/status"); err == nil {
		for _, l := range strings.Split(string(b), "\n") {
			if strings.HasPrefix(l, "Cpus_allowed_list:") {
				res.Cpuset = strings.TrimSpace(strings.TrimPrefix(l, "Cpus_allowed_list:"))
			}
		}
	}

	var measuring atomic.Bool
	var stop atomic.Bool
	ctx := context.Background()
	type mark struct {
		t     time.Time
		ru    int64
		th    map[string]threadCPU
		nodes map[string]nodeSnap
	}
	begin := func() mark {
		return mark{t: time.Now(), ru: rusageUs(), th: threadTicks(), nodes: snapNodes(statsAddrs)}
	}
	var m0, m1 mark
	var allOps []*opStats
	var opsMu sync.Mutex

	runWindows := func() {
		time.Sleep(*fWarmup)
		m0 = begin()
		if *fCPUProf != "" {
			f, _ := os.Create(*fCPUProf)
			_ = pprof.StartCPUProfile(f)
		}
		if *fPidFile != "" {
			_ = os.WriteFile(*fPidFile, []byte(strconv.Itoa(os.Getpid())), 0o644)
		}
		measuring.Store(true)
		time.Sleep(*fDur)
		measuring.Store(false)
		m1 = begin()
		if *fCPUProf != "" {
			pprof.StopCPUProfile()
		}
		stop.Store(true)
	}

	switch *fMode {
	case "closed", "smoke":
		res.Conc, res.GetRatio = *fConc, *fGetRatio
		var wg sync.WaitGroup
		for g := 0; g < *fConc; g++ {
			wg.Add(1)
			go func(seed uint64) {
				defer wg.Done()
				r := rand.New(rand.NewPCG(seed, seed*7919+1))
				get, set := newOp("get", 1), newOp("set", 1)
				for !stop.Load() {
					k := key(r)
					isGet := r.Float64() < *fGetRatio
					t := time.Now()
					var err error
					if isGet {
						err = pick().Get(ctx, k)
					} else {
						err = pick().Set(ctx, k, val)
					}
					if measuring.Load() {
						if isGet {
							get.record(time.Since(t), err)
						} else {
							set.record(time.Since(t), err)
						}
					}
				}
				opsMu.Lock()
				allOps = append(allOps, get, set)
				opsMu.Unlock()
			}(uint64(g + 1))
		}
		runWindows()
		wg.Wait()
	case "open":
		res.Rate = *fRate
		type w struct {
			name string
			wt   float64
		}
		var mix []w
		var tot float64
		for _, kv := range strings.Split(*fMix, ",") {
			p := strings.SplitN(kv, "=", 2)
			f, _ := strconv.ParseFloat(p[1], 64)
			mix = append(mix, w{p[0], f})
			tot += f
		}
		cmdsOf := map[string]int64{"set": 1, "setex8": 8, "mget": int64(*fMgetKeys), "del": 1, "del8": 8, "pipe8": 8, "get": 1}
		ops := map[string]*opStats{}
		var mus = map[string]*sync.Mutex{}
		for _, x := range mix {
			ops[x.name] = newOp(x.name, cmdsOf[x.name])
			mus[x.name] = &sync.Mutex{}
		}
		var wg sync.WaitGroup
		go runWindows()
		r := rand.New(rand.NewPCG(42, 4242))
		start := time.Now()
		var issued int64
		tick := time.NewTicker(200 * time.Microsecond)
		for !stop.Load() {
			<-tick.C
			due := int64(time.Since(start).Seconds() * *fRate)
			for ; issued < due; issued++ {
				intended := start.Add(time.Duration(float64(issued) / *fRate * 1e9))
				x := r.Float64() * tot
				name := mix[len(mix)-1].name
				for _, m := range mix {
					if x < m.wt {
						name = m.name
						break
					}
					x -= m.wt
				}
				var ks []string
				switch name {
				case "setex8", "pipe8", "del8":
					ks = keys(r, 8)
				case "mget":
					ks = keys(r, *fMgetKeys)
				default:
					ks = keys(r, 1)
				}
				wg.Add(1)
				go func(name string, ks []string, intended time.Time) {
					defer wg.Done()
					d := pick()
					var err error
					if !*fFromIntended {
						intended = time.Now() // service time from actual issue (scheduler lag excluded)
					}
					switch name {
					case "set":
						err = d.Set(ctx, ks[0], val)
					case "get":
						err = d.Get(ctx, ks[0])
					case "setex8":
						err = d.SetEx8(ctx, ks, val, 300*time.Second)
					case "mget":
						err = d.MGet(ctx, ks)
					case "del":
						err = d.Del(ctx, ks[0])
					case "del8":
						err = d.Del8(ctx, ks)
					case "pipe8":
						err = d.Pipe8(ctx, ks)
					}
					if measuring.Load() {
						mus[name].Lock()
						ops[name].record(time.Since(intended), err)
						mus[name].Unlock()
					}
				}(name, ks, intended)
			}
		}
		tick.Stop()
		wg.Wait()
		for _, o := range ops {
			allOps = append(allOps, o)
		}
	default:
		fmt.Fprintln(os.Stderr, "unknown mode", *fMode)
		os.Exit(2)
	}

	secs := m1.t.Sub(m0.t).Seconds()
	merged := map[string]*opStats{}
	all := newOp("all", 1)
	var serverCmds int64
	for _, o := range allOps {
		if merged[o.name] == nil {
			merged[o.name] = newOp(o.name, o.cmds)
		}
		merged[o.name].merge(o)
		all.merge(o)
		serverCmds += o.n * o.cmds
	}
	res.Ops = map[string]pct{}
	for n, o := range merged {
		res.Ops[n] = summarize(o, secs)
	}
	res.All = summarize(all, secs)
	res.Calls, res.Errors = all.n, all.errs
	res.CallsPerSec = float64(all.n) / secs
	res.CmdsPerSec = float64(serverCmds) / secs
	cpuUs := float64(m1.ru - m0.ru)
	res.ClientCores = cpuUs / 1e6 / secs
	if all.n > 0 {
		res.UsPerCall = cpuUs / float64(all.n)
		res.UsPerCmd = cpuUs / float64(serverCmds)
	}
	res.Threads, res.ThreadsComm = threadDelta(m0.th, m1.th, secs)
	res.NumThreads = len(m1.th)
	res.Nodes = nodeDelta(statsAddrs, m0.nodes, m1.nodes, secs, *fMode == "smoke")
	if *fProfDir != "" {
		_ = os.MkdirAll(*fProfDir, 0o755)
		for _, p := range []string{"block", "mutex", "goroutine"} {
			if f, err := os.Create(filepath.Join(*fProfDir, p+".pb.gz")); err == nil {
				_ = pprof.Lookup(p).WriteTo(f, 0)
				f.Close()
			}
		}
	}
	res.PeakRSSKiB = peakRSS()
	const msUTC = "2006-01-02T15:04:05.000Z"
	res.WindowStart, res.WindowEnd = m0.t.UTC().Format(msUTC), m1.t.UTC().Format(msUTC)
	res.TLS, res.Topology = *fTLS, "cluster"
	if *fStandalone {
		res.Topology = "standalone"
	}
	if *fMode == "open" {
		res.Mix = fmt.Sprintf("%s (mget %d keys, value %d B)", *fMix, *fMgetKeys, *fValSize)
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", " ")
	_ = enc.Encode(res)
	for _, d := range drivers {
		d.Close()
	}
}

// peakRSS is this process's peak resident set (VmHWM) in KiB, or 0.
func peakRSS() int64 {
	b, err := os.ReadFile("/proc/self/status")
	if err != nil {
		return 0
	}
	for _, l := range strings.Split(string(b), "\n") {
		if strings.HasPrefix(l, "VmHWM:") {
			f := strings.Fields(l)
			if len(f) >= 2 {
				n, _ := strconv.ParseInt(f[1], 10, 64)
				return n
			}
		}
	}
	return 0
}
