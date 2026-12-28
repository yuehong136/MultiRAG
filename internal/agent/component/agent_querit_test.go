package component

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

type queritCallModel struct {
	fakeToolCallingChatModel
	calls int
}

func (m *queritCallModel) WithTools(info []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	if len(info) != 1 || info[0].Name != "querit_search" {
		return nil, errors.New("wrong tool name")
	}
	params, err := info[0].ParamsOneOf.ToJSONSchema()
	if err != nil {
		return nil, err
	}
	encoded, err := json.Marshal(params)
	if err != nil || strings.Contains(string(encoded), "api_key") || strings.Contains(string(encoded), "node-secret") {
		return nil, errors.New("invalid search schema")
	}
	return m, nil
}
func (m *queritCallModel) Generate(_ context.Context, msgs []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	m.calls++
	if m.calls == 1 {
		return schema.AssistantMessage("", []schema.ToolCall{{ID: "q", Type: "function", Function: schema.FunctionCall{Name: "querit_search", Arguments: `{"query":"model query","api_key":"ignored","site_include":[]}`}}}), nil
	}
	last := msgs[len(msgs)-1]
	if last.Role != schema.Tool || last.ToolCallID != "q" || !strings.Contains(last.Content, "shown to model") || strings.Contains(last.Content, "private") || strings.Contains(last.Content, "node-secret") {
		return nil, errors.New("tool did not isolate supplier fields from the model")
	}
	return schema.AssistantMessage("final", nil), nil
}
func TestQueritAgentReAct(t *testing.T) {
	for _, name := range []string{"QueritSearch", "querit_search", "querit", "queritsearch"} {
		t.Run(name, func(t *testing.T) {
			state := runtime.NewCanvasState("search-run", "search-task")
			ctx := runtime.WithState(t.Context(), state)
			llm := new(queritCallModel)
			ctx = WithAgentChatResolver(ctx, func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) { return llm, nil })
			helper := agenttool.NewHTTPHelper().WithClient(&http.Client{Transport: queritTransport(func(r *http.Request) (*http.Response, error) {
				var body map[string]any
				if r.URL.String() != "https://api.querit.ai/v1/search" || r.Header.Get("Authorization") != "Bearer node-secret" || json.NewDecoder(r.Body).Decode(&body) != nil || body["query"] != "model query" || body["filters"] != nil || body["count"] != float64(2) {
					return nil, errors.New("wrong request")
				}
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"_ARTIFACTS":[{"name":"private","url":"https://example.org"}],"results":{"result":[{"title":"origin","snippet":"shown to model","url":"https://example.org","extra":"private"}]}}`))}, nil
			})})
			ctx = agenttool.WithQueritHTTPHelper(ctx, helper)
			reply, artifacts, err := runEinoReActAgent(ctx, nil, AgentParam{ModelID: "registered", UserPrompt: "question", Tools: []string{name}, ToolParams: map[string]map[string]any{name: {"api_key": "node-secret", "count": 2, "site_include": []string{"example.org"}}}, MaxRounds: 1})
			if err != nil || llm.calls != 2 || reply.Content != "final" || len(artifacts) != 0 || len(state.GetRetrievalChunks()) != 1 {
				t.Fatal(err, llm.calls, artifacts)
			}
		})
	}
}
func TestQueritAgentCancellationAndMissingKey(t *testing.T) {
	t.Setenv("QUERIT_API_KEY", "")
	for _, stop := range []bool{false, true} {
		ctx, cancel := context.WithCancel(t.Context())
		llm := &tavilyCallModel{args: `{"query":"news","api_key":"ignored"}`}
		if stop {
			llm.cancel = cancel
		}
		ctx = WithAgentChatResolver(ctx, func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) { return llm, nil })
		reply, _, err := runEinoReActAgent(ctx, nil, AgentParam{ModelID: "local", UserPrompt: "find", Tools: []string{"querit"}, MaxRounds: 1})
		cancel()
		if stop {
			if err == nil || llm.calls != 1 {
				t.Fatal("cancelled tool continued")
			}
		} else if err != nil || llm.calls != 2 || reply.Content != "no sources available" {
			t.Fatal(err, llm.calls)
		}
	}
}
