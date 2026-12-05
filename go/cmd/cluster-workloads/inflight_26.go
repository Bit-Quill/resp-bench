//go:build !glide25

package main

import glideconfig "github.com/valkey-io/valkey-glide/go/v2/config"

// applyInflight sets WithInflightRequestsLimit (GLIDE Go 2.6+ only).
func applyInflight(cfg *glideconfig.ClusterClientConfiguration, n int) *glideconfig.ClusterClientConfiguration {
	if n > 0 {
		return cfg.WithInflightRequestsLimit(uint32(n))
	}
	return cfg
}
