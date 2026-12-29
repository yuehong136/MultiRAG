//go:build integration

package redis_test

import (
	"context"
	"errors"
	"testing"
	"time"

	cache "multirag/internal/engine/redis"
	"multirag/internal/testsupport/scratch"
)

func TestRedisStreamRequestLifetime(t *testing.T) {
	env := scratch.New(t)
	ctx := t.Context()
	if cache.Get() != nil {
		t.Fatal("test requires an isolated Redis lifecycle")
	}
	if err := cache.InitWithConfig(ctx, env.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := cache.Close(); err != nil {
			t.Error(err)
		}
	})
	c := cache.Get()
	stream, other, id := env.Prefix+"-q", env.Prefix+"-invalid", env.Prefix+"-message"
	group := "workers"
	lock := env.Prefix + "-lock"
	env.Journal.Event("reserve-queue", map[string]any{"keys": []string{stream, other, lock, "dataset-published:" + id}})
	active, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan error, 1)
	go func() { _, err := c.QueueConsumer(active, stream, group, "idle", ""); done <- err }()
	deadline := time.Now().Add(2 * time.Second)
	for {
		groups, err := env.Redis.XInfoGroups(ctx, stream).Result()
		if err == nil && len(groups) == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("consumer did not start", err)
		}
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("blocked until stream timeout")
	}
	if err := env.Redis.Set(ctx, other, "not a stream", time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	if err := c.QueueDatasetTasks(ctx, []string{stream, other}, []map[string]any{{"id": id}, {"id": id + "-sibling"}}); err == nil {
		t.Fatal("invalid destination accepted")
	}
	if length, err := env.Redis.XLen(ctx, stream).Result(); err != nil || length != 0 {
		t.Fatal("partial publish", length, err)
	}
	if count, err := env.Redis.Exists(ctx, "dataset-published:"+id).Result(); err != nil || count != 0 {
		t.Fatal("orphaned marker", count, err)
	}
	for range 2 {
		if err := c.QueueDatasetTasks(ctx, []string{stream}, []map[string]any{{"id": id}}); err != nil {
			t.Fatal(err)
		}
	}
	if length, err := env.Redis.XLen(ctx, stream).Result(); err != nil || length != 1 {
		t.Fatal("duplicate publish", length, err)
	}
	msg, err := c.QueueConsumer(ctx, stream, group, "active", "")
	if err != nil || msg == nil || msg.GetMessage()["id"] != id {
		t.Fatal("missing item", err)
	}
	if msg.Ack(active) {
		t.Fatal("cancelled ack succeeded")
	}
	if err := c.RequeueMsg(active, stream, group, msg.GetMsgID()); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if pending, err := env.Redis.XPending(ctx, stream, group).Result(); err != nil || pending.Count != 1 {
		t.Fatal("lost pending job", err)
	}
	if !msg.Ack(ctx) {
		t.Fatal("active ack failed")
	}
	a := cache.NewDistributedLock(lock, "a", time.Minute, 0)
	b := cache.NewDistributedLock(lock, "b", time.Minute, time.Millisecond*20)
	if err := a.SpinAcquire(ctx); err != nil {
		t.Fatal(err)
	}
	if !errors.Is(b.SpinAcquire(ctx), context.DeadlineExceeded) || b.Release(ctx) {
		t.Fatal("foreign lock changed")
	}
	if owner, err := env.Redis.Get(ctx, lock).Result(); err != nil || owner != "a" {
		t.Fatal("lost owner", err)
	}
	if !a.Release(ctx) {
		t.Fatal("release failed")
	}
}
