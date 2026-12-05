package main

import (
	"context"
	"fmt"
	"os"
	"time"

	glide "github.com/valkey-io/valkey-glide/go/v2"
	glideconfig "github.com/valkey-io/valkey-glide/go/v2/config"
	"github.com/valkey-io/valkey-glide/go/v2/options"
	"github.com/valkey-io/valkey-glide/go/v2/pipeline"
)

// glideVersion is set with -ldflags "-X main.glideVersion=..." by the build script.
var glideVersion = "unknown"

// glideDrv drives one GLIDE client: a ClusterClient (default) or, with -standalone,
// a standalone Client connected to the first address.
type glideDrv struct {
	cc    *glide.ClusterClient
	sc    *glide.Client
	setEx options.SetOptions
}

func newGlide(addrs []string) (Driver, error) {
	d := &glideDrv{setEx: *options.NewSetOptions().SetExpiry(options.NewExpiryIn(300 * time.Second))}
	if *fStandalone {
		if *fInflight > 0 {
			fmt.Fprintln(os.Stderr, "-inflight is only wired for cluster mode")
			os.Exit(2)
		}
		cfg := glideconfig.NewClientConfiguration()
		h, p := splitHostPort(addrs[0])
		cfg = cfg.WithAddress(&glideconfig.NodeAddress{Host: h, Port: p})
		if *fTLS {
			cfg = cfg.WithUseTLS(true)
		}
		if *fTimeout > 0 {
			cfg = cfg.WithRequestTimeout(*fTimeout)
		}
		c, err := glide.NewClient(cfg)
		if err != nil {
			return nil, err
		}
		// Serialize the first command (GLIDE 2.5.3 lazily inits an OTel global without a lock).
		_, _ = c.Ping(context.Background())
		d.sc = c
		return d, nil
	}
	cfg := glideconfig.NewClusterClientConfiguration()
	for _, a := range addrs {
		h, p := splitHostPort(a)
		cfg = cfg.WithAddress(&glideconfig.NodeAddress{Host: h, Port: p})
	}
	if *fTLS {
		cfg = cfg.WithUseTLS(true)
	}
	if *fTimeout > 0 {
		cfg = cfg.WithRequestTimeout(*fTimeout)
	}
	cfg = applyInflight(cfg, *fInflight)
	c, err := glide.NewClusterClient(cfg)
	if err != nil {
		return nil, err
	}
	_, _ = c.Ping(context.Background())
	d.cc = c
	return d, nil
}

func (d *glideDrv) Version() string { return "valkey-glide-go/" + glideVersion }

func (d *glideDrv) Get(ctx context.Context, k string) error {
	var err error
	if d.sc != nil {
		_, err = d.sc.Get(ctx, k)
	} else {
		_, err = d.cc.Get(ctx, k)
	}
	return err
}

func (d *glideDrv) Set(ctx context.Context, k, v string) error {
	var err error
	if d.sc != nil {
		_, err = d.sc.Set(ctx, k, v)
	} else {
		_, err = d.cc.Set(ctx, k, v)
	}
	return err
}

// SetEx8 sends 8 SET ... EX commands as one non-atomic batch.
func (d *glideDrv) SetEx8(ctx context.Context, ks []string, v string, ttl time.Duration) error {
	var err error
	if d.sc != nil {
		b := pipeline.NewStandaloneBatch(false)
		for _, k := range ks {
			b.SetWithOptions(k, v, d.setEx)
		}
		_, err = d.sc.Exec(ctx, *b, true)
	} else {
		b := pipeline.NewClusterBatch(false)
		for _, k := range ks {
			b.SetWithOptions(k, v, d.setEx)
		}
		_, err = d.cc.Exec(ctx, *b, true)
	}
	return err
}

// MGet is one MGET call; in cluster mode GLIDE's core splits it by slot.
func (d *glideDrv) MGet(ctx context.Context, ks []string) error {
	var err error
	if d.sc != nil {
		_, err = d.sc.MGet(ctx, ks)
	} else {
		_, err = d.cc.MGet(ctx, ks)
	}
	return err
}

func (d *glideDrv) Del(ctx context.Context, k string) error {
	return d.Del8(ctx, []string{k})
}

// Del8 is one multi-key DEL; in cluster mode GLIDE's core splits it by slot.
func (d *glideDrv) Del8(ctx context.Context, ks []string) error {
	var err error
	if d.sc != nil {
		_, err = d.sc.Del(ctx, ks)
	} else {
		_, err = d.cc.Del(ctx, ks)
	}
	return err
}

// Pipe8 sends 8 GETs as one non-atomic batch.
func (d *glideDrv) Pipe8(ctx context.Context, ks []string) error {
	var err error
	if d.sc != nil {
		b := pipeline.NewStandaloneBatch(false)
		for _, k := range ks {
			b.Get(k)
		}
		_, err = d.sc.Exec(ctx, *b, true)
	} else {
		b := pipeline.NewClusterBatch(false)
		for _, k := range ks {
			b.Get(k)
		}
		_, err = d.cc.Exec(ctx, *b, true)
	}
	return err
}

func (d *glideDrv) Close() {
	if d.sc != nil {
		d.sc.Close()
	} else {
		d.cc.Close()
	}
}
