package clickhouse

import (
	"context"
	"errors"
	"net"
	"testing"

	"multirag/internal/server"
)

func TestDisabledAndFailedInitNeverPublishAClient(t *testing.T) {
	t.Cleanup(func() {
		if err := Close(); err != nil {
			t.Error(err)
		}
	})
	for _, cfg := range []*server.ClickHouseConfig{nil, {}} {
		if err := Init(cfg, t.Context()); err != nil || GetDriver() != nil {
			t.Fatalf("disabled init: %v", err)
		}
	}
	cfg := &server.ClickHouseConfig{Enabled: true, Host: "127.0.0.1", Database: "analytics", User: "reader"}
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
