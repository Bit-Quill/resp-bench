//go:build glide25

package main

import (
	"fmt"
	"os"

	glideconfig "github.com/valkey-io/valkey-glide/go/v2/config"
)

// applyInflight: GLIDE Go 2.5.x has no WithInflightRequestsLimit.
func applyInflight(cfg *glideconfig.ClusterClientConfiguration, n int) *glideconfig.ClusterClientConfiguration {
	if n > 0 {
		fmt.Fprintln(os.Stderr, "-inflight needs GLIDE Go 2.6+ (build without the glide25 tag)")
		os.Exit(2)
	}
	return cfg
}
