// Package component — LLM unit tests (Phase 2 P0, plan §2.11.3 row 5).
//
// Tests use a stub ChatInvoker to avoid the network. The production path
// flows through einoChatInvoker + models.NewEinoChatModel + the real
// provider driver; here we focus on the component contract:
//   - inputs → outputs map shape
//   - json_output parsing
//   - Stream variant emits the same payload + closes
//   - error path surfaces invoker errors
//   - variable reference substitution is the canvas engine's job, not
//     this component's — we only verify the raw user_prompt is passed
//     through to the invoker.
package component

import (
	"context"
	"errors"
	"slices"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
)

// stubInvoker is a programmable ChatInvoker used by these tests.
type stubInvoker struct {
	resp     *ChatInvokeResponse
	err      error
	captured *ChatInvokeRequest
	calls    int
}

func (s *stubInvoker) Invoke(_ context.Context, _ *gorm.DB, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
	s.calls++
	cp := req
	s.captured = &cp
	if s.err != nil {
		return nil, s.err
	}
	return s.resp, nil
}

// withStubInvoker swaps the package-level ChatInvoker for the duration of t.
func withStubInvoker(t *testing.T, s ChatInvoker) {
	t.Helper()
	prev := getDefaultChatInvoker()
	SetDefaultChatInvoker(s)
	t.Cleanup(func() { SetDefaultChatInvoker(prev) })
}

func TestLLM_Invoke_HappyPath(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "hello", Model: "echo-model", Stopped: true, Tokens: 7}}
	withStubInvoker(t, stub)

	c := NewLLMComponent(LLMParam{ModelID: "echo-model"})
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "hi",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["content"], "hello"; got != want {
		t.Errorf("content=%v, want %v", got, want)
	}
	if got, want := out["model"], "echo-model"; got != want {
		t.Errorf("model=%v, want %v", got, want)
	}
	if got, want := out["stopped"], true; got != want {
		t.Errorf("stopped=%v, want %v", got, want)
	}
	if stub.calls != 1 {
		t.Errorf("invoker calls=%d, want 1", stub.calls)
	}
	if stub.captured == nil || stub.captured.ModelName != "echo-model" {
		t.Errorf("ModelName not propagated: %+v", stub.captured)
	}
	if len(stub.captured.Messages) != 1 || stub.captured.Messages[0].Role != schema.User || stub.captured.Messages[0].Content != "hi" {
		t.Errorf("messages not built correctly: %+v", stub.captured.Messages)
	}
}

func TestLLM_Invoke_JSONOutput(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: `{"k":"v"}`, Model: "echo", Stopped: true}}
	withStubInvoker(t, stub)

	c := NewLLMComponent(LLMParam{ModelID: "echo"})
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "give me json",
		"json_output": true,
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["content"], `{"k":"v"}`; got != want {
		t.Errorf("content=%v, want %v", got, want)
	}
	parsed, ok := out["json"].(map[string]any)
	if !ok {
		t.Fatalf("json output missing or wrong type: %T", out["json"])
	}
	if parsed["k"] != "v" {
		t.Errorf("json[k]=%v, want v", parsed["k"])
	}
}

func TestLLM_Invoke_SystemAndUser(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "ok", Model: "echo"}}
	withStubInvoker(t, stub)

	c := NewLLMComponent(LLMParam{ModelID: "echo"})
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"system_prompt": "you are helpful",
		"user_prompt":   "say hi",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got := len(stub.captured.Messages); got != 2 {
		t.Fatalf("messages=%d, want 2", got)
	}
	if stub.captured.Messages[0].Role != schema.System || stub.captured.Messages[0].Content != "you are helpful" {
		t.Errorf("system msg wrong: %+v", stub.captured.Messages[0])
	}
	if stub.captured.Messages[1].Role != schema.User || stub.captured.Messages[1].Content != "say hi" {
		t.Errorf("user msg wrong: %+v", stub.captured.Messages[1])
	}
}

func TestLLM_Stream(t *testing.T) {
	stub := &stubInvoker{resp: &ChatInvokeResponse{Content: "streamed", Model: "echo", Stopped: true}}
	withStubInvoker(t, stub)

	c := NewLLMComponent(LLMParam{ModelID: "echo"})
	ch, err := c.Stream(context.Background(), nil, map[string]any{"user_prompt": "go"})
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	var got map[string]any
	select {
	case got = <-ch:
	case <-context.Background().Done():
		t.Fatal("context cancelled before chunk")
	}
	if got["content"] != "streamed" {
		t.Errorf("chunk content=%v, want 'streamed'", got["content"])
	}
	if done := <-ch; done["done"] != true || done["model"] != "echo" {
		t.Fatalf("completion frame = %v", done)
	}
	if _, open := <-ch; open {
		t.Error("Stream channel did not close after completion")
	}
}

func TestLLM_Invoke_MissingModelID(t *testing.T) {
	withStubInvoker(t, &stubInvoker{resp: &ChatInvokeResponse{Content: "should not be called"}})
	c := NewLLMComponent(LLMParam{}) // no model_id
	_, err := c.Invoke(context.Background(), nil, map[string]any{"user_prompt": "x"})
	if err == nil {
		t.Fatal("expected ParamError for missing model_id")
	}
	var pe *ParamError
	if !errors.As(err, &pe) {
		t.Errorf("err type=%T, want *ParamError", err)
	}
}

func TestLLM_Invoke_InvokerError(t *testing.T) {
	stub := &stubInvoker{err: errors.New("upstream blew up")}
	withStubInvoker(t, stub)
	c := NewLLMComponent(LLMParam{ModelID: "echo"})
	_, err := c.Invoke(context.Background(), nil, map[string]any{"user_prompt": "x"})
	if err == nil {
		t.Fatal("expected error to propagate")
	}
	if stub.calls != 1 {
		t.Errorf("calls=%d, want 1", stub.calls)
	}
}

func TestLLM_Registered(t *testing.T) {
	names := RegisteredNames()
	if !slices.Contains(names, "llm") {
		t.Fatalf("LLM not registered; names=%v", names)
	}
	// And a factory round-trip.
	c, err := New("LLM", map[string]any{"model_id": "echo"})
	if err != nil {
		t.Fatalf("New(LLM): %v", err)
	}
	if c.Name() != "LLM" {
		t.Errorf("Name()=%q, want LLM", c.Name())
	}
}

func TestLLM_ThinkingFieldRoundTrip(t *testing.T) {
	for _, mode := range []string{"enabled", "disabled", "auto", "", "default"} {
		got := mergeLLMParam(LLMParam{}, map[string]any{"thinking": mode})
		want := mode
		if mode == "default" {
			want = ""
		}
		if got.Thinking != want {
			t.Fatalf("mode=%q got=%q", mode, got.Thinking)
		}
		if (len(thinkingOptions(got.Thinking)) != 0) != (mode == "enabled" || mode == "disabled") {
			t.Fatalf("unexpected provider override for %q", mode)
		}
	}
	if got := mergeLLMParam(LLMParam{Thinking: "enabled"}, map[string]any{"thinking": "default"}); got.Thinking != "" {
		t.Fatalf("inherited mode not cleared: %q", got.Thinking)
	}
}

func TestLLM_LiveRetryBeforeFirstDeltaOnly(t *testing.T) {
	for _, early := range []bool{false, true} {
		failure := errors.New("controlled stream failure")
		calls := 0
		scripted := &liveAgentModel{stream: func(_ context.Context, _ []*schema.Message, _ []model.Option) (*schema.StreamReader[*schema.Message], error) {
			calls++
			if early && calls == 1 {
				return nil, failure
			}
			reader, writer := schema.Pipe[*schema.Message](3)
			writer.Send(&schema.Message{Role: schema.Assistant, ReasoningContent: "plan", Content: "one"}, nil)
			if early {
				writer.Send(&schema.Message{Content: "one"}, nil)
			} else {
				writer.Send(nil, failure)
			}
			writer.Close()
			return reader, nil
		}}
		ctx := WithModelResolver(t.Context(), func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) { return scripted, nil })
		ctx = WithChatInvoker(ctx, newRetryInvoker(&einoChatInvoker{}, 2, 0))
		var got []string
		ctx = runtime.WithMessageEmitter(ctx, func(text, reasoning string) error { got = append(got, text+"/"+reasoning); return nil })
		answer, err := NewLLMComponent(LLMParam{ModelID: "mock", UserPrompt: "hello"}).Invoke(ctx, nil, nil)
		if early {
			if err != nil || calls != 2 || !slices.Equal(got, []string{"one/plan", "one/"}) || answer["content"] != "oneone" || answer["thinking"] != "plan" {
				t.Fatal(got, err, calls, answer)
			}
		} else if !errors.Is(err, failure) || calls != 1 || !slices.Equal(got, []string{"one/plan"}) || answer != nil {
			t.Fatal(got, err, calls, answer)
		}
	}
}

func TestLLM_LiveReaderRejectsInvalidRolesAndStopsOnConsumerError(t *testing.T) {
	for _, role := range []schema.RoleType{schema.Tool, schema.Assistant} {
		m := &liveAgentModel{stream: func(context.Context, []*schema.Message, []model.Option) (*schema.StreamReader[*schema.Message], error) {
			return schema.StreamReaderFromArray([]*schema.Message{{Role: role, Content: "first"}, {Content: "next"}}), nil
		}}
		seen := 0
		out, err := streamModelAnswer(t.Context(), m, nil, func(string, string) error { seen++; return context.Canceled })
		if out != nil || err == nil || role == schema.Tool && seen != 0 || role == schema.Assistant && (seen != 1 || !errors.Is(err, context.Canceled)) {
			t.Fatal(out, err, seen)
		}
	}
}
