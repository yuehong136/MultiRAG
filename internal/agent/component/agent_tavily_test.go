package component

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
)

// Keep the real ReAct orchestration and tool registry. Missing credentials
// exercise a local tool failure without ever contacting a provider.
type tavilyCallModel struct {
	fakeToolCallingChatModel
	args   string
	calls  int
	cancel context.CancelFunc
}

func (m *tavilyCallModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	m.tools = tools
	return m, nil
}

func (m *tavilyCallModel) Generate(_ context.Context, messages []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	m.calls++
	if m.calls == 1 {
		if len(m.tools) != 1 {
			return nil, errors.New("missing Tavily tool")
		}
		if m.cancel != nil {
			m.cancel()
		}
		return &schema.Message{Role: schema.Assistant, ToolCalls: []schema.ToolCall{
			{ID: "search-call", Type: "function", Function: schema.FunctionCall{Name: m.tools[0].Name, Arguments: m.args}},
		}}, nil
	}
	reply := messages[len(messages)-1]
	var data map[string]any
	if reply.Role != schema.Tool || reply.ToolCallID != "search-call" || json.Unmarshal([]byte(reply.Content), &data) != nil {
		return nil, errors.New("model did not receive the original tool result")
	}
	if failure, ok := data["_ERROR"].(string); !ok || !strings.Contains(failure, "api_key") {
		return nil, errors.New("expected a safe missing-key explanation")
	}
	return schema.AssistantMessage("no sources available", nil), nil
}

func TestAgentTavilyRecovery(t *testing.T) {
	for _, tc := range []struct {
		name, node, args string
		input            map[string]any
	}{
		{"tavily", "TavilySearch", `{"query":"news"}`, map[string]any{"query": "news"}},
		{"tavily_extract", "TavilyExtract", `{"urls":["https://example.org"]}`, map[string]any{"urls": "https://example.org"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			node, err := New(tc.node, map[string]any{})
			if err != nil {
				t.Fatal(err)
			}
			out, err := node.Invoke(t.Context(), nil, tc.input)
			if failure, ok := out["_ERROR"].(string); err != nil || !ok || !strings.Contains(failure, "api_key") {
				t.Fatal("the standalone component lost its failure", out, err)
			}
			for _, stop := range []bool{false, true} {
				ctx, cancel := context.WithCancel(t.Context())
				llm := &tavilyCallModel{args: tc.args}
				if stop {
					llm.cancel = cancel
				}
				ctx = WithAgentChatResolver(ctx, func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) { return llm, nil })
				reply, artifacts, err := runEinoReActAgent(ctx, nil, AgentParam{ModelID: "local", UserPrompt: "find news", Tools: []string{tc.name}, MaxRounds: 1})
				cancel()
				if stop {
					if err == nil || llm.calls != 1 {
						t.Fatal("cancellation must stop the model loop", err, llm.calls)
					}
					continue
				}
				if err != nil || llm.calls != 2 || reply.Content != "no sources available" || len(artifacts) != 0 {
					t.Fatal("expected one recoverable call", reply, err, llm.calls, artifacts)
				}
			}
		})
	}
}
