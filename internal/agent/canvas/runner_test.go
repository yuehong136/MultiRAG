package canvas

import (
	"context"
	"multirag/internal/agent/runtime"
	"testing"
)

func TestMessageEmitterScopedToVisibleProducer(t *testing.T) {
	var got string
	ctx := WithMessageEmitters(t.Context(), map[string]runtime.MessageEmitter{"target": func(text, thought string) error { got += text + thought; return nil }})
	for _, id := range []string{"auxiliary", "target", "sibling"} {
		invoke := withNodeEvents(id, "LLM", func(ctx context.Context, _ map[string]any) (map[string]any, error) {
			if emit := runtime.MessageEmitterFromContext(ctx); emit != nil {
				return nil, emit(id, "!")
			}
			return nil, nil
		})
		if _, err := invoke(ctx, nil); err != nil {
			t.Fatal(err)
		}
	}
	if got != "target!" || runtime.MessageEmitterFromContext(ctx) != nil {
		t.Fatalf("leaked component emitter: %q", got)
	}
}
