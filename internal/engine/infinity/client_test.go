package infinity

import (
	"context"
	"errors"

	"net"
	"testing"
	"time"

	serverconfig "multirag/internal/server/config"
)

func TestInfinityPoolConfiguration(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want int
	}{{"", 4}, {"1", 1}, {"32", 32}, {"-1", 4}, {"0", 4}, {"1.5", 4}, {"9999999999999999999999999999", 4}} {
		t.Setenv("INFINITY_POOL_MAX_SIZE", tc.raw)
		client, err := NewInfinityClient(&serverconfig.InfinityConfig{URI: "[::1]:23817"})
		if err != nil {
			t.Fatal(err)
		}
		if client.poolMaxOpen != tc.want || client.hostURI != "[::1]:23817" || client.pool.Stats().TotalConnections != 0 {
			t.Fatal(tc, client.pool.Stats())
		}
		if err := client.close(); err != nil {
			t.Fatal(err)
		}
		if err := client.close(); err != nil {
			t.Fatal(err)
		}
		if _, _, err := client.checkoutConn(t.Context(), "after close"); !errors.Is(err, net.ErrClosed) {
			t.Fatal(err)
		}
	}
	for _, uri := range []string{":23817", "127.0.0.1", "localhost:0", "localhost:65536", "localhost:http"} {
		if _, err := NewInfinityClient(&serverconfig.InfinityConfig{URI: uri}); err == nil {
			t.Errorf("accepted invalid address %q", uri)
		}
	}
	if _, err := NewInfinityClient(nil); err == nil {
		t.Fatal("missing configuration accepted")
	}
}

func TestInfinityPoolCancellationAndDeadlines(t *testing.T) {
	now := time.Now()
	bounded, cancel := ensureDeadline(context.Background(), defaultOperationTimeout)
	defer cancel()
	if deadline, ok := bounded.Deadline(); !ok || deadline.Before(now.Add(30*time.Second)) || deadline.After(time.Now().Add(30*time.Second)) {
		t.Fatal(deadline)
	}
	for _, d := range []time.Duration{time.Second, time.Minute} {
		deadline := now.Add(d)
		parent, stop := context.WithDeadline(t.Context(), deadline)
		wait, release := ensureDeadline(parent, time.Second)
		if got, ok := wait.Deadline(); !ok || !got.Equal(deadline) {
			t.Errorf("deadline changed: %v", got)
		}
		release()
		if parent.Err() != nil {
			t.Error("caller canceled")
		}
		stop()
	}
	client, err := NewInfinityClient(&serverconfig.InfinityConfig{})
	if err != nil {
		t.Fatal(err)
	}
	defer client.close()
	ctx, stop := context.WithCancel(t.Context())
	stop()
	if _, _, err := client.checkoutDatabase(ctx, "canceled"); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if err := client.WaitForHealthy(ctx, time.Minute); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if client.pool.Stats().TotalConnections != 0 {
		t.Fatal("dialed after cancellation")
	}
}
