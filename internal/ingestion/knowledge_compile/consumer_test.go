package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/gorm"

	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

type delivery struct {
	body                    []byte
	subject                 string
	acks, nacks, terminated int
	pulses                  atomic.Int32
}

func (m *delivery) Subject() string   { return m.subject }
func (m *delivery) Data() []byte      { return m.body }
func (m *delivery) InProgress() error { m.pulses.Add(1); return nil }
func (m *delivery) Ack() error        { m.acks++; return nil }
func (m *delivery) Nack() error       { m.nacks++; return nil }
func (m *delivery) Term() error       { m.terminated++; return nil }

func delivered(t *testing.T, e *Event) *delivery {
	t.Helper()
	body, err := json.Marshal(e)
	if err != nil {
		t.Fatal(err)
	}
	return &delivery{subject: e.Subject(), body: body}
}

func TestCompilationAcknowledgesOnlyCommittedRevisions(t *testing.T) {
	w, key, store := fixture(t)
	ctx := t.Context()
	e := stageRows(t, w.db, key, "first", "one", sample(key, "first", "A", "t"))
	m := delivered(t, e)
	store.failInsert = true
	if err := w.receive(ctx, m); err == nil || m.nacks != 1 || m.acks != 0 {
		t.Fatal("acknowledged failed insertion")
	}
	if err := w.receive(ctx, m); err != nil || m.nacks != 2 {
		t.Fatal("acknowledged pending job", err)
	}
	next := delivered(t, stageRows(t, w.db, key, "first", "two", sample(key, "first", "B", "t")))
	if err := w.receive(ctx, next); err != nil || next.acks != 1 {
		t.Fatal("failed new revision", err)
	}
	writes := store.calls
	for _, msg := range []*delivery{m, next} {
		if err := w.receive(ctx, msg); err != nil || msg.acks == 0 || store.calls != writes {
			t.Fatal("replayed committed revision", err)
		}
	}
	e.Seq += 50
	future := delivered(t, e)
	for _, bad := range []*delivery{future, {subject: SubjectCompleted, body: []byte("{}")}} {
		if err := w.receive(ctx, bad); err != nil || bad.terminated != 1 || store.calls != writes {
			t.Fatal("poison message", err)
		}
	}
}

func TestCompilationSupersededClaimCannotPublish(t *testing.T) {
	w, key, store := fixture(t)
	ctx := t.Context()
	stageRows(t, w.db, key, "first", "one", sample(key, "first", "original", "a"))
	claim, err := w.acquire(ctx, key)
	if err != nil || claim == nil {
		t.Fatal(err)
	}
	raw, err := w.prepare(ctx, *claim)
	if err != nil {
		t.Fatal(err)
	}
	stageRows(t, w.db, key, "first", "")
	if err := w.publish(ctx, w.db, *claim, raw); !errors.Is(err, errClaimLost) || store.calls != 0 {
		t.Fatal("superseded publication", err)
	}
	if err := w.release(ctx, *claim); err != nil {
		t.Fatal(err)
	}
	if err := w.process(ctx, key, nil); err != nil || len(store.rows) != 0 {
		t.Fatal("withdrawal", err)
	}
	requireJob(t, w, key, 2, 2)
}

func TestCompilationHeartbeatAndShutdown(t *testing.T) {
	w, key, store := fixture(t)
	w.ttl = 400 * time.Millisecond
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	resolve := w.resolve
	entered := make(chan struct{})
	w.resolve = func(ctx context.Context, _ *gorm.DB, _, _, _ string) (kc.Deps, error) {
		close(entered)
		<-ctx.Done()
		return kc.Deps{}, ctx.Err()
	}
	stageRows(t, w.db, key, "second", "base", sample(key, "second", "C", "a"))
	m := delivered(t, stageRows(t, w.db, key, "first", "one", sample(key, "first", "A", "a")))
	done := make(chan error, 1)
	go func() { done <- w.receive(ctx, m) }()
	select {
	case <-entered:
	case <-time.After(3 * time.Second):
		t.Fatal("not claimed")
	}
	deadline := time.Now().Add(3 * time.Second)
	for m.pulses.Load() < 5 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if m.pulses.Load() < 5 {
		t.Fatal("missing lease heartbeat")
	}
	if c, err := w.acquire(ctx, key); err != nil || c != nil {
		t.Fatal("heartbeat did not retain ownership", err)
	}
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) || m.nacks != 1 || m.acks != 0 || store.calls != 0 {
			t.Fatal("cancellation", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("consumer failed to join")
	}
	requireJob(t, w, key, 2, 0)
	w.resolve = resolve
	stageRows(t, w.db, key, "first", "two", sample(key, "first", "B", "a"))
	// No NATS delivery. A periodic scan must find the committed work.
	run, stop := context.WithCancel(t.Context())
	finished := make(chan struct{})
	go func() { defer close(finished); w.run(run, nil, 10*time.Millisecond) }()
	defer func() { stop(); <-finished }()
	for deadline := time.Now().Add(3 * time.Second); ; {
		var n int64
		if err := w.db.Raw("SELECT applied FROM knowledge_compile_jobs").Scan(&n).Error; err != nil {
			t.Fatal(err)
		}
		if n == 3 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("missed durable work")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestCompilationServiceConfiguration(t *testing.T) {
	c, _, store := fixture(t)
	ctx := t.Context()
	if _, err := Start(ctx, nil, nil, store); err == nil {
		t.Fatal("nil DB accepted")
	}
	if _, err := Start(ctx, c.db, nil, nil); err == nil {
		t.Fatal("nil store accepted")
	}
	join, err := Start(ctx, c.db, nil, store)
	if err != nil {
		t.Fatal(err)
	}
	join()
	join()
	dead, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := Start(dead, c.db, nil, store); !errors.Is(err, context.Canceled) {
		t.Fatal("cancelled startup", err)
	}
}
