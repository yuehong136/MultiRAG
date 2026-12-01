package checkpoint

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

type blockingNATSKeyValue struct {
	jetstream.KeyValue
	started chan struct{}
	stopped chan struct{}
}

func (kv *blockingNATSKeyValue) Keys(ctx context.Context, _ ...jetstream.WatchOpt) ([]string, error) {
	close(kv.started)
	<-ctx.Done()
	close(kv.stopped)
	return nil, ctx.Err()
}

func TestNATSSaverCloseCancelsActiveGC(t *testing.T) {
	kv := &blockingNATSKeyValue{started: make(chan struct{}), stopped: make(chan struct{})}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	saver := &NATSSaver{kv: kv, cancelGC: cancel}
	saver.wg.Add(1)
	go saver.runGC(ctx, time.Millisecond)
	select {
	case <-kv.started:
	case <-time.After(time.Second):
		t.Fatal("GC did not start")
	}

	var callers sync.WaitGroup
	done := make(chan struct{})
	callers.Go(func() { _ = saver.Close() })
	callers.Go(func() { _ = saver.Close() })
	go func() {
		callers.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Close did not cancel in-flight KV work")
	}
	select {
	case <-kv.stopped:
	default:
		t.Fatal("Close returned before GC released the watcher")
	}
}
