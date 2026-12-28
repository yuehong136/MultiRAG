package nats

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"multirag/internal/common"
)

const compileStream = "MULTIRAG_KNOWLEDGE_COMPILE"
const compileSubject = "knowledge.compile.events.>"

func (n *NatsEngine) InitCompilation(ctx context.Context) error {
	if n.jetStream == nil {
		return errors.New("compilation needs JetStream")
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	n.compileMu.Lock()
	defer n.compileMu.Unlock()
	stream, err := n.jetStream.CreateOrUpdateStream(ctx, jetstream.StreamConfig{
		Name: compileStream, Subjects: []string{compileSubject}, Retention: jetstream.WorkQueuePolicy,
		Storage: jetstream.FileStorage, MaxAge: 24 * time.Hour, MaxMsgs: 128 * 1024,
		MaxMsgSize: 4096, Duplicates: 2 * time.Minute,
	})
	if err != nil {
		return fmt.Errorf("open compilation stream: %w", err)
	}
	consumer, err := stream.CreateOrUpdateConsumer(ctx, jetstream.ConsumerConfig{
		Durable: "MULTIRAG_KNOWLEDGE_WORKERS", FilterSubject: compileSubject,
		AckPolicy: jetstream.AckExplicitPolicy, AckWait: time.Minute, MaxDeliver: 16, MaxAckPending: 1024,
	})
	if err != nil {
		return fmt.Errorf("open compilation consumer: %w", err)
	}
	n.compileConsumer = consumer
	return nil
}

func (n *NatsEngine) PublishCompilation(ctx context.Context, subject, key string, payload []byte) error {
	if n.jetStream == nil || key == "" || len(payload) == 0 {
		return errors.New("invalid compilation notification")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	_, err := n.jetStream.Publish(ctx, subject, payload, jetstream.WithMsgID(key), jetstream.WithExpectStream(compileStream))
	return err
}

func (n *NatsEngine) NextCompilation(ctx context.Context) (common.CompilationMessage, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	n.compileMu.RLock()
	consumer := n.compileConsumer
	n.compileMu.RUnlock()
	if consumer == nil {
		return nil, errors.New("compilation consumer not initialized")
	}
	// Bound the pull even when no message arrives during shutdown.
	msg, err := consumer.Next(jetstream.FetchMaxWait(400 * time.Millisecond))
	if errors.Is(err, nats.ErrTimeout) {
		return nil, ctx.Err()
	}
	if err != nil {
		return nil, err
	}
	return compileMessage{msg}, nil
}

type compileMessage struct{ jetstream.Msg }

func (m compileMessage) Ack() error {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	return m.DoubleAck(ctx)
}

func (m compileMessage) Nack() error { return m.NakWithDelay(time.Second) }
