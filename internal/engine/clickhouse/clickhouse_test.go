package clickhouse

import (
	"context"
	"errors"
	"net"
	"testing"
)

func TestDisabledAndFailedInitNeverPublishAClient(t *testing.T) {
	t.Cleanup(func() {
		if err := Close(); err != nil {
			t.Error(err)
		}
	})
	for _, cfg := range []*Config{nil, {}} {
		if err := Init(cfg, t.Context()); err != nil || GetDriver() != nil {
			t.Fatalf("disabled init: %v", err)
		}
	}
	cfg := &Config{Enabled: true, Host: "127.0.0.1", Database: "analytics", User: "reader"}
	if err := Init(cfg, t.Context()); err == nil {
		t.Fatal("accepted invalid port")
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cfg.Port = listener.Addr().(*net.TCPAddr).Port
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(t.Context())
	cancel()
	if err := Init(cfg, canceled); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled init: %v", err)
	}
	for range 2 {
		if err := Init(cfg, t.Context()); err == nil || GetDriver() != nil {
			t.Fatalf("failed init published a client: %v", err)
		}
		if err := GetDriver().Ping(t.Context()); err == nil {
			t.Fatal("unconnected driver ping succeeded")
		}
		if _, err := GetDriver().Status(); err == nil {
			t.Fatal("unconnected driver reported health")
		}
		if err := Close(); err != nil {
			t.Fatal(err)
		}
	}
}

func TestConfigRejectsDSNAndCredentialHosts(t *testing.T) {
	for _, host := range []string{"", "-", "tcp://host", "user:secret@server", "host:9000", "host/path"} {
		if (Config{Host: host, Port: 9000}).ValidEndpoint() {
			t.Errorf("invalid ClickHouse host accepted: %q", host)
		}
	}
	for _, host := range []string{"127.0.0.1", "::1", "private.db.local"} {
		if !(Config{Host: host, Port: 9440, Secure: true}).ValidEndpoint() {
			t.Errorf("valid ClickHouse host rejected: %q", host)
		}
	}
}
