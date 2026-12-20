package core

import (
	"context"
	"io"
	"strings"
	"sync"
	"time"

	"multirag/internal/harness/core/schema"
	"multirag/internal/harness/events"
)

// ---- Model Wrapper: records LLM calls via EventRecorder from context ----

// eventRecorderModelWrapper wraps a Model and records each invocation to the
// EventRecorder found in the context (via events.RecorderFromContext).
type eventRecorderModelWrapper[M MessageType] struct {
	inner Model[M]
}

func wrapModelWithEventRecorder[M MessageType](inner Model[M]) Model[M] {
	return &eventRecorderModelWrapper[M]{inner: inner}
}

func (w *eventRecorderModelWrapper[M]) Generate(ctx context.Context, msgs []M, opts ...ModelOption) (M, error) {
	rec := events.RecorderFromContext(ctx)
	if rec == nil {
		return w.inner.Generate(ctx, msgs, opts...)
	}
	finish := beginRecordedCall(ctx, rec, msgs)
	resp, err := w.inner.Generate(ctx, msgs, opts...)
	finish(contentOf(resp), 0, err)
	return resp, err
}

// The generic Model interface does not expose provider, model name or usage.
func beginRecordedCall[M MessageType](ctx context.Context, rec *events.EventRecorder, msgs []M) func(string, int, error) {
	start := time.Now()
	rec.RecordModelStart(ctx, "unknown", "")
	input := make([]any, len(msgs))
	for i, msg := range msgs {
		input[i] = msg
	}
	return func(content string, chunks int, err error) {
		if err != nil {
			rec.RecordError(ctx, err.Error())
			return
		}
		rec.RecordModelEnd(ctx, events.LLMCallPayload{Model: "unknown", Messages: input, Content: content, Chunks: chunks, DurationMs: time.Since(start).Milliseconds()})
	}
}

func (w *eventRecorderModelWrapper[M]) Stream(ctx context.Context, msgs []M, opts ...ModelOption) (*schema.StreamReader[M], error) {
	rec := events.RecorderFromContext(ctx)
	if rec == nil {
		return w.inner.Stream(ctx, msgs, opts...)
	}
	finish := beginRecordedCall(ctx, rec, msgs)
	reader, err := w.inner.Stream(ctx, msgs, opts...)
	if err != nil {
		finish("", 0, err)
		return reader, err
	}
	if reader == nil {
		rec.RecordError(ctx, "missing stream reader")
		return reader, nil
	}
	var content strings.Builder
	var mu sync.Mutex
	chunks := 0
	done := false
	reader.Observe(func(msg M, err error) {
		mu.Lock()
		defer mu.Unlock()
		if done {
			return
		}
		if err != nil {
			done = true
			if err == io.EOF {
				err = nil
			}
			finish(content.String(), chunks, err)
			return
		}
		text := contentOf(msg)
		content.WriteString(text)
		chunks++
		rec.RecordLLMChunk(ctx, "unknown", text)
	})
	return reader, nil
}

func (w *eventRecorderModelWrapper[M]) BindTools(tools []*schema.ToolInfo) error {
	return w.inner.BindTools(tools)
}

// ---- Handler that injects the wrapper via TypedReActMiddleware.WrapModel ----

type eventRecorderModelHandler[M MessageType] struct{ BaseMiddleware[M] }

// NewEventRecorderModelWrapper creates a middleware handler that wraps the model
// to record LLM invocations to the EventRecorder stored in context.
// Usage:
//
//	recorder := events.NewEventRecorder(store)
//	ctx := events.ContextWithRecorder(ctx, recorder)
//	cfg := &ReActConfig[*schema.Message]{
//	    Model: model,
//	    Middlewares: []TypedReActMiddleware[*schema.Message]{
//	        NewEventRecorderModelWrapper[*schema.Message](),
//	    },
//	}
func NewEventRecorderModelWrapper[M MessageType]() *eventRecorderModelHandler[M] {
	return &eventRecorderModelHandler[M]{}
}

func (h *eventRecorderModelHandler[M]) WrapModel(ctx context.Context, m Model[M], mc *TypedModelContext[M]) (Model[M], error) {
	// Models can be built before the per-run context exists. Resolve the recorder at invocation.
	return wrapModelWithEventRecorder(m), nil
}

// contentOf extracts the text content from a response message.
func contentOf[M MessageType](resp M) string {
	if msg, ok := any(resp).(*schema.Message); ok && msg != nil {
		return msg.Content
	}
	if am, ok := any(resp).(*schema.AgenticMessage); ok && am != nil {
		return am.Content
	}
	return ""
}
