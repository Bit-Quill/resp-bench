package main

import (
	"context"
	"time"

	glide "github.com/valkey-io/valkey-glide/go/v2"
	glideconfig "github.com/valkey-io/valkey-glide/go/v2/config"
	"github.com/valkey-io/valkey-glide/go/v2/options"
	"github.com/valkey-io/valkey-glide/go/v2/pipeline"
)

// glideVersion is set with -ldflags "-X main.glideVersion=..." by the build script.
var glideVersion = "unknown"

type glideDrv struct {
	c     *glide.ClusterClient
	setEx options.SetOptions
}

func newGlide(addrs []string) (Driver, error) {
	cfg := glideconfig.NewClusterClientConfiguration()
	for _, a := range addrs {
		h, p := splitHostPort(a)
		cfg = cfg.WithAddress(&glideconfig.NodeAddress{Host: h, Port: p})
	}
	if *fTimeout > 0 {
		cfg = cfg.WithRequestTimeout(*fTimeout)
	}
	cfg = applyInflight(cfg, *fInflight)
	c, err := glide.NewClusterClient(cfg)
	if err != nil {
		return nil, err
	}
	// Serialize the first command (GLIDE 2.5.3 lazily inits an OTel global without a lock).
	_, _ = c.Ping(context.Background())
	return &glideDrv{c: c, setEx: *options.NewSetOptions().SetExpiry(options.NewExpiryIn(300 * time.Second))}, nil
}

func (d *glideDrv) Version() string { return "valkey-glide-go/" + glideVersion }

func (d *glideDrv) Get(ctx context.Context, k string) error {
	_, err := d.c.Get(ctx, k)
	return err
}

func (d *glideDrv) Set(ctx context.Context, k, v string) error {
	_, err := d.c.Set(ctx, k, v)
	return err
}

func (d *glideDrv) SetEx8(ctx context.Context, ks []string, v string, ttl time.Duration) error {
	b := pipeline.NewClusterBatch(false)
	for _, k := range ks {
		b.SetWithOptions(k, v, d.setEx)
	}
	_, err := d.c.Exec(ctx, *b, true)
	return err
}

func (d *glideDrv) MGet(ctx context.Context, ks []string) error {
	_, err := d.c.MGet(ctx, ks)
	return err
}

func (d *glideDrv) Del(ctx context.Context, k string) error {
	_, err := d.c.Del(ctx, []string{k})
	return err
}

// Del8 is one multi-key DEL; GLIDE splits it by slot in the core.
func (d *glideDrv) Del8(ctx context.Context, ks []string) error {
	_, err := d.c.Del(ctx, ks)
	return err
}

func (d *glideDrv) Pipe8(ctx context.Context, ks []string) error {
	b := pipeline.NewClusterBatch(false)
	for _, k := range ks {
		b.Get(k)
	}
	_, err := d.c.Exec(ctx, *b, true)
	return err
}

func (d *glideDrv) Close() { d.c.Close() }
