//go:build harness_nats

package events

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"multirag/internal/harness/internal/harnesstest"
)

func TestJetStreamReadback(t *testing.T) {
	url := os.Getenv("HARNESS_TEST_NATS_URL")
	if url == "" {
		t.Fatal("HARNESS_TEST_NATS_URL must point to an isolated JetStream server")
	}
	conn, err := nats.Connect(url, nats.NoReconnect())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	name := "test_" + uuid.NewString()
	harnesstest.Record(t, "reserve", "jetstream", name)
	store, err := NewNATSEventStore(conn, name)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		cleanup, stop := context.WithTimeout(t.Context(), 3*time.Second)
		defer stop()
		if err := store.js.DeleteStream(cleanup, name); err != nil {
			t.Error(err)
			return
		}
		if _, err := store.js.Stream(cleanup, name); !errors.Is(err, jetstream.ErrStreamNotFound) {
			t.Errorf("stream cleanup: %v", err)
			return
		}
		harnesstest.Record(t, "released", "jetstream", name)
	}()
	reader, err := nats.Connect(url, nats.NoReconnect())
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	testStoreReadback(t, ctx, store, func() EventStore {
		fresh, err := NewNATSEventStore(reader, name)
		if err != nil {
			t.Fatal(err)
		}
		return fresh
	})
	if err := store.GC(ctx, time.Hour); err != nil {
		t.Fatal(err)
	}
	info, err := store.stream.Info(ctx)
	if err != nil || info.Config.MaxAge != time.Hour {
		t.Fatal("retention change not persisted", err)
	}
}
