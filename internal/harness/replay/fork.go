package replay

import (
	"context"
	"fmt"
	"strings"
	"time"

	"github.com/google/uuid"

	"multirag/internal/harness/events"
	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/constants"
	"multirag/internal/harness/graph/pregel"
)

// ForkContextKey is used to pass the ForkConfig's ModelOverride/ToolOverride
// through context to node-level wrappers during true replay.
// This is a spare key; the actual model/tool substitution during engine
// re-execution is done by the caller via agent-level middleware.
type ForkContextKey struct{}

// ForkConfig configures a fork operation.
type ForkConfig struct {
	// Store is the event source for the original trace.
	Store events.EventLog

	// TraceID identifies the original trace to fork from.
	TraceID string

	// Point is the event ID at which to fork.
	Point events.EventID

	// Substitution strategies for the forked branch.
	ModelOverride ModelOverrideFunc
	ToolOverride  ToolOverrideFunc
	NewInput      any

	// ForkEngine is the actual graph engine to execute the forked branch.
	// When set, Fork replays up to ForkPoint, builds a checkpoint from the
	// events, saves it into a MemorySaver, and hands off to real execution.
	// When nil, Fork replays deterministically from EventLog alone.
	ForkEngine *pregel.Engine

	// Checkpointer is the persistence backend to use when resuming the
	// ForkEngine. When nil, a fresh MemorySaver is created.
	Checkpointer checkpoint.BaseCheckpointer

	// OutputStore receives events generated during the fork (nil = discard).
	OutputStore events.EventLog
}

// ForkResult contains the result of a fork operation.
type ForkResult struct {
	// ForkTraceID identifies the new fork trace.
	ForkTraceID string

	// ForkEvents generated during the forked execution.
	ForkEvents []*events.Event

	// ParentTraceID is the original trace that was forked.
	ParentTraceID string

	// ForkPoint is the event ID where the fork occurred.
	ForkPoint events.EventID

	// FinalState is the output state from the forked Engine execution.
	// Only set when ForkEngine was used.
	FinalState any

	// Duration of the fork operation.
	Duration time.Duration
}

// Fork creates a branched execution from a specified point in the trace.
// Events up to ForkPoint are replayed from the original store.
// After ForkPoint, if ForkEngine is set, execution hands off to the real
// graph engine via checkpoint resume; otherwise replay continues
// deterministically with overrides.
func (e *ReplayEngine) Fork(ctx context.Context, cfg *ForkConfig) (*ForkResult, error) {
	start := time.Now()

	if cfg == nil || cfg.TraceID == "" {
		return nil, errorf("trace ID required")
	}
	if cfg.ForkEngine == nil && cfg.NewInput != nil {
		return nil, errorf("new input requires a live graph")
	}
	if cfg.ForkEngine != nil && (cfg.ModelOverride != nil || cfg.ToolOverride != nil) {
		return nil, errorf("configure live overrides on the graph middleware")
	}
	// Use config store, falling back to engine store.
	store := cfg.Store
	if store == nil {
		store = e.store
	}

	if store == nil {
		return nil, errorf("event store required")
	}
	forkEvent, err := store.Get(ctx, cfg.Point)
	if err != nil {
		return nil, err
	}
	if forkEvent == nil || forkEvent.TraceID != cfg.TraceID {
		return nil, errEventNotFound(cfg.Point)
	}

	var prefix []*events.Event
	if forkEvent.Clock > 1 {
		prefix, err = store.Range(ctx, 1, forkEvent.Clock-1, events.EventFilter{TraceID: cfg.TraceID})
		if err != nil {
			return nil, err
		}
	}
	result := &ForkResult{ForkTraceID: uuid.NewString(), ParentTraceID: cfg.TraceID, ForkPoint: cfg.Point}
	var previous events.EventID
	add := func(ev *events.Event) {
		cp := copyEvent(ev)
		cp.TraceID = result.ForkTraceID
		cp.ID = events.EventID(uuid.NewString())
		cp.Clock = uint64(len(result.ForkEvents) + 1)
		cp.ParentID = previous
		cp.Seal()
		previous = cp.ID
		result.ForkEvents = append(result.ForkEvents, cp)
	}
	for _, ev := range prefix {
		add(ev)
	}
	marker := events.NewEvent(events.EventFork, 0)
	marker.CausedBy = []events.EventID{cfg.Point}
	marker.Metadata["parent_trace"] = cfg.TraceID
	add(marker)
	if cfg.ForkEngine != nil {
		if forkEvent.ParentID != "" && (len(prefix) == 0 || prefix[len(prefix)-1].ID != forkEvent.ParentID) {
			return nil, errorf("missing fork predecessor")
		}
		branch := events.NewMemoryEventStore()
		recorder := events.NewEventRecorder(branch, events.WithTraceID(result.ForkTraceID))
		result.FinalState, err = e.resumeFromCheckpoint(ctx, cfg, prefix, recorder)
		if err != nil {
			return nil, fmt.Errorf("fork resume: %w", err)
		}
		if err := recorder.Err(); err != nil {
			return nil, fmt.Errorf("fork recording: %w", err)
		}
		live, err := branch.Range(ctx, 0, 0, events.EventFilter{TraceID: result.ForkTraceID})
		if err != nil {
			return nil, err
		}
		for _, ev := range live {
			add(ev)
		}
	} else {
		tail, err := e.Replay(ctx, &ReplayConfig{Store: store, TraceID: cfg.TraceID, Start: forkEvent.Clock, ModelOverride: cfg.ModelOverride, ToolOverride: cfg.ToolOverride})
		if err != nil {
			return nil, err
		}
		for _, ev := range tail.Events {
			add(ev)
		}
	}
	if cfg.OutputStore != nil {
		if err := cfg.OutputStore.Append(ctx, result.ForkEvents...); err != nil {
			return nil, err
		}
	}
	result.Duration = time.Since(start)
	return result, nil
}

// resumeFromCheckpoint uses a new thread, leaving both caller and source untouched.
func (e *ReplayEngine) resumeFromCheckpoint(ctx context.Context, cfg *ForkConfig, prefix []*events.Event, recorder *events.EventRecorder) (any, error) {
	threadID := recorder.TraceID()
	var previous events.EventID
	for _, ev := range prefix {
		if ev.ParentID != "" && ev.ParentID != previous {
			return nil, errorf("incomplete source trace")
		}
		previous = ev.ID
		if ev.Type == events.EventStateWrite && ev.Payload != nil {
			var st events.StateTransitionPayload
			if err := parsePayload(ev, &st); err != nil {
				return nil, err
			}
			if st.Channel == "" || strings.HasPrefix(st.Channel, "__") || st.Channel == constants.ConfigKeyThreadID || st.Channel == constants.ConfigKeyCheckpointID {
				return nil, errorf("invalid state channel")
			}
		}
	}
	cp, cpID := BuildCheckpoint(prefix, threadID)
	delete(cp, constants.ConfigKeyThreadID)
	delete(cp, constants.ConfigKeyCheckpointID)
	delete(cp, "__pregel_checkpoint_id")
	if cfg.NewInput != nil {
		input, ok := cfg.NewInput.(map[string]any)
		if !ok {
			return nil, errorf("fork input must be a channel map")
		}
		for k, v := range input {
			if k == "" || strings.HasPrefix(k, "__") || k == constants.ConfigKeyThreadID || k == constants.ConfigKeyCheckpointID {
				return nil, errorf("reserved channel name")
			}
			cp[k] = v
		}
	}
	// Save checkpoint into a MemorySaver (or caller-provided checkpointer).
	saver := cfg.Checkpointer
	if saver == nil {
		saver = checkpoint.NewMemorySaver()
	}

	if err := saver.Put(ctx, map[string]any{
		constants.ConfigKeyThreadID:     threadID,
		constants.ConfigKeyCheckpointID: cpID,
	}, cp); err != nil {
		return nil, fmt.Errorf("save fork checkpoint: %w", err)
	}

	callbacks := pregel.NewCallbackManager()
	callbacks.AddCallback(recorder)
	return cfg.ForkEngine.ResumeFork(events.ContextWithRecorder(ctx, recorder), saver, threadID, cpID, callbacks)
}

func errEventNotFound(id events.EventID) error {
	return errorf("event not found: %s", id)
}
