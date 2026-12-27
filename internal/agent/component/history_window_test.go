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
		if _, err = c.Invoke(ctx, nil, nil); err != nil {
			t.Fatal(err)
		}
		if !slices.Equal(got, test.want) {
			t.Fatalf("window=%d got %v want %v", test.window, got, test.want)
		}
	}
}

func TestAgentFactoryMessageHistoryWindow(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value any
		want  int
	}{
		{"default", nil, 13},
		{"disabled", 0, 0},
		{"explicit", float64(12), 12},
	} {
		t.Run(tc.name, func(t *testing.T) {
			params := map[string]any{"model_id": "fixture", "user_prompt": "current", "optimize_history_window": 3}
			if tc.value != nil {
				params["message_history_window_size"] = tc.value
			}
			factory, err := New("Agent", params)
			if err != nil {
				t.Fatal(err)
			}
			node := factory.(*AgentComponent)
			if node.param.MessageHistoryWindowSize != tc.want || node.param.OptimizeHistoryWindow != 3 {
				t.Fatal(node.param)
			}
			child, err := agentFromDSL(params, 1)
			if err != nil || child.param.MessageHistoryWindowSize != tc.want {
				t.Fatal(child, err)
			}
			if overridden := mergeAgentParam(node.param, map[string]any{"message_history_window_size": 1}, true); overridden.MessageHistoryWindowSize != 1 || node.param.MessageHistoryWindowSize != tc.want {
				t.Fatal("override not scoped to invocation")
			}
		})
	}
	for _, bad := range []any{-1, "3", float64(1.5), true} {
		if _, err := New("Agent", map[string]any{"model_id": "fixture", "message_history_window_size": bad}); err == nil {
			t.Fatalf("accepted window %v", bad)
		}
	}
}

func TestBuildAgentInputMessagesUsesConversationTurnWindow(t *testing.T) {
	state := runtime.NewCanvasState("run", "canvas")
	state.AppendHistory("user", "again")
	state.AppendHistory("assistant", map[string]any{"content": "last answer"})
	state.AppendMemory("user", "assistant", "private tool output")
	state.AppendCurrentUser("again")
	ctx := runtime.WithState(t.Context(), state)
	for _, tc := range []struct {
		window int
		want   []string
	}{
		{0, []string{"new again"}},
		{1, []string{"last answer", "new again"}},
		{2, []string{"again", "last answer", "new again"}},
		{int(^uint(0) >> 1), []string{"again", "last answer", "new again"}},
	} {
		p := AgentParam{UserPrompt: "new again", MessageHistoryWindowSize: tc.window}
		var got []string
		for _, m := range buildAgentInputMessages(ctx, p) {
			got = append(got, m.Content)
		}
		if !slices.Equal(got, tc.want) || len(state.HistorySnapshot()) != 3 {
			t.Fatalf("window %d got %#v", tc.window, got)
		}
	}
	state.AppendCurrentUser("another")
	p := AgentParam{UserPrompt: "replace unanswered", MessageHistoryWindowSize: 1, VisualFiles: []string{"data:image/png;base64,cGl4ZWw="}}
	got := buildAgentInputMessages(ctx, p)
	if len(got) != 1 || got[0].Role != schema.User || len(got[0].UserInputMultiContent) != 2 || got[0].UserInputMultiContent[0].Text != p.UserPrompt || *got[0].UserInputMultiContent[1].Image.URL != p.VisualFiles[0] {
		t.Fatalf("current image prompt changed: %#v", got)
	}
}
