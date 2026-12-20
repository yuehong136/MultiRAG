package syncer

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestPollStopsAtCancellationAndSurfacesErrors(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	calls := 0
	s := NewSyncer(4, time.Millisecond)
	err := s.poll(ctx, func(context.Context) error {
		calls++
		if calls == 2 {
			cancel()
		}
		return nil
	})
	if err != nil || calls != 2 {
		t.Fatal(calls, err)
	}
	failure := errors.New("read failed")
	if !errors.Is(s.poll(context.Background(), func(context.Context) error { return failure }), failure) {
		t.Fatal("lost read error")
	}
	if NewSyncer(0, 0).poll(ctx, nil) == nil {
		t.Fatal("accepted invalid config")
	}
}

func TestWorkerIDs(t *testing.T) {
	a, b := NewSyncer(1, time.Second), NewSyncer(1, time.Second)
	if a.id == b.id || len(a.id) != 32 || len(b.id) != 32 {
		t.Fatal("worker identities must be independent")
	}
}
