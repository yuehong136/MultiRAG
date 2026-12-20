package events

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
)

const (
	defaultMaxSegmentSize int64 = 64 * 1024 * 1024 // 64 MB
	maxRecordSize               = 64 << 20
)

// LocalFileEventStore persists events to JSONL files with automatic
// segment rotation. Suitable for single-instance durable storage.
type LocalFileEventStore struct {
	dir     string
	segment int   // current write segment number
	maxSize int64 // max bytes per segment before rotation
	mu      sync.RWMutex
	cached  []*Event // all loaded segments
	byID    map[EventID]*Event
	clock   atomic.Uint64
	subs    map[*subscriber]struct{}
}

// NewLocalFileEventStore creates or opens an event store at the given directory.
// Existing segment files are loaded into memory on startup.
func NewLocalFileEventStore(dir string) (*LocalFileEventStore, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, fmt.Errorf("create events dir: %w", err)
	}

	s := &LocalFileEventStore{
		dir:     dir,
		segment: 0,
		maxSize: defaultMaxSegmentSize,
		cached:  make([]*Event, 0),
		subs:    make(map[*subscriber]struct{}),
	}

	// Load existing segments to find the highest segment number.
	if err := s.loadExisting(); err != nil {
		return nil, fmt.Errorf("load existing segments: %w", err)
	}

	return s, nil
}

// loadExisting scans the directory for existing segment files and loads them.
func (s *LocalFileEventStore) loadExisting() error {
	entries, err := os.ReadDir(s.dir)
	if err != nil {
		return err
	}

	var segmentFiles []string
	for _, entry := range entries {
		if n, ok := segmentNumber(entry); ok {
			s.segment = max(s.segment, n)
			segmentFiles = append(segmentFiles, entry.Name())
		}
	}

	// Sort by name (lexicographic works for timestamp-based names).
	sort.Strings(segmentFiles)

	allEvents := make([]*Event, 0)
	var maxClock uint64
	byID := make(map[EventID]*Event)

	for _, fname := range segmentFiles {
		fpath := filepath.Join(s.dir, fname)
		events, err := readSegmentFile(fpath)
		if err != nil {
			return fmt.Errorf("read segment %s: %w", fname, err)
		}
		for _, ev := range events {
			if byID[ev.ID] != nil {
				return fmt.Errorf("duplicate event %s", ev.ID)
			}
			byID[ev.ID] = ev
			if ev.Clock > maxClock {
				maxClock = ev.Clock
			}
		}
		allEvents = append(allEvents, events...)
	}

	s.cached = allEvents
	s.byID = byID
	if maxClock > 0 {
		s.clock.Store(maxClock)
	}
	return nil
}

// readSegmentFile reads all events from a JSONL file.
func readSegmentFile(path string) ([]*Event, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	var events []*Event
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 1024*1024), maxRecordSize)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var ev Event
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			return nil, fmt.Errorf("unmarshal event: %w", err)
		}
		events = append(events, &ev)
	}
	return events, scanner.Err()
}

// Append implements EventLog.
func (s *LocalFileEventStore) Append(ctx context.Context, events ...*Event) error {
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
			return fmt.Errorf("duplicate event %s", value.ID)
		}
		if err := s.appendToFileLocked(value); err != nil {
			return err
		}
		s.clock.Store(max(s.clock.Load(), value.Clock))
		s.cached = append(s.cached, value)
		s.byID[value.ID] = value
		for sub := range s.subs {
			sub.notify(value)
		}
	}
	return nil
}

// Segment names never contain a caller-controlled trace ID.
func segmentNumber(entry os.DirEntry) (int, bool) {
	if !entry.Type().IsRegular() {
		return 0, false
	}
	var n int
	_, err := fmt.Sscanf(entry.Name(), "events_%010d.jsonl", &n)
	return n, err == nil && n >= 0 && fmt.Sprintf("events_%010d.jsonl", n) == entry.Name()
}

func (s *LocalFileEventStore) appendToFileLocked(ev *Event) error {
	data, err := json.Marshal(ev)
	if err != nil {
		return err
	}
	if len(data)+1 >= maxRecordSize {
		return fmt.Errorf("event exceeds segment reader limit")
	}
	path := filepath.Join(s.dir, fmt.Sprintf("events_%010d.jsonl", s.segment))
	if info, err := os.Lstat(path); err == nil {
		if !info.Mode().IsRegular() {
			return fmt.Errorf("invalid event segment")
		}
		if info.Size() > 0 && info.Size()+int64(len(data))+1 > s.maxSize {
			s.segment++
			path = filepath.Join(s.dir, fmt.Sprintf("events_%010d.jsonl", s.segment))
			if _, err := os.Lstat(path); !os.IsNotExist(err) {
				return fmt.Errorf("invalid next event segment")
			}
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	defer f.Close()
	if _, err = f.Write(append(data, '\n')); err != nil {
		return err
	}
	return f.Sync()
}

// Stream implements EventLog.
func (s *LocalFileEventStore) Stream(ctx context.Context, filter EventFilter) EventIterator {
	events, err := s.Range(ctx, 0, 0, filter)
	return &sliceIterator{events: events, err: err}
}

// Get implements EventLog.
func (s *LocalFileEventStore) Get(ctx context.Context, id EventID) (*Event, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	return copyStored(s.byID[id]), ctx.Err()
}

// Range implements EventLog.
func (s *LocalFileEventStore) Range(ctx context.Context, from, to uint64, filter EventFilter) ([]*Event, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return selectRange(s.cached, from, to, filter), nil
}

// Seek implements EventLog.
func (s *LocalFileEventStore) Seek(ctx context.Context, clock uint64) (EventIterator, error) {
	return s.Stream(ctx, EventFilter{FromClock: clock}), ctx.Err()
}

// Length implements EventLog.
func (s *LocalFileEventStore) Length(ctx context.Context) (uint64, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return uint64(len(s.cached)), nil
}

// CreateSnapshot implements EventStore.
func (s *LocalFileEventStore) CreateSnapshot(ctx context.Context, traceID string) (*Snapshot, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	snap, err := captureSnapshot(s.cached, traceID)
	if err != nil {
		return nil, err
	}
	data, err := json.Marshal(snap)
	if err != nil {
		return nil, err
	}
	if err := os.WriteFile(filepath.Join(s.dir, "snapshot_"+snap.ID+".json"), data, 0600); err != nil {
		return nil, err
	}
	return snap, nil
}

func (s *LocalFileEventStore) RestoreSnapshot(ctx context.Context, snapshotID string) (EventIterator, error) {
	if err := uuid.Validate(snapshotID); err != nil {
		return nil, err
	}
	data, err := os.ReadFile(filepath.Join(s.dir, "snapshot_"+snapshotID+".json"))
	if err != nil {
		return nil, err
	}
	var snap Snapshot
	if err := json.Unmarshal(data, &snap); err != nil {
		return nil, err
	}
	if snap.ID != snapshotID || snap.TraceID == "" {
		return nil, fmt.Errorf("invalid snapshot")
	}
	return s.Stream(ctx, EventFilter{TraceID: snap.TraceID, FromClock: snap.Clock + 1}), nil
}

// Subscribe observes appends by this instance.
func (s *LocalFileEventStore) Subscribe(ctx context.Context, filter EventFilter) (<-chan *Event, error) {
	sub := &subscriber{filter: filter, target: make(chan *Event, 256)}
	s.mu.Lock()
	s.subs[sub] = struct{}{}
	s.mu.Unlock()
	context.AfterFunc(ctx, func() {
		s.mu.Lock()
		defer s.mu.Unlock()
		delete(s.subs, sub)
		close(sub.target)
	})
	return sub.target, nil
}

// GC replaces affected segments atomically, preserving the previous file on failure.
func (s *LocalFileEventStore) GC(ctx context.Context, retention time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	cutoff := time.Now().Add(-retention)
	entries, err := os.ReadDir(s.dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if err := ctx.Err(); err != nil {
			return err
		}
		path := filepath.Join(s.dir, entry.Name())
		if strings.HasPrefix(entry.Name(), "snapshot_") && strings.HasSuffix(entry.Name(), ".json") && uuid.Validate(strings.TrimSuffix(strings.TrimPrefix(entry.Name(), "snapshot_"), ".json")) == nil {
			info, err := entry.Info()
			if err != nil {
				return err
			}
			if info.Mode().IsRegular() && !info.ModTime().After(cutoff) {
				if err := os.Remove(path); err != nil {
					return err
				}
			}
		}
		if _, ok := segmentNumber(entry); !ok {
			continue
		}
		rows, err := readSegmentFile(path)
		if err != nil {
			return err
		}
		if err := compactSegment(path, rows, cutoff); err != nil {
			return err
		}
	}
	return s.loadExisting()
}

func compactSegment(path string, rows []*Event, cutoff time.Time) error {
	keep := rows[:0]
	for _, ev := range rows {
		if ev.Timestamp.After(cutoff) {
			keep = append(keep, ev)
		}
	}
	if len(keep) == len(rows) {
		return nil
	}
	if len(keep) == 0 {
		return os.Remove(path)
	}
	f, err := os.CreateTemp(filepath.Dir(path), "compact-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	enc := json.NewEncoder(f)
	for _, ev := range keep {
		if err := enc.Encode(ev); err != nil {
			return err
		}
	}
	if err := f.Sync(); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}
