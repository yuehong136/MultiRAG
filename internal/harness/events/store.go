package events

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"sort"
	"time"

	"github.com/google/uuid"
)

// EventLog is the append-only event log interface.
// All implementations must be safe for concurrent use.
type EventLog interface {
	// Append appends one or more events to the log. Events are immutable
	// once appended.
	Append(ctx context.Context, events ...*Event) error

	// Stream returns an iterator over events matching the filter,
	// ordered by logical clock.
	Stream(ctx context.Context, filter EventFilter) EventIterator

	// Get retrieves a single event by ID. Returns nil, nil if not found.
	Get(ctx context.Context, id EventID) (*Event, error)

	// Range returns events with logical clock in [from, to] matching the filter.
	Range(ctx context.Context, from, to uint64, filter EventFilter) ([]*Event, error)

	// Seek returns an iterator starting from the given logical clock.
	Seek(ctx context.Context, clock uint64) (EventIterator, error)

	// Length returns the total number of events in the log.
	Length(ctx context.Context) (uint64, error)
}

// EventFilter specifies criteria for filtering events.
type EventFilter struct {
	// TraceID filters by trace.
	TraceID string
	// ThreadID filters by thread.
	ThreadID string
	// Types restricts to specific event types. Empty means all types.
	Types []EventType
	// Node restricts to a specific graph node.
	Node string
	// FromClock is the minimum logical clock (inclusive).
	FromClock uint64
	// ToClock is the maximum logical clock (inclusive). 0 means no upper bound.
	ToClock uint64
	// FromTime is the minimum wall-clock time.
	FromTime time.Time
	// ToTime is the maximum wall-clock time.
	ToTime time.Time
	// Limit caps the number of events returned. 0 means no limit.
	Limit int
}

// Matches checks whether an event matches this filter.
func (f EventFilter) Matches(e *Event) bool {
	if f.TraceID != "" && e.TraceID != f.TraceID {
		return false
	}
	if f.ThreadID != "" && e.ThreadID != f.ThreadID {
		return false
	}
	if len(f.Types) > 0 {
		matched := false
		for _, t := range f.Types {
			if e.Type == t {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	if f.Node != "" && e.Node != f.Node {
		return false
	}
	if f.FromClock > 0 && e.Clock < f.FromClock {
		return false
	}
	if f.ToClock > 0 && e.Clock > f.ToClock {
		return false
	}
	if !f.FromTime.IsZero() && e.Timestamp.Before(f.FromTime) {
		return false
	}
	if !f.ToTime.IsZero() && e.Timestamp.After(f.ToTime) {
		return false
	}
	return true
}

// EventIterator allows iterating over events in order.
type EventIterator interface {
	// Next returns the next event. Returns nil, false when exhausted.
	Next(ctx context.Context) (*Event, bool)
	// Close releases resources held by the iterator.
	Close() error
}

// Snapshot represents a point-in-time snapshot of event state,
// used to accelerate replay (avoids replaying from event 0).
type Snapshot struct {
	ID        string    `json:"id"`
	TraceID   string    `json:"trace_id"`
	Clock     uint64    `json:"clock"`
	CreatedAt time.Time `json:"created_at"`
	Data      []byte    `json:"data,omitempty"`
}

// EventStore extends EventLog with lifecycle management.
type EventStore interface {
	EventLog

	// CreateSnapshot creates a snapshot for the given trace.
	CreateSnapshot(ctx context.Context, traceID string) (*Snapshot, error)

	// RestoreSnapshot loads a snapshot and returns an iterator positioned
	// after the snapshot's clock position.
	RestoreSnapshot(ctx context.Context, snapshotID string) (EventIterator, error)

	// Subscribe returns a channel that receives new events matching the filter
	// as they are appended. The channel is closed when the context is cancelled.
	Subscribe(ctx context.Context, filter EventFilter) (<-chan *Event, error)

	// GC removes events older than the given retention period.
	GC(ctx context.Context, retention time.Duration) error
}

// Freeze JSON-compatible metadata and detach mutable payloads before publication.
func freeze(ev *Event, next uint64) (*Event, error) {
	if ev == nil || ev.ID == "" {
		return nil, fmt.Errorf("event requires an ID")
	}
	if ev.Clock == 0 {
		ev.Clock = next
	}
	data, err := json.Marshal(ev)
	if err != nil {
		return nil, err
	}
	var copy Event
	if err := json.Unmarshal(data, &copy); err != nil {
		return nil, err
	}
	copy.Seal()
	ev.Hash = copy.Hash
	return &copy, nil
}

// Private store values have already been validated by freeze or decoded from JSON.
func copyStored(ev *Event) *Event {
	if ev == nil {
		return nil
	}
	cp := *ev
	cp.Payload = append(json.RawMessage(nil), ev.Payload...)
	cp.CausedBy = append([]EventID(nil), ev.CausedBy...)
	cp.Metadata = cloneMetadata(ev.Metadata)
	return &cp
}

func cloneMetadata(meta map[string]any) map[string]any {
	cp := maps.Clone(meta)
	for k, v := range cp {
		cp[k] = cloneValue(v)
	}
	return cp
}

func cloneValue(value any) any {
	switch v := value.(type) {
	case map[string]any:
		return cloneMetadata(v)
	case []any:
		cp := make([]any, len(v))
		for i, item := range v {
			cp[i] = cloneValue(item)
		}
		return cp
	default:
		return value
	}
}

func selectRange(input []*Event, from, to uint64, f EventFilter) []*Event {
	result := make([]*Event, 0)
	for _, ev := range input {
		if ev.Clock >= from && (to == 0 || ev.Clock <= to) && f.Matches(ev) {
			result = append(result, ev)
		}
	}
	sort.SliceStable(result, func(i, j int) bool { return result[i].Clock < result[j].Clock })
	if f.Limit > 0 && f.Limit < len(result) {
		result = result[:f.Limit]
	}
	for i, ev := range result {
		result[i] = copyStored(ev)
	}
	return result
}

func captureSnapshot(input []*Event, traceID string) (*Snapshot, error) {
	if traceID == "" {
		return nil, fmt.Errorf("snapshot requires a trace ID")
	}
	trace := selectRange(input, 0, 0, EventFilter{TraceID: traceID})
	data, err := json.Marshal(trace)
	if err != nil {
		return nil, err
	}
	snap := &Snapshot{ID: uuid.NewString(), TraceID: traceID, CreatedAt: time.Now(), Data: data}
	if len(trace) > 0 {
		snap.Clock = trace[len(trace)-1].Clock
	}
	return snap, nil
}
