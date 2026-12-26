package component

import (
	"context"
	"slices"
	"testing"

	"github.com/cloudwego/eino/schema"
	"multirag/internal/agent/runtime"
)

func TestLLMHistoryWindowDoesNotDuplicateActiveQuestion(t *testing.T) {
	for _, test := range []struct {
		window int
		want   []string
	}{
		{0, []string{"again"}},
		{1, []string{"earlier answer", "again"}},
		{5, []string{"again", "earlier answer", "again"}},
	} {
		state := runtime.NewCanvasState("run", "canvas")
		state.AppendHistory("user", "again")
		state.AppendHistory("assistant", map[string]any{"content": "earlier answer", "downloads": []any{}})
		state.AppendMemory("old", "answer", "not model history")
		state.AppendCurrentUser("again")
		var got []string
		ctx := WithChatInvoker(runtime.WithState(t.Context(), state), invocationFunc(func(_ context.Context, request ChatInvokeRequest) (*ChatInvokeResponse, error) {
			for _, m := range request.Messages {
				if m.Role != schema.System {
					got = append(got, m.Content)
				}
			}
			return &ChatInvokeResponse{Content: "ok"}, nil
		}))
		c, err := New("LLM", map[string]any{"model_id": "selected", "user_prompt": "again", "message_history_window_size": test.window})
		if err != nil {
			t.Fatal(err)
		}
		if _, err = c.Invoke(ctx, nil); err != nil {
			t.Fatal(err)
		}
		if !slices.Equal(got, test.want) {
			t.Fatalf("window=%d got %v want %v", test.window, got, test.want)
		}
	}
}
