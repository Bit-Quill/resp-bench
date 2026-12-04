package main

import "testing"

func TestKeySlot(t *testing.T) {
	// Reference values from the cluster specification (CRC16/XMODEM mod 16384).
	cases := map[string]uint16{"123456789": 0x31C3 & 16383, "foo": 12182, "bar": 5061, "": 0}
	for k, want := range cases {
		if got := keySlot(k); got != want {
			t.Errorf("keySlot(%q) = %d, want %d", k, got, want)
		}
	}
	if keySlot("{user1000}.following") != keySlot("{user1000}.followers") {
		t.Error("hash tag ignored")
	}
}

func TestSlotGroups(t *testing.T) {
	g, order := slotGroups([]string{"{a}1", "{b}1", "{a}2"})
	if len(order) != 2 || len(g[keySlot("a")]) != 2 || order[0] != keySlot("a") {
		t.Fatalf("groups %v order %v", g, order)
	}
}

func TestTLSConfigFor(t *testing.T) {
	old, oldName := *fTLS, *fTLSServerName
	defer func() { *fTLS, *fTLSServerName = old, oldName }()

	*fTLS = false
	if tlsConfigFor("cache.example.com:6379") != nil {
		t.Error("TLS config without -tls")
	}
	*fTLS = true
	if c := tlsConfigFor("cache.example.com:6379"); c == nil || c.ServerName != "cache.example.com" {
		t.Errorf("server name from DNS seed: %+v", c)
	}
	if c := tlsConfigFor("10.0.0.1:6379"); c == nil || c.ServerName != "" {
		t.Errorf("IP seed must leave the name to crypto/tls: %+v", c)
	}
	*fTLSServerName = "override.example.com"
	if c := tlsConfigFor("10.0.0.1:6379"); c.ServerName != "override.example.com" {
		t.Errorf("override ignored: %q", c.ServerName)
	}
}

func TestSplitHostPort(t *testing.T) {
	h, p := splitHostPort("node-1.example.com:7001")
	if h != "node-1.example.com" || p != 7001 {
		t.Errorf("got %q %d", h, p)
	}
}
