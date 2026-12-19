package component

import (
	"context"
	"errors"
	"testing"
	"testing/synctest"
	"time"
)

func TestRetryInvoker_HonorsContextCancellation(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		calls := 0
		inv := newRetryInvoker(invocationFunc(func(context.Context, ChatInvokeRequest) (*ChatInvokeResponse, error) {
			calls++
			time.AfterFunc(time.Second, cancel)
			return nil, errors.New("transient")
		}), 4, 30*time.Second)
		start := time.Now()
		_, err := inv.Invoke(ctx, ChatInvokeRequest{})
		if !errors.Is(err, context.Canceled) || calls != 1 || time.Since(start) != time.Second {
			t.Fatalf("err=%v calls=%d virtual elapsed=%s", err, calls, time.Since(start))
		}
	})
}

func TestRetryInvoker_ExponentialBackoff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var calls []time.Duration
		start := time.Now()
		innerErr := errors.New("transient")
		inv := newRetryInvoker(invocationFunc(func(context.Context, ChatInvokeRequest) (*ChatInvokeResponse, error) {
			calls = append(calls, time.Since(start))
			return nil, innerErr
		}), 3, 20*time.Millisecond)
		_, err := inv.Invoke(t.Context(), ChatInvokeRequest{})
		if !errors.Is(err, innerErr) || len(calls) != 4 {
			t.Fatalf("err=%v calls=%v", err, calls)
		}
		for i, ms := range []time.Duration{0, 20, 60, 140} {
			if calls[i] != ms*time.Millisecond {
				t.Fatalf("virtual schedule=%v", calls)
			}
		}
	})
}
