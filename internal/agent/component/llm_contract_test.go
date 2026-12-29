package component

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/agent/canvas"
	"multirag/internal/agent/chat"
	"multirag/internal/agent/runtime"
)

func TestLLM_FactoryCitationHistorySamplerAndStructuredRetry(t *testing.T) {
	state := runtime.NewCanvasState("run", "canvas")
	state.AppendHistory("user", "outside window")
	state.AppendHistory("assistant", "recent answer")
	state.SetVar("begin", "value", "expanded")
	ctx := runtime.WithState(context.Background(), state)
	var captured []ChatInvokeRequest
	ctx = WithChatInvoker(ctx, invocationFunc(func(_ context.Context, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
		captured = append(captured, req)
		if len(captured) == 1 {
			return &ChatInvokeResponse{Content: `{"other":1}`}, nil
		}
		return &ChatInvokeResponse{Content: `{"required":7}`, Thinking: "analysis", Model: "selected"}, nil
	}))
	node, err := New("LLM", map[string]any{"model_id": "selected", "system_prompt": "instructions", "user_prompt": "{{begin@value}}",
		"top_p": 0.35, "message_history_window_size": 1, "output_structure": map[string]any{"required": true}})
	if err != nil {
		t.Fatal(err)
	}
	out, err := node.Invoke(ctx, nil, nil)
	if err != nil || out["content"] != `{"required":7}` || out["thinking"] != "analysis" || len(captured) != 2 {
		t.Fatalf("out=%v err=%v calls=%d", out, err, len(captured))
	}
	value, ok := out["structured"].(map[string]any)
	if !ok || value["required"] == nil {
		t.Fatalf("structured=%v", out["structured"])
	}
	first := captured[0]
	if first.TopP == nil || *first.TopP != 0.35 || len(first.Messages) != 3 ||
		!strings.Contains(first.Messages[0].Content, "[ID:") || first.Messages[1].Content != "recent answer" || first.Messages[2].Content != "expanded" {
		t.Fatalf("wrong citation/history ordering or provider options")
	}
	retry := captured[1]
	if len(retry.Messages) != 5 || retry.Messages[3].Content != `{"other":1}` || !strings.Contains(retry.Messages[4].Content, "required") {
		t.Fatalf("retry messages=%+v", retry.Messages)
	}
}

func TestLLM_RetryBudgetAndTerminalStructuredFailure(t *testing.T) {
	providerErr := errors.New("provider failure")
	calls := 0
	bare := invocationFunc(func(_ context.Context, _ ChatInvokeRequest) (*ChatInvokeResponse, error) {
		calls++
		return nil, providerErr
	})
	boot := newRetryInvoker(bare, 2, 0)
	ctx := WithChatInvoker(context.Background(), boot)
	node := NewLLMComponent(LLMParam{ModelID: "selected", UserPrompt: "go", MaxRetries: 1, DelayAfterError: time.Nanosecond})
	if _, err := node.Invoke(ctx, nil, nil); !errors.Is(err, providerErr) || calls != 2 {
		t.Fatalf("override calls=%d err=%v", calls, err)
	}
	calls = 0
	node = NewLLMComponent(LLMParam{ModelID: "selected", UserPrompt: "go"})
	if _, err := node.Invoke(ctx, nil, nil); !errors.Is(err, providerErr) || calls != 3 {
		t.Fatalf("boot calls=%d err=%v", calls, err)
	}
	if _, err := node.Invoke(ctx, nil, map[string]any{"delay_after_error": 0.001}); !errors.Is(err, providerErr) || calls != 4 {
		t.Fatalf("delay-only calls=%d err=%v", calls, err)
	}
	calls = 0
	ctx = WithChatInvoker(context.Background(), invocationFunc(func(_ context.Context, _ ChatInvokeRequest) (*ChatInvokeResponse, error) {
		calls++
		return &ChatInvokeResponse{Content: "invalid object"}, nil
	}))
	out, err := node.Invoke(ctx, nil, map[string]any{"output_structure": map[string]any{"key": true}})
	if out != nil || err == nil || calls != 2 {
		t.Fatalf("structured failure=%v,%v calls=%d", out, err, calls)
	}
}

func TestLLM_InlineImagesReachAuthorizedModel(t *testing.T) {
	const image = "data:image/png;base64,YWJj"
	node, err := New("LLM", map[string]any{"model_id": "selected", "user_prompt": "describe", "cite": false, "visual_files": []any{image, image}})
	if err != nil {
		t.Fatal(err)
	}
	calls := 0
	ctx := WithModelResolver(context.Background(), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		if id != "selected" {
			t.Fatalf("model=%s", id)
		}
		return &capturingChatModel{generate: func(messages []*schema.Message, _ ...model.Option) (*schema.Message, error) {
			calls++
			if len(messages) != 1 {
				t.Fatalf("messages=%v", messages)
			}
			parts := messages[0].UserInputMultiContent
			if len(parts) != 2 || parts[0].Text != "describe" || parts[1].Image == nil || *parts[1].Image.URL != image {
				t.Fatalf("parts=%v", parts)
			}
			return &schema.Message{Role: schema.Assistant, Content: "image seen", ReasoningContent: "thinking"}, nil
		}}, nil
	})
	out, err := node.Invoke(ctx, nil, nil)
	if err != nil || out["content"] != "image seen" || out["thinking"] != "thinking" || calls != 1 {
		t.Fatalf("out=%v err=%v calls=%d", out, err, calls)
	}
	if _, err := node.Invoke(ctx, nil, map[string]any{"visual_files": "https://example.org/remote.png"}); err == nil || calls != 1 {
		t.Fatalf("remote image err=%v calls=%d", err, calls)
	}
	if _, err := node.Invoke(ctx, nil, map[string]any{"chat_template_kwargs": map[string]any{"seed": 1}}); !errors.Is(err, ErrNotImplemented) || calls != 1 {
		t.Fatalf("kwargs err=%v calls=%d", err, calls)
	}
}

func TestLLM_StreamErrorAndCancellation(t *testing.T) {
	stub := &stubInvoker{err: errors.New("test provider failed")}
	node := NewLLMComponent(LLMParam{ModelID: "selected", UserPrompt: "go"})
	ctx := WithChatInvoker(context.Background(), stub)
	ch, err := node.Stream(ctx, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if frame := <-ch; !strings.Contains(frame["error"].(string), "test provider failed") {
		t.Fatal(frame)
	}
	if frame, ok := <-ch; ok {
		t.Fatal(frame)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	ch, err = node.Stream(cancelled, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if frame, ok := <-ch; ok || stub.calls != 1 {
		t.Fatalf("cancel produced %v calls=%d", frame, stub.calls)
	}
}

func TestLLM_ThinkingAndContentReachDownstreamMessage(t *testing.T) {
	graph := &canvas.Canvas{Components: map[string]canvas.CanvasComponent{
		"begin": {Obj: canvas.CanvasComponentObj{ComponentName: "Begin"}, Downstream: []string{"llm"}},
		"llm": {
			Obj:      canvas.CanvasComponentObj{ComponentName: "LLM", Params: map[string]any{"model_id": "selected", "user_prompt": "{{sys.query}}"}},
			Upstream: []string{"begin"}, Downstream: []string{"message"},
		},
		"message": {
			Obj:      canvas.CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "{{llm@thinking}} / {{llm@content}}"}},
			Upstream: []string{"llm"},
		},
	}}
	compiled, err := canvas.Compile(t.Context(), graph)
	if err != nil {
		t.Fatal(err)
	}
	state := runtime.NewCanvasState("run", "canvas")
	ctx := WithChatInvoker(runtime.WithState(t.Context(), state), &stubInvoker{
		resp: &ChatInvokeResponse{Content: "answer", Thinking: "reasoning", Model: "selected"},
	})
	if _, err := compiled.Workflow.Invoke(ctx, map[string]any{"query": "question"}); err != nil {
		t.Fatal(err)
	}
	content, err := state.GetVar("message@content")
	if err != nil || content != "reasoning / answer" {
		t.Fatalf("terminal content=%v error=%v", content, err)
	}
}

func TestLLM_PenaltiesReachConfiguredInvoker(t *testing.T) {
	node, err := New("LLM", map[string]any{"llm_id": "tenant-model", "user_prompt": "entry", "frequency_penalty": 0.6, "presence_penalty": 0.3})
	if err != nil {
		t.Fatal(err)
	}
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "ok"}}
	_, err = node.Invoke(WithChatInvoker(t.Context(), stub), nil, map[string]any{"presence_penalty": 0.0})
	if err != nil || stub.captured == nil || stub.captured.PresencePenalty == nil || *stub.captured.PresencePenalty != 0 || stub.captured.FrequencyPenalty == nil || *stub.captured.FrequencyPenalty != 0.6 {
		t.Fatal("sampling settings lost", err)
	}
}

func TestLLMSharedPlanningUsesAuthorizedModel(t *testing.T) {
	input := []schema.Message{{Role: schema.User, Content: "plan"}}
	if _, err := chat.Complete(t.Context(), nil, "selected", input, 128); !errors.Is(err, ErrNotImplemented) {
		t.Fatal("missing request authorization", err)
	}
	ctx := WithModelResolver(t.Context(), func(ctx context.Context, db *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		if id != "selected" {
			t.Fatalf("planner switched model to %q", id)
		}
		return &capturingChatModel{generate: func(in []*schema.Message, opts ...model.Option) (*schema.Message, error) {
			if len(in) != 1 || in[0].Content != "plan" {
				t.Fatal("messages", in)
			}
			return schema.AssistantMessage("authorized", nil), nil
		}}, nil
	})
	reply, err := chat.Complete(ctx, nil, "selected", input, 128)
	if reply != "authorized" || err != nil {
		t.Fatal(reply, err)
	}
	scoped := WithChatInvoker(ctx, &stubInvoker{resp: &ChatInvokeResponse{Content: "request"}})
	reply, err = chat.Complete(scoped, nil, "selected", input, 128)
	if reply != "request" || err != nil {
		t.Fatal(reply, err)
	}
}
