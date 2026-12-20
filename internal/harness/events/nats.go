package events

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// NATSEventStore persists a private log in a dedicated JetStream stream.
// Use a distinct stream and appropriate subject permissions per trust boundary.
type NATSEventStore struct {
	js     jetstream.JetStream
	stream jetstream.Stream
	prefix string
	mu     sync.Mutex
	clock  uint64
}

func NewNATSEventStore(conn *nats.Conn, stream string) (*NATSEventStore, error) {
	js, err := jetstream.New(conn)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	prefix := "harness_events." + stream + "."
	subject := prefix + ">"
	st, err := js.Stream(ctx, stream)
	if errors.Is(err, jetstream.ErrStreamNotFound) {
		st, err = js.CreateStream(ctx, jetstream.StreamConfig{Name: stream, Subjects: []string{subject}, MaxAge: 7 * 24 * time.Hour, Storage: jetstream.FileStorage, Retention: jetstream.LimitsPolicy})
	}
	if err != nil {
		return nil, err
	}
	cfg := st.CachedInfo().Config
	if len(cfg.Subjects) != 1 || cfg.Subjects[0] != subject || cfg.Retention != jetstream.LimitsPolicy {
		return nil, fmt.Errorf("incompatible event stream %q", stream)
	}
	return &NATSEventStore{js: js, stream: st, prefix: prefix}, nil
}

func (s *NATSEventStore) subject(kind, id string) string {
	return s.prefix + kind + "." + base64.RawURLEncoding.EncodeToString([]byte(id))
}

func (s *NATSEventStore) publish(ctx context.Context, subject string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	_, err = s.js.Publish(ctx, subject, data, jetstream.WithExpectStream(s.stream.CachedInfo().Config.Name), jetstream.WithExpectLastSequencePerSubject(0))
	return err
}

// Each recorder owns its trace clock. A single writer can also omit clocks.
func (s *NATSEventStore) Append(ctx context.Context, events ...*Event) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, ev := range events {
		if ev != nil && ev.Clock == 0 && s.clock == 0 {
			rows, err := s.Range(ctx, 0, 0, EventFilter{})
			if err != nil {
				return err
			}
			if len(rows) > 0 {
				s.clock = rows[len(rows)-1].Clock
			}
		}
		value, err := freeze(ev, s.clock+1)
		if err != nil {
			return err
		}
		if err = s.publish(ctx, s.subject("event", string(value.ID)), value); err != nil {
			return err
		}
		s.clock = max(s.clock, value.Clock)
	}
	return nil
}

func (s *NATSEventStore) Get(ctx context.Context, id EventID) (*Event, error) {
	if id == "" {
		return nil, nil
	}
	m, err := s.stream.GetLastMsgForSubject(ctx, s.subject("event", string(id)))
	if errors.Is(err, jetstream.ErrMsgNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var ev Event
	if err := json.Unmarshal(m.Data, &ev); err != nil {
		return nil, err
	}
	return &ev, nil
}

// Read a finite high-water mark, skipping holes left by retention. This
// consumes neither another reader's messages nor a persistent consumer slot.
func (s *NATSEventStore) Range(ctx context.Context, from, to uint64, f EventFilter) ([]*Event, error) {
	info, err := s.stream.Info(ctx)
	if err != nil {
		return nil, err
	}
	var rows []*Event
	for seq := info.State.FirstSeq; seq <= info.State.LastSeq && seq > 0; seq++ {
		m, err := s.stream.GetMsg(ctx, seq)
		if errors.Is(err, jetstream.ErrMsgNotFound) {
			continue
		}
		if err != nil {
			return nil, err
		}
		if !strings.HasPrefix(m.Subject, s.prefix+"event.") {
			continue
		}
		var ev Event
		if err := json.Unmarshal(m.Data, &ev); err != nil {
			return nil, err
		}
		if f.Matches(&ev) {
			rows = append(rows, &ev)
		}
	}
	return selectRange(rows, from, to, f), nil
}

func (s *NATSEventStore) Stream(ctx context.Context, f EventFilter) EventIterator {
	rows, err := s.Range(ctx, 0, 0, f)
	return &sliceIterator{events: rows, err: err}
}
func (s *NATSEventStore) Seek(ctx context.Context, clock uint64) (EventIterator, error) {
	rows, err := s.Range(ctx, clock, 0, EventFilter{})
	if err != nil {
		return nil, err
	}
	return &sliceIterator{events: rows}, nil
}
func (s *NATSEventStore) Length(ctx context.Context) (uint64, error) {
	rows, err := s.Range(ctx, 0, 0, EventFilter{})
	return uint64(len(rows)), err
}
func (s *NATSEventStore) CreateSnapshot(ctx context.Context, traceID string) (*Snapshot, error) {
	rows, err := s.Range(ctx, 0, 0, EventFilter{TraceID: traceID})
	if err != nil {
		return nil, err
	}
	snap, err := captureSnapshot(rows, traceID)
	if err != nil {
		return nil, err
	}
	if err := s.publish(ctx, s.subject("snapshot", snap.ID), snap); err != nil {
		return nil, err
	}
	return snap, nil
}
func (s *NATSEventStore) RestoreSnapshot(ctx context.Context, id string) (EventIterator, error) {
	m, err := s.stream.GetLastMsgForSubject(ctx, s.subject("snapshot", id))
	if err != nil {
		return nil, err
	}
	var snap Snapshot
	if err = json.Unmarshal(m.Data, &snap); err != nil {
		return nil, err
	}
	if snap.ID != id || snap.TraceID == "" {
		return nil, fmt.Errorf("invalid snapshot")
	}
	rows, err := s.Range(ctx, snap.Clock+1, 0, EventFilter{TraceID: snap.TraceID})
	if err != nil {
		return nil, err
	}
	return &sliceIterator{events: rows}, nil
}

// Subscribe is a live observer. Range is the authoritative durable read.
func (s *NATSEventStore) Subscribe(ctx context.Context, f EventFilter) (<-chan *Event, error) {
	consumer, err := s.stream.OrderedConsumer(ctx, jetstream.OrderedConsumerConfig{
		FilterSubjects: []string{s.prefix + "event.*"}, DeliverPolicy: jetstream.DeliverNewPolicy, InactiveThreshold: time.Minute,
	})
	if err != nil {
		return nil, err
	}
	sub, err := consumer.Messages()
	if err != nil {
		return nil, err
	}
	ch := make(chan *Event, 256)
	go func() {
		defer close(ch)
		defer sub.Stop()
		for sent := 0; f.Limit <= 0 || sent < f.Limit; {
			m, err := sub.Next(jetstream.NextContext(ctx))
			if err != nil {
				return
			}
			var ev Event
			if err := json.Unmarshal(m.Data(), &ev); err != nil {
				return
			}
			if !f.Matches(&ev) {
				continue
			}
			select {
			case ch <- &ev:
				sent++
			case <-ctx.Done():
				return
			}
		}
	}()
	return ch, nil
}

func (s *NATSEventStore) GC(ctx context.Context, retention time.Duration) error {
	if retention <= 0 {
		return fmt.Errorf("positive retention required")
	}
	info, err := s.stream.Info(ctx)
	if err != nil {
		return err
	}
	cfg := info.Config
	cfg.MaxAge = retention
	_, err = s.js.UpdateStream(ctx, cfg)
	return err
}
