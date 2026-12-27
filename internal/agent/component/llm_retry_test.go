package component

import (
	"context"
	"errors"
	"testing"
	"testing/synctest"
	"time"

	"gorm.io/gorm"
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
		_, err := inv.Invoke(ctx, nil, ChatInvokeRequest{})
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
		_, err := inv.Invoke(t.Context(), nil, ChatInvokeRequest{})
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

type retryDBRecorder struct {
	handles []*gorm.DB
}

func (r *retryDBRecorder) Invoke(_ context.Context, db *gorm.DB, _ ChatInvokeRequest) (*ChatInvokeResponse, error) {
	r.handles = append(r.handles, db)
	if len(r.handles) == 1 {
		return nil, errors.New("transient")
	}
	return &ChatInvokeResponse{}, nil
}

func TestRetryInvokerPreservesConnection(t *testing.T) {
	db := &gorm.DB{}
	recorder := &retryDBRecorder{}
	_, err := newRetryInvoker(recorder, 1, 0).Invoke(t.Context(), db, ChatInvokeRequest{})
	if err != nil || len(recorder.handles) != 2 || recorder.handles[0] != db || recorder.handles[1] != db {
		t.Fatalf("retry changed connection: %v, attempts=%d", err, len(recorder.handles))
	}
}

func TestRetryStopsAfterStreamOutput(t *testing.T) {
	for _, delta := range [][2]string{{"text", ""}, {"", "reasoning"}} {
		count := 0
		sentinel := errors.New("stream closed")
		inv := newRetryInvoker(invocationFunc(func(_ context.Context, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
			count++
			if err := req.emit(delta[0], delta[1]); err != nil {
				t.Fatal(err)
			}
			return &ChatInvokeResponse{}, sentinel
		}), 3, 0)
		got, err := inv.Invoke(t.Context(), nil, ChatInvokeRequest{emit: func(string, string) error { return nil }})
		if got != nil || !errors.Is(err, sentinel) || count != 1 {
			t.Fatal(got, err, count)
		}
	}
}
