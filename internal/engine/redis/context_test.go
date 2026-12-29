package redis

import (
	"context"
	"errors"
	"reflect"
	"sync"
	"testing"
	"time"
)

func TestRedisCancelledBeforeInitOrWrite(t *testing.T) {
	resetRedisLifecycle(t)
	instance, journal := newRegisteredRedis(t)
	cfg := redisTestConfig(t, instance)
	ctx := t.Context()
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	if !errors.Is(InitWithConfig(stopped, cfg), context.Canceled) || IsEnabled() || instance.CurrentConnectionCount() != 0 {
		t.Fatal("cancelled init connected or published a client")
	}
	if err := InitWithConfig(ctx, cfg); err != nil {
		t.Fatal(err)
	}
	c := Get()
	journal.Event("reserve-redis-context-keys", map[string]any{"keys": []string{"item", "obj", "members", "scores", "numbers", "q", "dataset-published:job", "bucket"}})
	if !c.Health(ctx) || c.Health(stopped) || c.Type() != "redis" || len(instance.Keys()) != 0 {
		t.Fatal("unexpected probe effects")
	}
	if !c.Transaction(ctx, "item", "first", time.Minute) || c.Transaction(ctx, "item", "other", time.Hour) {
		t.Fatal("wrong insert winner")
	}
	if !c.SetObj(ctx, "obj", []int{1, 2}, 0) || !c.SAdd(ctx, "members", "1") || !c.ZAdd(ctx, "scores", "a", 1) {
		t.Fatal("fixture write")
	}
	var result []int
	if !c.GetObj(ctx, "obj", &result) || !reflect.DeepEqual(result, []int{1, 2}) || !c.SIsMember(ctx, "members", "1") || c.ZCount(ctx, "scores", 0, 2) != 1 {
		t.Fatal("readback")
	}
	if c.Set(stopped, "item", "after", 0) || c.SetObj(stopped, "obj", nil, 0) || c.Expire(stopped, "item", time.Hour) || c.Delete(stopped, "item") || c.SAdd(stopped, "members", "2") || c.SRem(stopped, "members", "1") || c.ZAdd(stopped, "scores", "b", 3) || c.ZRemRangeByScore(stopped, "scores", 0, 2) > 0 {
		t.Fatal("cancelled mutation reported success")
	}
	if _, err := c.ZPopMin(stopped, "scores", 1); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := c.IncrBy(stopped, "numbers", 2); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := c.DecrBy(stopped, "numbers", 2); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := c.SetNX(stopped, "numbers", "0", 0); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := c.DeleteIfEqual(stopped, "item", "first"); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if err := c.QueueDatasetTasks(stopped, []string{"q"}, []map[string]any{{"id": "job"}}); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := c.QueueConsumer(stopped, "q", "g", "c", ""); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if ok, _ := NewTokenBucket("bucket", 3, 1).Allow(stopped, 1); ok {
		t.Fatal("cancelled rate limit allowed")
	}
	if len(instance.Keys()) != 4 || instance.TTL("item") != time.Minute {
		t.Fatal("unexpected keys or expiration", instance.Keys())
	}
	if got, err := instance.Get("item"); err != nil || got != "first" {
		t.Fatal("overwritten item", err)
	}
	if got, err := instance.Get("obj"); err != nil || got != "[1,2]" {
		t.Fatal("overwritten object", err)
	}
	if got, err := instance.Members("members"); err != nil || !reflect.DeepEqual(got, []string{"1"}) {
		t.Fatal(got, err)
	}
	if got, err := instance.ZMembers("scores"); err != nil || !reflect.DeepEqual(got, []string{"a"}) {
		t.Fatal(got, err)
	}
	if err := Close(); err != nil || c.Health(ctx) {
		t.Fatal("closed client reported ready", err)
	}
	if ok, err := c.SetNX(ctx, "numbers", "0", 0); ok || err == nil {
		t.Fatal("connection failure treated as contention")
	}
}

func TestRedisLockLifetimeAndIDFloor(t *testing.T) {
	instance, journal := newRegisteredRedis(t)
	resetRedisLifecycle(t)
	ctx := t.Context()
	if err := InitWithConfig(ctx, redisTestConfig(t, instance)); err != nil {
		t.Fatal(err)
	}
	journal.Event("reserve-redis-lock-keys", map[string]any{"keys": []string{"claim", "id:doc"}})
	first := NewDistributedLock("claim", "old", time.Minute, 0)
	second := NewDistributedLock("claim", "new", time.Minute, time.Millisecond*20)
	if err := first.SpinAcquire(ctx); err != nil {
		t.Fatal(err)
	}
	if err := second.SpinAcquire(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal("contended lock must time out", err)
	}
	instance.FastForward(2 * time.Minute)
	if ok, err := second.Acquire(ctx); !ok || err != nil {
		t.Fatal(err)
	}
	if first.Release(ctx) {
		t.Fatal("stale owner released a new claim")
	}
	if v, err := instance.Get("claim"); err != nil || v != "new" {
		t.Fatal("lost new owner", err)
	}
	if !second.Release(ctx) || instance.Exists("claim") {
		t.Fatal("failed to release current owner")
	}

	floor := int64(1<<53 + 1)
	var wg sync.WaitGroup
	c := Get()
	ids := make(chan int64, 8)
	for range cap(ids) {
		wg.Go(func() { ids <- c.GenerateAutoIncrementID(ctx, "id", "doc", 1, &floor) })
	}
	wg.Wait()
	close(ids)
	seen := map[int64]bool{}
	for id := range ids {
		if id < floor || id >= floor+int64(cap(ids)) || seen[id] {
			t.Fatalf("invalid id %d", id)
		}
		seen[id] = true
	}
	if len(seen) != cap(ids) {
		t.Fatal(seen)
	}
}

func TestStreamErrorsAndRetry(t *testing.T) {
	instance, journal := newRegisteredRedis(t)
	resetRedisLifecycle(t)
	ctx := t.Context()
	if err := InitWithConfig(ctx, redisTestConfig(t, instance)); err != nil {
		t.Fatal(err)
	}
	journal.Event("reserve-redis-stream-keys", map[string]any{"keys": []string{"q", "q2", "dataset-published:task1"}})
	c := Get()
	if !c.Set(ctx, "q2", "wrong type", 0) {
		t.Fatal("setup")
	}
	add := func() error {
		return c.QueueDatasetTasks(ctx, []string{"q", "q2"}, []map[string]any{{"id": "task1"}, {"id": "task2"}})
	}
	if add() == nil || instance.Exists("q") || instance.Exists("dataset-published:task1") {
		t.Fatal("partial batch after rejected stream")
	}
	if !c.Delete(ctx, "q2") {
		t.Fatal("cleanup")
	}
	for range 2 {
		if err := add(); err != nil {
			t.Fatal(err)
		}
	}
	for _, k := range []string{"q", "q2"} {
		if l, err := c.client.XLen(ctx, k).Result(); l != 1 || err != nil {
			t.Fatal(k, l, err)
		}
	}
	read := func() *Message {
		msg, err := c.QueueConsumer(ctx, "q", "g", "reader", "")
		if err != nil || msg == nil || msg.GetMessage()["id"] != "task1" {
			t.Fatalf("read %v %v", msg, err)
		}
		return msg
	}
	msg := read()
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	if msg.Ack(stopped) || !errors.Is(c.RequeueMsg(stopped, "q", "g", msg.GetMsgID()), context.Canceled) {
		t.Fatal("cancelled requeue")
	}
	if rows, err := c.GetPendingMsg(ctx, "q", "g"); err != nil || len(rows) != 1 || rows[0].ID != msg.GetMsgID() {
		t.Fatal("loss before successful retry", rows, err)
	}
	if err := c.RequeueMsg(ctx, "q", "g", msg.GetMsgID()); err != nil {
		t.Fatal(err)
	}
	retry := read()
	if retry.GetMsgID() == msg.GetMsgID() || !retry.Ack(ctx) || retry.Ack(ctx) {
		t.Fatal("retry id or acknowledgement")
	}
	if pending, err := c.GetPendingMsg(ctx, "q", "g"); err != nil || len(pending) > 0 {
		t.Fatal("pending after retry", pending, err)
	}
	if info, err := c.QueueInfo(ctx, "q", "g"); err != nil || info["name"] != "g" {
		t.Fatal(info, err)
	}
}
