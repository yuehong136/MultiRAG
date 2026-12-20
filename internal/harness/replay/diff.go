package replay

import (
	"context"
	"maps"
	"reflect"
	"slices"

	"multirag/internal/harness/events"
)

// DiffResult contains the comparison of two execution traces.
type DiffResult struct {
	// LeftTraceID identifies the left (reference) trace.
	LeftTraceID string

	// RightTraceID identifies the right (candidate) trace.
	RightTraceID string

	// MissingInRight are events present in the left trace but absent in the right.
	MissingInRight []*events.Event

	// MissingInLeft are events present in the right trace but absent in the left.
	MissingInLeft []*events.Event

	// Mismatched are events that exist in both traces but have different payloads.
	Mismatched []EventMismatch

	// StateDiff captures differences in state transitions.
	StateDiff map[string]StateDiff

	// ToolCallDiff captures differences in tool invocations.
	ToolCallDiff []ToolCallDiff

	// LLMResponseDiff captures differences in LLM responses.
	LLMResponseDiff []LLMResponseDiff

	// FinalOutputDiff is the difference in the final output (empty when identical).
	FinalOutputDiff string
}

// EventMismatch describes a single event-level difference between two traces.
type EventMismatch struct {
	Clock      uint64
	LeftEvent  *events.Event
	RightEvent *events.Event
	Field      string
	LeftValue  string
	RightValue string
}

// StateDiff describes a difference in state at a specific point.
type StateDiff struct {
	Clock      uint64
	Key        string
	LeftValue  any
	RightValue any
}

// ToolCallDiff describes a difference in a tool invocation between two traces.
type ToolCallDiff struct {
	Index       int
	ToolName    string
	LeftResult  any
	RightResult any
	LeftError   string
	RightError  string
}

// LLMResponseDiff describes a difference in an LLM response between two traces.
type LLMResponseDiff struct {
	Index        int
	LeftContent  string
	RightContent string
}

// Diff compares two execution traces from the same event store.
// It identifies events that are present in one trace but not the other,
// and events that exist in both but differ in content.
func Diff(ctx context.Context, left, right events.EventLog, leftTraceID, rightTraceID string) (*DiffResult, error) {
	result := &DiffResult{
		LeftTraceID:  leftTraceID,
		RightTraceID: rightTraceID,
		StateDiff:    make(map[string]StateDiff),
	}

	// Collect events from both traces.
	leftEvents, err := readAllEvents(ctx, left, leftTraceID)
	if err != nil {
		return nil, err
	}
	rightEvents, err := readAllEvents(ctx, right, rightTraceID)
	if err != nil {
		return nil, err
	}

	// Build lookup maps.
	leftByClock := make(map[uint64]*events.Event)
	for _, ev := range leftEvents {
		leftByClock[ev.Clock] = ev
	}
	rightByClock := make(map[uint64]*events.Event)
	for _, ev := range rightEvents {
		rightByClock[ev.Clock] = ev
	}

	// Collect all clock values.
	allClocks := make(map[uint64]bool)
	for _, ev := range leftEvents {
		allClocks[ev.Clock] = true
	}
	for _, ev := range rightEvents {
		allClocks[ev.Clock] = true
	}

	// Compare event by event.
	for _, clock := range slices.Sorted(maps.Keys(allClocks)) {
		leftEv, leftOk := leftByClock[clock]
		rightEv, rightOk := rightByClock[clock]

		switch {
		case leftOk && !rightOk:
			result.MissingInRight = append(result.MissingInRight, leftEv)
		case !leftOk && rightOk:
			result.MissingInLeft = append(result.MissingInLeft, rightEv)
		case leftOk && rightOk:
			// Both exist — compare.
			if leftEv.Type != rightEv.Type {
				result.Mismatched = append(result.Mismatched, EventMismatch{
					Clock:      clock,
					LeftEvent:  leftEv,
					RightEvent: rightEv,
					Field:      "type",
					LeftValue:  string(leftEv.Type),
					RightValue: string(rightEv.Type),
				})
			}
			if leftEv.Hash != rightEv.Hash {
				result.Mismatched = append(result.Mismatched, EventMismatch{
					Clock:      clock,
					LeftEvent:  leftEv,
					RightEvent: rightEv,
					Field:      "payload",
					LeftValue:  leftEv.Hash,
					RightValue: rightEv.Hash,
				})
			}

			if leftEv.Type != rightEv.Type || leftEv.Hash == rightEv.Hash {
				continue
			}
			switch leftEv.Type {
			case events.EventLLMCallEnd:
				var a, b events.LLMCallPayload
				if err := parsePair(leftEv, rightEv, &a, &b); err != nil {
					return nil, err
				}
				if a.Content != b.Content {
					result.LLMResponseDiff = append(result.LLMResponseDiff, LLMResponseDiff{Index: len(result.LLMResponseDiff), LeftContent: a.Content, RightContent: b.Content})
				}
			case events.EventToolCallResult:
				var a, b events.ToolCallPayload
				if err := parsePair(leftEv, rightEv, &a, &b); err != nil {
					return nil, err
				}
				if a.ToolName != b.ToolName || a.Error != b.Error || !reflect.DeepEqual(a.Result, b.Result) {
					result.ToolCallDiff = append(result.ToolCallDiff, ToolCallDiff{Index: len(result.ToolCallDiff), ToolName: a.ToolName, LeftResult: a.Result, RightResult: b.Result, LeftError: a.Error, RightError: b.Error})
				}
			case events.EventStateWrite:
				var a, b events.StateTransitionPayload
				if err := parsePair(leftEv, rightEv, &a, &b); err != nil {
					return nil, err
				}
				if a.Channel != b.Channel || !reflect.DeepEqual(a.NewValue, b.NewValue) {
					result.StateDiff[a.Channel] = StateDiff{Clock: clock, Key: a.Channel, LeftValue: a.NewValue, RightValue: b.NewValue}
				}
			case events.EventGraphEnd:
				result.FinalOutputDiff = "graph end payload or metadata differs"
			}
		}
	}
	return result, nil
}

func parsePair(left, right *events.Event, a, b any) error {
	if err := parsePayload(left, a); err != nil {
		return err
	}
	return parsePayload(right, b)
}

func readAllEvents(ctx context.Context, store events.EventLog, traceID string) ([]*events.Event, error) {
	if traceID == "" || store == nil {
		return nil, errorf("event store and trace ID required")
	}
	return store.Range(ctx, 0, 0, events.EventFilter{TraceID: traceID})
}
