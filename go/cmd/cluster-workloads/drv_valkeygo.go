package main

import (
	"context"
	"crypto/tls"
	"fmt"
	"net"
	"strconv"
	"strings"
	"time"

	"github.com/valkey-io/valkey-go"
)

type vkDrv struct{ c valkey.Client }

// tlsConfigFor returns nil without -tls. With -tls it verifies the server certificate
// against the system roots; the expected name is -tlsservername, or the host of the
// first -addrs entry when that is a DNS name (node addresses learned from the cluster
// topology may be IPs, so the seed's name is used for every node).
func tlsConfigFor(addr string) *tls.Config {
	if !*fTLS {
		return nil
	}
	name := *fTLSServerName
	if name == "" {
		h, _ := splitHostPort(addr)
		if net.ParseIP(h) == nil {
			name = h
		}
	}
	return &tls.Config{ServerName: name, MinVersion: tls.VersionTLS12}
}

func vkOption(addrs []string) valkey.ClientOption {
	// valkey-go defaults (auto-pipelining, cluster auto-detect); only the address,
	// TLS and, with -standalone, ForceSingleClient are set.
	return valkey.ClientOption{InitAddress: addrs, TLSConfig: tlsConfigFor(addrs[0]), ForceSingleClient: *fStandalone}
}

func newValkeyGo(addrs []string) (Driver, error) {
	if *fStandalone {
		addrs = addrs[:1]
	}
	c, err := valkey.NewClient(vkOption(addrs))
	if err != nil {
		return nil, err
	}
	return &vkDrv{c: c}, nil
}

func (d *vkDrv) Version() string { return "valkey-go/v1.0.80" }

func nilOK(err error) error {
	if err == nil || valkey.IsValkeyNil(err) {
		return nil
	}
	return err
}

func (d *vkDrv) Get(ctx context.Context, k string) error {
	return nilOK(d.c.Do(ctx, d.c.B().Get().Key(k).Build()).Error())
}

func (d *vkDrv) Set(ctx context.Context, k, v string) error {
	return d.c.Do(ctx, d.c.B().Set().Key(k).Value(v).Build()).Error()
}

func (d *vkDrv) multi(ctx context.Context, cmds valkey.Commands) error {
	for _, r := range d.c.DoMulti(ctx, cmds...) {
		if err := nilOK(r.Error()); err != nil {
			return err
		}
	}
	return nil
}

func (d *vkDrv) SetEx8(ctx context.Context, ks []string, v string, ttl time.Duration) error {
	cmds := make(valkey.Commands, len(ks))
	for i, k := range ks {
		cmds[i] = d.c.B().Set().Key(k).Value(v).Ex(ttl).Build()
	}
	return d.multi(ctx, cmds)
}

// MGet uses valkey-go's MGet helper: in cluster mode it groups keys by slot and sends
// one MGET per slot via DoMulti (the same split GLIDE does internally); on a
// standalone client it is one MGET.
func (d *vkDrv) MGet(ctx context.Context, ks []string) error {
	_, err := valkey.MGet(d.c, ctx, ks)
	return nilOK(err)
}

func (d *vkDrv) Del(ctx context.Context, k string) error {
	return d.c.Do(ctx, d.c.B().Del().Key(k).Build()).Error()
}

// Del8 is one DEL on a standalone client; in cluster mode it groups keys by hash slot
// and sends one DEL per slot in one DoMulti.
func (d *vkDrv) Del8(ctx context.Context, ks []string) error {
	if *fStandalone {
		return d.c.Do(ctx, d.c.B().Del().Key(ks...).Build()).Error()
	}
	groups := map[uint16][]string{}
	var order []uint16
	for _, k := range ks {
		s := keySlot(k)
		if _, ok := groups[s]; !ok {
			order = append(order, s)
		}
		groups[s] = append(groups[s], k)
	}
	cmds := make(valkey.Commands, 0, len(order))
	for _, s := range order {
		cmds = append(cmds, d.c.B().Del().Key(groups[s]...).Build())
	}
	return d.multi(ctx, cmds)
}

func (d *vkDrv) Pipe8(ctx context.Context, ks []string) error {
	cmds := make(valkey.Commands, len(ks))
	for i, k := range ks {
		cmds[i] = d.c.B().Get().Key(k).Build()
	}
	return d.multi(ctx, cmds)
}

func (d *vkDrv) Close() { d.c.Close() }

func splitHostPort(a string) (string, int) {
	i := strings.LastIndexByte(a, ':')
	p, _ := strconv.Atoi(a[i+1:])
	return a[:i], p
}

func newDriver(name string, addrs []string) (Driver, error) {
	switch name {
	case "glide":
		return newGlide(addrs)
	case "valkeygo":
		return newValkeyGo(addrs)
	case "goredis":
		return newGoRedis(addrs)
	}
	return nil, fmt.Errorf("unknown driver %q", name)
}

// prefill loads keys [0, -keys) with -value bytes using valkey-go DoMulti batches.
func prefill(addrs []string) {
	if *fStandalone {
		addrs = addrs[:1]
	}
	c, err := valkey.NewClient(vkOption(addrs))
	if err != nil {
		fmt.Println("connect:", err)
		return
	}
	defer c.Close()
	val := strings.Repeat("v", *fValSize)
	ctx := context.Background()
	t := time.Now()
	jobs := make(chan int, 1024)
	done := make(chan int64)
	for w := 0; w < *fWorkers; w++ {
		go func() {
			var errs int64
			for start := range jobs {
				cmds := make(valkey.Commands, 0, 100)
				for i := start; i < start+100 && i < *fKeys; i++ {
					cmds = append(cmds, c.B().Set().Key(*fPrefix+strconv.Itoa(i)).Value(val).Build())
				}
				for _, r := range c.DoMulti(ctx, cmds...) {
					if r.Error() != nil {
						errs++
					}
				}
			}
			done <- errs
		}()
	}
	for i := 0; i < *fKeys; i += 100 {
		jobs <- i
	}
	close(jobs)
	var errs int64
	for w := 0; w < *fWorkers; w++ {
		errs += <-done
	}
	fmt.Printf("{\"prefill_keys\":%d,\"value\":%d,\"prefix\":%q,\"errors\":%d,\"secs\":%.1f}\n", *fKeys, *fValSize, *fPrefix, errs, time.Since(t).Seconds())
}
