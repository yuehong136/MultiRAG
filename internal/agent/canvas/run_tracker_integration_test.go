//go:build integration

package canvas

import (
	"context"
	"testing"
	"time"

	"multirag/internal/testsupport/scratch"
)

func TestRunTrackerRedisLifetime(t *testing.T) {
	f := scratch.New(t)
	ctx := t.Context()
	id := f.Prefix + "run"
	key := runKey(id)
	const lifetime = 2 * time.Minute
	tracker := NewRunTrackerWithClient(f.Redis, lifetime)
	if n, err := f.Redis.Exists(ctx, key).Result(); n != 0 || err != nil {
		t.Fatal("run id collision", n, err)
	}
	f.Journal.Event("reserve-run-key", map[string]any{"key": key})
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		if err := f.Redis.Del(cleanup, key).Err(); err != nil {
			t.Error(err)
		}
		if n, err := f.Redis.Exists(cleanup, key).Result(); n != 0 || err != nil {
			t.Error("run key remained", n, err)
		}
	})
	for _, step := range []struct {
		write       func() error
		field, want string
	}{
		{func() error { return tracker.Start(ctx, id, "canvas", "tenant", "parent") }, "tenant_id", "tenant"},
		{func() error { return tracker.AttachCheckpoint(ctx, id, "saved") }, "checkpoint_id", "saved"},
		{func() error { return tracker.AttachInterrupt(ctx, id, "paused") }, runFieldInterruptID, "paused"},
		{func() error { return tracker.MarkSucceeded(ctx, id) }, "status", runStatusSucceeded},
		{func() error { return tracker.MarkFailed(ctx, id, "stopped") }, "failure_reason", "stopped"},
		{func() error { return tracker.MarkCancelled(ctx, id) }, "cancel_requested", "1"},
	} {
		for _, missing := range []bool{true, false} {
			if missing {
				if err := f.Redis.Del(ctx, key).Err(); err != nil {
					t.Fatal(err)
				}
			} else if ok, err := f.Redis.PExpire(ctx, key, 10*time.Second).Result(); !ok || err != nil {
				t.Fatal("shorten TTL", ok, err)
			}
			if err := step.write(); err != nil {
				t.Fatal(err)
			}
			if got, err := f.Redis.HGet(ctx, key, step.field).Result(); err != nil || got != step.want {
				t.Fatalf("field %s: %q %v", step.field, got, err)
			}
			if ttl, err := f.Redis.PTTL(ctx, key).Result(); err != nil || ttl < lifetime-time.Second*10 || ttl > lifetime {
				t.Fatalf("field %s: TTL %v, err %v", step.field, ttl, err)
			}
		}
	}
	if err := f.Redis.Set(ctx, key, "opaque", 0).Err(); err != nil {
		t.Fatal(err)
	}
	if err := tracker.MarkSucceeded(ctx, id); err == nil {
		t.Fatal("wrong-type mutation succeeded")
	}
	if value, err := f.Redis.Get(ctx, key).Result(); err != nil || value != "opaque" {
		t.Fatal("wrong-type value mutated", err)
	}
	if ttl, err := f.Redis.PTTL(ctx, key).Result(); err != nil || ttl != -1 {
		t.Fatal("wrong-type TTL mutated", ttl, err)
	}
}
