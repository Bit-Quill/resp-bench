package main

import (
	"context"
	"errors"
	"time"

	"github.com/redis/go-redis/v9"
)

// goRedisDrv drives a go-redis ClusterClient (default) or, with -standalone, a
// Client connected to the first address. Options are the library defaults except
// the address and TLS.
type goRedisDrv struct {
	c  redis.UniversalClient
	cl *redis.ClusterClient
	sc *redis.Client
}

func newGoRedis(addrs []string) (Driver, error) {
	d := &goRedisDrv{}
	if *fStandalone {
		d.sc = redis.NewClient(&redis.Options{Addr: addrs[0], TLSConfig: tlsConfigFor(addrs[0])})
		d.c = d.sc
	} else {
		d.cl = redis.NewClusterClient(&redis.ClusterOptions{Addrs: addrs, TLSConfig: tlsConfigFor(addrs[0])})
		d.c = d.cl
	}
	if err := d.c.Ping(context.Background()).Err(); err != nil {
		return nil, err
	}
	return d, nil
}

func (d *goRedisDrv) Version() string { return "go-redis/v" + redis.Version() }

// Info reports the resolved pool size (defaults are applied by the constructor).
func (d *goRedisDrv) Info() map[string]any {
	if d.sc != nil {
		o := d.sc.Options()
		return map[string]any{"pool_size": o.PoolSize, "min_idle_conns": o.MinIdleConns, "protocol": o.Protocol, "standalone": true}
	}
	o := d.cl.Options()
	return map[string]any{"pool_size_per_node": o.PoolSize, "min_idle_conns": o.MinIdleConns, "protocol": o.Protocol}
}

func redisNilOK(err error) error {
	if err == nil || errors.Is(err, redis.Nil) {
		return nil
	}
	return err
}

func (d *goRedisDrv) Get(ctx context.Context, k string) error {
	return redisNilOK(d.c.Get(ctx, k).Err())
}

func (d *goRedisDrv) Set(ctx context.Context, k, v string) error {
	return d.c.Set(ctx, k, v, 0).Err()
}

func (d *goRedisDrv) pipeErr(cmds []redis.Cmder, err error) error {
	if err := redisNilOK(err); err != nil {
		return err
	}
	for _, c := range cmds {
		if err := redisNilOK(c.Err()); err != nil {
			return err
		}
	}
	return nil
}

func (d *goRedisDrv) SetEx8(ctx context.Context, ks []string, v string, ttl time.Duration) error {
	cmds, err := d.c.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, k := range ks {
			p.Set(ctx, k, v, ttl)
		}
		return nil
	})
	return d.pipeErr(cmds, err)
}

// slotGroups groups keys by hash slot, in first-seen order.
func slotGroups(ks []string) (map[uint16][]string, []uint16) {
	groups := map[uint16][]string{}
	var order []uint16
	for _, k := range ks {
		s := keySlot(k)
		if _, ok := groups[s]; !ok {
			order = append(order, s)
		}
		groups[s] = append(groups[s], k)
	}
	return groups, order
}

// MGet is one MGET on a standalone client. In cluster mode it groups keys by hash
// slot and sends one MGET per slot in one pipeline: go-redis ClusterClient does not
// split a cross-slot MGET itself (it would fail with CROSSSLOT). This is the same
// split GLIDE and the valkey-go MGet helper do.
func (d *goRedisDrv) MGet(ctx context.Context, ks []string) error {
	if d.sc != nil {
		return redisNilOK(d.sc.MGet(ctx, ks...).Err())
	}
	groups, order := slotGroups(ks)
	if len(order) == 1 {
		return redisNilOK(d.c.MGet(ctx, groups[order[0]]...).Err())
	}
	cmds, err := d.c.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, s := range order {
			p.MGet(ctx, groups[s]...)
		}
		return nil
	})
	return d.pipeErr(cmds, err)
}

func (d *goRedisDrv) Del(ctx context.Context, k string) error {
	return d.c.Del(ctx, k).Err()
}

// Del8 is one DEL on a standalone client; in cluster mode one DEL per hash slot in
// one pipeline.
func (d *goRedisDrv) Del8(ctx context.Context, ks []string) error {
	if d.sc != nil {
		return d.sc.Del(ctx, ks...).Err()
	}
	groups, order := slotGroups(ks)
	if len(order) == 1 {
		return d.c.Del(ctx, groups[order[0]]...).Err()
	}
	cmds, err := d.c.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, s := range order {
			p.Del(ctx, groups[s]...)
		}
		return nil
	})
	return d.pipeErr(cmds, err)
}

func (d *goRedisDrv) Pipe8(ctx context.Context, ks []string) error {
	cmds, err := d.c.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, k := range ks {
			p.Get(ctx, k)
		}
		return nil
	})
	return d.pipeErr(cmds, err)
}

func (d *goRedisDrv) Close() { _ = d.c.Close() }

// keySlot is the cluster hash slot (CRC16/XMODEM of the key or its {hash tag}, mod 16384).
func keySlot(key string) uint16 {
	if s := indexByte(key, '{'); s >= 0 {
		if e := indexByte(key[s+1:], '}'); e > 0 {
			key = key[s+1 : s+1+e]
		}
	}
	var crc uint16
	for i := 0; i < len(key); i++ {
		crc ^= uint16(key[i]) << 8
		for b := 0; b < 8; b++ {
			if crc&0x8000 != 0 {
				crc = crc<<1 ^ 0x1021
			} else {
				crc <<= 1
			}
		}
	}
	return crc & 16383
}

func indexByte(s string, c byte) int {
	for i := 0; i < len(s); i++ {
		if s[i] == c {
			return i
		}
	}
	return -1
}
