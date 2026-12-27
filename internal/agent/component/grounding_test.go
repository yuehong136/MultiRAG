package component

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
)

type invocationFunc func(context.Context, ChatInvokeRequest) (*ChatInvokeResponse, error)

func (f invocationFunc) Invoke(ctx context.Context, _ *gorm.DB, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
	return f(ctx, req)
}

type capturingChatModel struct {
	fakeToolCallingChatModel
	generate func([]*schema.Message, ...model.Option) (*schema.Message, error)
}

func (m *capturingChatModel) Generate(_ context.Context, messages []*schema.Message, options ...model.Option) (*schema.Message, error) {
	return m.generate(messages, options...)
}

func (m *capturingChatModel) WithTools([]*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	return m, nil
}

func TestAgent_GroundsWithAuthorizedModel(t *testing.T) {
	for _, tc := range []struct {
		name       string
		cite       bool
		chunks     []map[string]any
		reject     bool
		wantStatus string
		wantCalls  int
	}{
		{name: "grounded", cite: true, chunks: []map[string]any{{"id": "0", "content": "observed fact"}}, wantStatus: "applied", wantCalls: 2},
		{name: "no_chunks", cite: true, wantStatus: "no_chunks", wantCalls: 1},
		{name: "disabled", chunks: []map[string]any{{"id": "0", "content": "observed fact"}}, wantCalls: 1},
		{name: "followup_error", cite: true, chunks: []map[string]any{{"id": "0", "content": "observed fact"}}, reject: true, wantStatus: "error: citation model unavailable", wantCalls: 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			state := runtime.NewCanvasState("run", "task")
			state.SetRetrievalChunks(tc.chunks)
			calls := 0
			ctx := WithModelResolver(runtime.WithState(context.Background(), state), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
				if id != "authorized" {
					t.Fatalf("unexpected model %s", id)
				}
				return &capturingChatModel{generate: func(messages []*schema.Message, opts ...model.Option) (*schema.Message, error) {
					calls++
					if top := model.GetCommonOptions(nil, opts...).TopP; top == nil || *top != 0.5 {
						t.Fatalf("top_p=%v", top)
					}
					if calls == 1 {
						if messages[len(messages)-1].Content != "question" {
							t.Fatalf("agent messages=%v", messages)
						}
						return schema.AssistantMessage("answer", nil), nil
					}
					if !strings.Contains(messages[0].Content, "observed fact") || messages[len(messages)-1].Content != "answer" {
						t.Fatalf("grounding messages=%v", messages)
					}
					if tc.reject {
						return nil, errors.New("provider unavailable")
					}
					return schema.AssistantMessage("answer [ID:0]", nil), nil
				}}, nil
			})
			node, err := New("Agent", map[string]any{"model_id": "authorized", "user_prompt": "question", "cite": tc.cite, "top_p": 0.5})
			if err != nil {
				t.Fatal(err)
			}
			out, err := node.Invoke(ctx, nil, nil)
			status, _ := out["grounding_status"].(string)
			want := "answer"
			if tc.wantStatus == "applied" {
				want = "answer [ID:0]"
			}
			if err != nil || status != tc.wantStatus || out["content"] != want || calls != tc.wantCalls {
				t.Fatalf("out=%v err=%v calls=%d", out, err, calls)
			}
		})
	}
}

func TestAgent_ToolCallSummaryAndQuestionRewrite(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.AppendHistory("user", "Old question")
	state.AppendHistory("assistant", "Old answer")
	ctx := WithChatInvoker(runtime.WithState(context.Background(), state), invocationFunc(func(_ context.Context, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
		input := req.Messages[len(req.Messages)-1].Content
		switch {
		case strings.Contains(input, "Old answer"):
			return &ChatInvokeResponse{Content: "Standalone question"}, nil
		case strings.Contains(input, "lookup"):
			return &ChatInvokeResponse{Content: "Looked up an entry."}, nil
		default:
			t.Fatalf("unexpected follow-up: %s", input)
			return nil, nil
		}
	}))
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		if p.UserPrompt != "Standalone question" {
			t.Fatalf("prompt=%q", p.UserPrompt)
		}
		return schema.AssistantMessage("answer", []schema.ToolCall{{ID: "call", Function: schema.FunctionCall{Name: "lookup", Arguments: `{"query":"example"}`}}}), nil
	})
	node, err := New("Agent", map[string]any{"model_id": "selected", "user_prompt": "And then?", "optimize_multi_turn": true})
	if err != nil {
		t.Fatal(err)
	}
	out, err := node.Invoke(ctx, nil, nil)
	history := state.HistorySnapshot()
	memory := state.MemorySnapshot()
	if len(memory) != 1 || memory[0]["user"] != "Standalone question" || memory[0]["assistant"] != "answer" || memory[0]["summary"] != "Looked up an entry." {
		t.Fatalf("memory=%v", memory)
	}
	if err != nil || out["content"] != "answer" || len(history) != 2 || history[1]["content"] != "Old answer" {
		t.Fatalf("out=%v history=%v err=%v", out, history, err)
	}
}

func TestAgent_GetInputForm_UsesPromptReferences(t *testing.T) {
	node := NewAgentComponent(AgentParam{
		SystemPrompt: "Use {sys.query}, {{sys.user_id}}, {sys.tenant_id}",
		UserPrompt:   "{{sys.query}} {previous@result}",
		Meta:         AgentMeta{Name: "questioner", Parameters: map[string]AgentMetaParam{"question": {Type: "string", Required: true}}},
	})
	form := node.GetInputForm()
	if len(form) != 3 {
		t.Fatal(form)
	}
	for _, key := range []string{"sys.query", "sys.user_id", "previous@result"} {
		field, ok := form[key].(map[string]any)
		if !ok || field["type"] != "line" || field["name"] != key || field["optional"] != false {
			t.Fatal(form)
		}
	}
	delete(form, "sys.query")
	if len(node.GetInputForm()) != 3 || !node.param.Meta.Parameters["question"].Required || node.param.Meta.Name != "questioner" {
		t.Fatal("debug fields changed the agent metadata")
	}
	if fields := NewAgentComponent(AgentParam{Meta: node.param.Meta}).GetInputForm(); len(fields) != 0 {
		t.Fatal(fields)
	}
	node.Reset()
}

func TestAgentSummaryFailureLeavesMemoryAndHistoryUntouched(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.AppendCurrentUser("ask")
	ctx := WithChatInvoker(runtime.WithState(t.Context(), state), invocationFunc(func(_ context.Context, _ ChatInvokeRequest) (*ChatInvokeResponse, error) {
		return nil, errors.New("summary failed")
	}))
	withAgentRunner(t, func(_ context.Context, _ AgentParam) (*schema.Message, error) {
		return schema.AssistantMessage("answer", []schema.ToolCall{{ID: "call", Function: schema.FunctionCall{Name: "lookup", Arguments: "{}"}}}), nil
	})
	node, err := New("Agent", map[string]any{"model_id": "selected", "user_prompt": "ask"})
	if err != nil {
		t.Fatal(err)
	}
	out, err := node.Invoke(ctx, nil, nil)
	if err != nil || out["content"] != "answer" || len(state.MemorySnapshot()) != 0 || len(state.PriorHistorySnapshot()) != 0 || len(state.HistorySnapshot()) != 1 {
		t.Fatal(out, err)
	}
}
