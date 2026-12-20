package events

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"time"
)

// MemoryEventStore is an in-memory EventStore implementation.
// Suitable for testing and single-instance development.
// All events are lost on process restart.
type MemoryEventStore struct {
	mu        sync.RWMutex
	events    []*Event
	byID      map[EventID]*Event
	clock     atomic.Uint64
	subs      map[int64]*subscriber
	subID     atomic.Int64
	snapshots map[string]Snapshot
}

// NewMemoryEventStore creates a new empty MemoryEventStore.
func NewMemoryEventStore() *MemoryEventStore {
	return &MemoryEventStore{
		events:    make([]*Event, 0, 1024),
		byID:      make(map[EventID]*Event),
		subs:      make(map[int64]*subscriber),
		snapshots: make(map[string]Snapshot),
	}
}

// Append implements EventLog.
func (s *MemoryEventStore) Append(ctx context.Context, events ...*Event) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	for _, ev := range events {
		if err := ctx.Err(); err != nil {
			return err
		}
		value, err := freeze(ev, s.clock.Load()+1)
		if err != nil {
			return err
		}
		if s.byID[value.ID] != nil {
			return fmt.Errorf("event already exists: %s", value.ID)
		}
		s.clock.Store(max(s.clock.Load(), value.Clock))
		s.events = append(s.events, value)
		s.byID[value.ID] = value
		for _, sub := range s.subs {
			sub.notify(value)
		}
	}
	return nil
}

type subscriber struct {
	filter EventFilter
	target chan *Event
	sent   int
}

func (s *subscriber) notify(ev *Event) {
	if s.filter.Matches(ev) && (s.filter.Limit <= 0 || s.sent < s.filter.Limit) {
		select {
		case s.target <- copyStored(ev):
			s.sent++
		default: // Observers may catch up via Range without blocking execution.
		}
	}
}

// Stream implements EventLog.
func (s *MemoryEventStore) Stream(ctx context.Context, filter EventFilter) EventIterator {
	events, err := s.Range(ctx, 0, 0, filter)
	return &sliceIterator{events: events, err: err}
}

// Get implements EventLog.
func (s *MemoryEventStore) Get(ctx context.Context, id EventID) (*Event, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return copyStored(s.byID[id]), ctx.Err()
}

// Range implements EventLog.
func (s *MemoryEventStore) Range(ctx context.Context, from, to uint64, filter EventFilter) ([]*Event, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return selectRange(s.events, from, to, filter), nil
}

// Seek implements EventLog.
func (s *MemoryEventStore) Seek(ctx context.Context, clock uint64) (EventIterator, error) {
	return s.Stream(ctx, EventFilter{FromClock: clock}), ctx.Err()
}

// Length implements EventLog.
func (s *MemoryEventStore) Length(ctx context.Context) (uint64, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return uint64(len(s.events)), nil
}

// CreateSnapshot implements EventStore.
func (s *MemoryEventStore) CreateSnapshot(ctx context.Context, traceID string) (*Snapshot, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	snap, err := captureSnapshot(s.events, traceID)
	if err != nil {
		return nil, err
	}
	s.snapshots[snap.ID] = Snapshot{TraceID: snap.TraceID, Clock: snap.Clock, CreatedAt: snap.CreatedAt}
	return snap, nil
}

// RestoreSnapshot reads only changes after the saved position, within its trace.
func (s *MemoryEventStore) RestoreSnapshot(ctx context.Context, snapshotID string) (EventIterator, error) {
	s.mu.RLock()
	snap, ok := s.snapshots[snapshotID]
	s.mu.RUnlock()
	if !ok {
		return nil, fmt.Errorf("unknown snapshot")
	}
	return s.Stream(ctx, EventFilter{TraceID: snap.TraceID, FromClock: snap.Clock + 1}), nil
}

// Subscribe implements EventStore.
func (s *MemoryEventStore) Subscribe(ctx context.Context, filter EventFilter) (<-chan *Event, error) {
	ch := make(chan *Event, 256)
	id := s.subID.Add(1)

	s.mu.Lock()
	s.subs[id] = &subscriber{filter: filter, target: ch}
	s.mu.Unlock()

	context.AfterFunc(ctx, func() {
		s.mu.Lock()
		delete(s.subs, id)
		s.mu.Unlock()
		close(ch)
	})

	return ch, nil
}

// GC implements EventStore.
func (s *MemoryEventStore) GC(ctx context.Context, retention time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	cutoff := time.Now().Add(-retention)
	keep := make([]*Event, 0, len(s.events))
	for _, ev := range s.events {
		if ev.Timestamp.After(cutoff) {
			keep = append(keep, ev)
		} else {
			delete(s.byID, ev.ID)
		}
	}
	s.events = keep
	for id, snap := range s.snapshots {
		if !snap.CreatedAt.After(cutoff) {
			delete(s.snapshots, id)
		}
	}
	return nil
}

// ---- sliceIterator ----

type sliceIterator struct {
	events []*Event
	pos    int
	err    error
}

func (it *sliceIterator) Next(ctx context.Context) (*Event, bool) {
	if ctx.Err() != nil {
		it.err = ctx.Err()
		return nil, false
	}
	if it.pos >= len(it.events) {
		return nil, false
	}
	ev := it.events[it.pos]
	it.pos++
	return ev, true
}

func (it *sliceIterator) Close() error {
	it.events = nil
	return it.err
}
