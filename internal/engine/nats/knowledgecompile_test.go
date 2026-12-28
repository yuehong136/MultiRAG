package nats_test

import (
	"context"
	"errors"
	"testing"

	"multirag/internal/engine"
	"multirag/internal/engine/nats"
	"multirag/internal/ingestion/testutil"
)

func TestCompilationJetStream(t *testing.T) {
	ctx := t.Context()
	var nilEngine nats.NatsEngine
	if nilEngine.InitCompilation(ctx) == nil {
		t.Fatal("missing JetStream")
	}
	broker := testutil.SetupNatsEngine(t)
	var q engine.CompilationQueue = broker
	if _, err := q.NextCompilation(ctx); err == nil {
		t.Fatal("consumer missing")
	}
	if err := q.InitCompilation(ctx); err != nil {
		t.Fatal(err)
	}
	const subject = "knowledge.compile.events.completed"
	if q.PublishCompilation(ctx, subject, "empty", nil) == nil {
		t.Fatal("empty notification")
	}
	if q.PublishCompilation(ctx, "tasks.MULTIRAG", "cross-stream", []byte("bad")) == nil {
		t.Fatal("cross-stream wake-up")
	}
	for range 2 {
		if err := q.PublishCompilation(ctx, subject, "rev-1", []byte("payload")); err != nil {
			t.Fatal(err)
		}
	}
	message, err := q.NextCompilation(ctx)
	if err != nil || message == nil || message.Subject() != subject || string(message.Data()) != "payload" {
		t.Fatal("fetch", err)
	}
	if err := message.InProgress(); err != nil {
		t.Fatal(err)
	}
	if err := message.Nack(); err != nil {
		t.Fatal(err)
	}
	if err := q.InitCompilation(ctx); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 7; i++ {
		message, err = q.NextCompilation(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if message != nil {
			break
		}
	}
	if message == nil || string(message.Data()) != "payload" {
		t.Fatal("no redelivery")
	}
	if err := message.Ack(); err != nil {
		t.Fatal(err)
	}
	if message, err = q.NextCompilation(ctx); err != nil || message != nil {
		t.Fatal("acked or duplicated message", err)
	}
	if err := q.PublishCompilation(ctx, "knowledge.compile.events.deleted", "rev-2", []byte("malformed")); err != nil {
		t.Fatal(err)
	}
	if message, err = q.NextCompilation(ctx); err != nil || message == nil || message.Term() != nil {
		t.Fatal("invalid message termination", err)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := q.NextCompilation(cancelled); !errors.Is(err, context.Canceled) {
		t.Fatal("pull ignored cancellation")
	}
	if err := q.PublishCompilation(cancelled, subject, "cancel", []byte("payload")); !errors.Is(err, context.Canceled) {
		t.Fatal("publish ignored cancellation")
	}
}
