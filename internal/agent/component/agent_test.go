// Package component — Agent unit tests (Phase 2 P0, plan §2.11.3 row 8).
//
// Tests inject a canned agentRunner to verify the component contract
// without requiring a real model or eino react agent runtime:
//
//  1. NoToolsReAct: the runner returns a plain answer → component
//     surfaces content with empty tool_calls.
//  2. ToolCallRound: the runner returns a message with ToolCalls →
//     component extracts them into the tool_calls output.
//  3. ExhaustRoundsError: the runner reaches the step limit → the
//     component returns an error output for the canvas handler.
//  4. MissingModelID: the component rejects before calling the runner.
package component

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/cloudwego/eino/components/model"
	einotool "github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/compose"
	"github.com/cloudwego/eino/flow/agent/react"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

// withAgentRunner replaces the package-level agentRunner for the duration
// of t.
func withAgentRunner(t *testing.T, fn func(context.Context, AgentParam) (*schema.Message, error)) {
	t.Helper()
	prev := agentRunner
	agentRunner = func(ctx context.Context, _ *gorm.DB, p AgentParam) (*schema.Message, []map[string]any, error) {
		msg, err := fn(ctx, p)
		return msg, []map[string]any{}, err
	}
	t.Cleanup(func() { agentRunner = prev })
}

func TestAgent_NoToolsReAct(t *testing.T) {
	var calls int
	withAgentRunner(t, func(_ context.Context, _ AgentParam) (*schema.Message, error) {
		calls++
		return &schema.Message{Role: schema.Assistant, Content: "the answer is 42"}, nil
	})

	c := NewAgentComponent(AgentParam{ModelID: "stub", MaxRounds: 3})
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "what is 6*7?",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["content"], "the answer is 42"; got != want {
		t.Errorf("content=%v, want %v", got, want)
	}
	toolCalls, ok := out["tool_calls"].([]map[string]any)
	if !ok {
		t.Fatalf("tool_calls missing or wrong type: %T", out["tool_calls"])
	}
	if len(toolCalls) != 0 {
		t.Errorf("tool_calls=%d, want 0", len(toolCalls))
	}
	if calls != 1 {
		t.Errorf("runner called %d times, want 1", calls)
	}
}

func TestAgent_ToolCallRound(t *testing.T) {
	var calls int
	withAgentRunner(t, func(_ context.Context, _ AgentParam) (*schema.Message, error) {
		calls++
		return &schema.Message{
			Role:    schema.Assistant,
			Content: "final answer based on tool",
			ToolCalls: []schema.ToolCall{
				{
					ID:   "call_1",
					Type: "function",
					Function: schema.FunctionCall{
						Name:      "search",
						Arguments: `{"q": "ragflow"}`,
					},
				},
			},
		}, nil
	})

	c := NewAgentComponent(AgentParam{ModelID: "stub", MaxRounds: 3})
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "find out about ragflow",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["content"], "final answer based on tool"; got != want {
		t.Errorf("content=%v, want %v", got, want)
	}
	toolCalls, ok := out["tool_calls"].([]map[string]any)
	if !ok {
		t.Fatalf("tool_calls missing or wrong type: %T", out["tool_calls"])
	}
	if len(toolCalls) != 1 {
		t.Fatalf("tool_calls=%d, want 1", len(toolCalls))
	}
	if toolCalls[0]["name"] != "search" {
		t.Errorf("tool name=%v, want search", toolCalls[0]["name"])
	}
	if calls != 1 {
		t.Errorf("runner called %d times, want 1", calls)
	}
}

func TestAgent_DefaultAndConfiguredRounds(t *testing.T) {
	for _, test := range []struct {
		params map[string]any
		want   int
	}{{nil, 5}, {map[string]any{"max_rounds": 1}, 1}, {map[string]any{"max_rounds": 100}, 100}} {
		cmp, err := New("Agent", test.params)
		if err != nil {
			t.Fatal(err)
		}
		if got := cmp.(*AgentComponent).param.MaxRounds; got != test.want {
			t.Errorf("rounds = %d, want %d", got, test.want)
		}
	}
}

func TestAgent_ExhaustRoundsError(t *testing.T) {
	withAgentRunner(t, func(_ context.Context, _ AgentParam) (*schema.Message, error) {
		return nil, errors.New("[GraphRunError] exceeds max steps")
	})

	c := NewAgentComponent(AgentParam{ModelID: "stub", MaxRounds: 2})
	out, err := c.Invoke(t.Context(), nil, map[string]any{"user_prompt": "x"})
	if err != nil || out["_ERROR"] != "**ERROR**: [GraphRunError] exceeds max steps" {
		t.Fatalf("round exhaustion: output=%v, err=%v", out, err)
	}
}

func TestAgent_MissingModelID(t *testing.T) {
	c := NewAgentComponent(AgentParam{MaxRounds: 1})
	_, err := c.Invoke(context.Background(), nil, map[string]any{"user_prompt": "x"})
	if err == nil {
		t.Fatal("expected ParamError for missing model_id")
	}
	var pe *ParamError
	if !errors.As(err, &pe) {
		t.Errorf("err type=%T, want *ParamError", err)
	}
}

func TestAgent_UnknownToolName(t *testing.T) {
	c := NewAgentComponent(AgentParam{
		ModelID:   "stub",
		MaxRounds: 1,
		Tools:     []string{"does_not_exist"},
	})
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "x",
	})
	if err == nil {
		t.Fatal("expected error for unknown tool")
	}
	if !strings.Contains(err.Error(), `build tools: agent tool: unsupported tool "does_not_exist"`) {
		t.Fatalf("err = %q, want unsupported tool message", err.Error())
	}
}

func TestAgent_ToolConfigurationPassesToRunner(t *testing.T) {
	var captured AgentParam
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		captured = p
		return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
	})

	c := NewAgentComponent(AgentParam{ModelID: "stub", MaxRounds: 1})
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "x",
		"tools": []any{
			"akshare", "arxiv", "crawler", "deepl", "duckduckgo", "email", "github", "google", "google_scholar", "pubmed",
			"qweather", "searxng", "tavily", "tavily_extract", "tushare", "wikipedia", "yahoo_finance", "execute_sql",
		},
		"tool_params": map[string]any{
			"execute_sql": map[string]any{
				"db_type":     "mysql",
				"host":        "127.0.0.1",
				"port":        3306,
				"database":    "demo",
				"username":    "u",
				"password":    "p",
				"max_records": 10,
			},
		},
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if len(captured.Tools) != 18 {
		t.Fatalf("captured.Tools len = %d, want 18", len(captured.Tools))
	}
	if captured.ToolParams == nil || captured.ToolParams["execute_sql"] == nil {
		t.Fatalf("captured.ToolParams missing execute_sql: %#v", captured.ToolParams)
	}
}

type fakeToolCallingChatModel struct {
	tools []*schema.ToolInfo
}

func (m *fakeToolCallingChatModel) Generate(_ context.Context, _ []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
}

func (m *fakeToolCallingChatModel) Stream(_ context.Context, _ []*schema.Message, _ ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	sr, sw := schema.Pipe[*schema.Message](1)
	go func() {
		defer sw.Close()
		_ = sw.Send(&schema.Message{Role: schema.Assistant, Content: "ok"}, io.EOF)
	}()
	return sr, nil
}

func (m *fakeToolCallingChatModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	cp := *m
	cp.tools = append([]*schema.ToolInfo(nil), tools...)
	return &cp, nil
}

func TestAgent_CanCreateReactAgentWithSupportedTools(t *testing.T) {
	p := AgentParam{
		Tools: []string{
			"akshare", "arxiv", "crawler", "deepl", "duckduckgo", "email", "github", "google", "google_scholar", "pubmed",
			"qweather", "searxng", "tavily", "tavily_extract", "tushare", "wikipedia", "yahoo_finance", "execute_sql",
		},
		ToolParams: map[string]map[string]any{
			"execute_sql": {
				"db_type":     "mysql",
				"host":        "127.0.0.1",
				"port":        3306,
				"database":    "demo",
				"username":    "u",
				"password":    "p",
				"max_records": 10,
			},
		},
		MaxRounds: 1,
	}
	tools, err := buildAgentTools(t.Context(), p)
	if err != nil {
		t.Fatalf("buildAgentTools: %v", err)
	}
	if len(tools) != len(p.Tools) {
		t.Fatalf("len(tools) = %d, want %d", len(tools), len(p.Tools))
	}
	_, err = react.NewAgent(context.Background(), &react.AgentConfig{
		ToolCallingModel: &fakeToolCallingChatModel{},
		ToolsConfig: compose.ToolsNodeConfig{
			Tools: tools,
		},
		MaxStep: 1,
	})
	if err != nil {
		t.Fatalf("react.NewAgent(all tools): %v", err)
	}
}

func TestAgent_Registered(t *testing.T) {
	c, err := New("Agent", map[string]any{"model_id": "stub", "user_prompt": "x"})
	if err != nil {
		t.Fatalf("New(Agent): %v", err)
	}
	if c.Name() != "Agent" {
		t.Errorf("Name()=%q, want Agent", c.Name())
	}
}

// exhaustStepsModel is a scripted ToolCallingChatModel that emits a
// tool_call on every Generate and never returns final content. It
// is the input driver for TestAgent_ReActExhaustsSteps, which needs
// the eino ReAct loop to hit its MaxStep ceiling.
type exhaustStepsModel struct {
	turn       int
	rounds     [][]*schema.Message
	boundTools []*schema.ToolInfo
	toolName   string
	toolArgs   string
}

func (m *exhaustStepsModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	m.boundTools = tools
	return m, nil
}

func (m *exhaustStepsModel) Generate(_ context.Context, in []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	cp := make([]*schema.Message, len(in))
	copy(cp, in)
	m.rounds = append(m.rounds, cp)
	m.turn++
	return &schema.Message{
		Role: schema.Assistant,
		ToolCalls: []schema.ToolCall{{
			ID:   fmt.Sprintf("call_%d", m.turn),
			Type: "function",
			Function: schema.FunctionCall{
				Name:      m.toolName,
				Arguments: m.toolArgs,
			},
		}},
	}, nil
}

func (m *exhaustStepsModel) Stream(_ context.Context, _ []*schema.Message, _ ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	sr, sw := schema.Pipe[*schema.Message](1)
	sw.Close()
	return sr, nil
}

// TestAgent_ReActExhaustsSteps drives a real react.NewAgent whose
// scripted model always returns a tool_call and never returns final
// content. With MaxStep: 2 the loop must terminate with an error
// from eino's MaxStep guard, while the real ExeSQLTool is invoked
// at least once on the way. This is the eino error-path counterpart
// to TestExeSQL_RealReactAgent_ExecutesTool: the latter proves the
// happy path (model returns tool_call, framework runs tool, model
// returns final); this one proves the loop guard.
func TestAgent_ReActExhaustsSteps(t *testing.T) {
	t.Parallel()

	// Real ExeSQLTool with sqlmock. The query is identical across
	// turns; sqlmock's QueryMatcherEqual will accept each call.
	// eino's MaxStep=2 with a tool_call-only model invokes the tool
	// exactly once before the loop guard fires (per eino's react
	// internals — the second iteration is the MaxStep check itself,
	// not a new tool call), so stage one ping + one query.
	db, mock, err := sqlmock.New(sqlmock.QueryMatcherOption(sqlmock.QueryMatcherEqual), sqlmock.MonitorPingsOption(true))
	if err != nil {
		t.Fatalf("sqlmock.New: %v", err)
	}
	defer db.Close()
	mock.ExpectPing()
	mock.ExpectBegin()
	mock.ExpectQuery("SELECT 1").WillReturnRows(sqlmock.NewRows([]string{"x"}).AddRow(1)).RowsWillBeClosed()
	mock.ExpectRollback()
	mock.ExpectClose()

	// Default sql.Open would try to connect to a real MySQL; the
	// dialer stub makes the tool talk to sqlmock instead.
	dialer := func(_, _ string) (*sql.DB, error) { return db, nil }
	// BuildByName goes through the public registry — the same path
	// AgentComponent.buildAgentTools takes. This proves the agent's
	// own wiring (ToolsConfig -> real BaseTool) works under the
	// MaxStep guard, not a backdoor constructor.
	built, err := agenttool.BuildByName("execute_sql", map[string]any{
		"db_type":     "mysql",
		"host":        "127.0.0.1",
		"port":        3306,
		"database":    "demo",
		"username":    "u",
		"password":    "p",
		"max_records": 10,
	})
	if err != nil {
		t.Fatalf("agenttool.BuildByName(execute_sql): %v", err)
	}
	exeSQLTool, ok := built.(*agenttool.ExeSQLTool)
	if !ok {
		t.Fatalf("BuildByName(execute_sql) returned %T, want *ExeSQLTool", built)
	}
	realTool := exeSQLTool.WithExeSQLDialer(dialer)

	mdl := &exhaustStepsModel{
		toolName: "execute_sql",
		toolArgs: `{"sql": "SELECT 1"}`,
	}

	agent, err := react.NewAgent(context.Background(), &react.AgentConfig{
		ToolCallingModel: mdl,
		ToolsConfig: compose.ToolsNodeConfig{
			Tools: []einotool.BaseTool{realTool},
		},
		MaxStep: 2,
	})
	if err != nil {
		t.Fatalf("react.NewAgent: %v", err)
	}

	out, err := agent.Generate(context.Background(), []*schema.Message{
		schema.UserMessage("loop forever"),
	})
	if err == nil {
		t.Fatalf("agent.Generate returned no error; out=%+v — expected MaxStep exhaustion", out)
	}
	if mdl.turn != 1 {
		t.Errorf("model.Generate called %d times, want 1 before MaxStep guard", mdl.turn)
	}
	if !strings.Contains(strings.ToLower(err.Error()), "max") || !strings.Contains(strings.ToLower(err.Error()), "step") {
		t.Errorf("expected step-limit error, got %v", err)
	}
	if len(mdl.boundTools) != 1 || mdl.boundTools[0].Name != "execute_sql" {
		names := make([]string, 0, len(mdl.boundTools))
		for _, ti := range mdl.boundTools {
			names = append(names, ti.Name)
		}
		t.Errorf("tools bound to model = %v, want [execute_sql]", names)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Errorf("sqlmock expectations: %v", err)
	}
}

func TestAgent_UnavailableToolFailsBeforeModel(t *testing.T) {
	for _, name := range []string{"code_exec", " CodeExec ", "jin10", "retrieval", " SearchMyDataset ", "search_my_dateset", "wencai"} {
		calls := 0
		ctx := WithModelResolver(context.Background(), func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) {
			calls++
			return &fakeToolCallingChatModel{}, nil
		})
		node := NewAgentComponent(AgentParam{ModelID: "42", UserPrompt: "hello", Tools: []string{name}})
		out, err := node.Invoke(ctx, nil, nil)
		if out != nil || !errors.Is(err, agenttool.ErrToolUnavailable) || calls != 0 {
			t.Fatalf("%s: out=%v err=%v model calls=%d", name, out, err, calls)
		}
	}
}

func TestAgent_ResolvesUserPromptFromCanvasState(t *testing.T) {
	var gotPrompt string
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		gotPrompt = p.UserPrompt
		return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
	})

	state := runtime.NewCanvasState("run-1", "task-1")
	state.SetSys("query", "what is marigold")
	ctx := runtime.WithState(context.Background(), state)

	c := NewAgentComponent(AgentParam{
		ModelID:    "stub",
		UserPrompt: "Question: {sys.query}",
		MaxRounds:  1,
	})
	if _, err := c.Invoke(ctx, nil, nil); err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if gotPrompt != "Question: what is marigold" {
		t.Fatalf("runner prompt = %q, want resolved sys.query", gotPrompt)
	}
}

func TestAgent_UsesPromptsListForSysQuery(t *testing.T) {
	var gotPrompt string
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		gotPrompt = p.UserPrompt
		return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
	})

	cmp, err := New("Agent", map[string]any{
		"model_id":    "stub",
		"sys_prompt":  "act as assistant",
		"user_prompt": "This is the order you need to send to the agent.",
		"prompts": []any{
			map[string]any{"role": "user", "content": "{sys.query}"},
		},
	})
	if err != nil {
		t.Fatalf("New(Agent): %v", err)
	}

	state := runtime.NewCanvasState("run-1", "task-1")
	state.SetSys("query", "用户真正的问题")
	ctx := runtime.WithState(context.Background(), state)

	if _, err := cmp.Invoke(ctx, nil, nil); err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if gotPrompt != "用户真正的问题" {
		t.Fatalf("runner prompt = %q, want sys.query from prompts list", gotPrompt)
	}
}

func TestAgent_FormatsRuntimePromptLikePython(t *testing.T) {
	var gotPrompt string
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		gotPrompt = p.UserPrompt
		return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
	})

	c := NewAgentComponent(AgentParam{
		ModelID:   "stub",
		MaxRounds: 1,
	})
	if _, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "write answer",
		"reasoning":   "selected because it can answer",
		"context":     "known facts",
	}); err != nil {
		t.Fatalf("Invoke: %v", err)
	}

	want := "\nREASONING:\nselected because it can answer\n\nCONTEXT:\nknown facts\n\nQUERY:\nwrite answer\n"
	if gotPrompt != want {
		t.Fatalf("runner prompt = %q, want %q", gotPrompt, want)
	}
}

func TestAgent_DefaultPromptUsesLiteralSysQuery(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.SetSys("query", "literal {sys.user_id}")
	state.SetSys("user_id", "hidden")
	ctx := runtime.WithState(t.Context(), state)
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		if p.UserPrompt != "literal {sys.user_id}" || p.SystemPrompt != "base\nrole" {
			t.Fatalf("unexpected prompts %q %q", p.UserPrompt, p.SystemPrompt)
		}
		return schema.AssistantMessage("ok", nil), nil
	})
	cmp, err := New("Agent", map[string]any{"model_id": "stub", "sys_prompt": "base", "prompts": []map[string]any{{"role": "system", "content": "role"}}, "user_prompt": agentUserPromptSchemaDefault})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = cmp.Invoke(ctx, nil, nil); err != nil {
		t.Fatal(err)
	}
}

func TestAgent_AcceptsCanvasToolObjects(t *testing.T) {
	var captured AgentParam
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		captured = p
		return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
	})

	c := NewAgentComponent(AgentParam{ModelID: "stub", MaxRounds: 1})
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"user_prompt": "x",
		"tools": []any{
			map[string]any{
				"component_name": "Retrieval",
				"name":           "Docs Retrieval",
				"params": map[string]any{
					"kb_ids": []any{"kb-1"},
					"top_n":  float64(3),
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if len(captured.Tools) != 1 || captured.Tools[0] != "Retrieval" {
		t.Fatalf("captured.Tools = %#v, want [Retrieval]", captured.Tools)
	}
	params := captured.ToolParams["retrieval"]
	if params == nil {
		t.Fatalf("captured.ToolParams missing retrieval: %#v", captured.ToolParams)
	}
	ids, ok := params["kb_ids"].([]any)
	if !ok || len(ids) != 1 || ids[0] != "kb-1" {
		t.Fatalf("retrieval kb_ids = %#v, want [kb-1]", params["kb_ids"])
	}
}
func TestAgent_NewAcceptsCanvasToolObjects(t *testing.T) {
	cmp, err := New("Agent", map[string]any{
		"model_id":    "stub",
		"user_prompt": "x",
		"tools": []any{
			map[string]any{
				"component_name": "Retrieval",
				"params": map[string]any{
					"dataset_ids": []any{"kb-1"},
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("New(Agent): %v", err)
	}
	agent, ok := cmp.(*AgentComponent)
	if !ok {
		t.Fatalf("New(Agent) returned %T, want *AgentComponent", cmp)
	}
	if len(agent.param.Tools) != 1 || agent.param.Tools[0] != "Retrieval" {
		t.Fatalf("agent.param.Tools = %#v, want [Retrieval]", agent.param.Tools)
	}
	if agent.param.ToolParams["retrieval"] == nil {
		t.Fatalf("agent.param.ToolParams missing retrieval: %#v", agent.param.ToolParams)
	}
	if _, err := agenttool.BuildAll(agent.param.Tools, agent.param.ToolParams); err != nil {
		t.Fatalf("buildAgentTools: %v", err)
	}
}

func TestAgentObjectConfigIsolatesChildAndForwardedInputs(t *testing.T) {
	raw := map[string]any{"top_n": 3}
	node, err := New("Agent", map[string]any{"llm_id": "model", "tools": []any{
		map[string]any{"component_name": "GitHub", "params": raw, "function_name": "repo"},
		map[string]any{"tool_name": "GoogleScholar", "params": map[string]any{"year_low": 2020}},
		map[string]any{"name": "KeenableSearch", "params": map[string]any{"mode": "pro"}},
		map[string]any{"component_name": "Agent", "name": "Analyst", "params": map[string]any{"llm_id": "child"}},
	}, "tool_params": map[string]any{"GOOGLESCHOLAR": map[string]any{"top_n": 5}}})
	if err != nil {
		t.Fatal(err)
	}
	p := node.(*AgentComponent).param
	if len(p.Tools) != 3 || len(p.children) != 1 || p.ToolParams["github"]["function_name"] != "repo" || raw["function_name"] != nil || p.ToolParams["googlescholar"]["top_n"] != 5 {
		t.Fatal("incorrect saved tool set", p.Tools)
	}
	raw["top_n"] = 10
	shadow := mergeAgentParam(p, map[string]any{"__cpn_id__": "other", "tools": []any{"email"}, "tool_params": map[string]any{"github": map[string]any{"top_n": 99}}, "driver": "bad", "api_key": "bad", "base_url": "bad"}, true)
	if len(shadow.Tools) != 3 || shadow.Tools[0] != "GitHub" || shadow.ToolParams["github"]["top_n"] != 3 || shadow.Driver != "" || shadow.APIKey != "" || shadow.BaseURL != "" {
		t.Fatal("predecessor changed tools or credentials")
	}
	built, err := buildAgentTools(t.Context(), shadow)
	if err != nil || len(built) != 4 {
		t.Fatal(err)
	}
	info, err := built[0].Info(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if fields, ok := node.(*AgentComponent).GetInputForm()[info.Name].(map[string]any); !ok || fields["query"] == nil {
		t.Fatal("missing tool form", info.Name)
	}
}

type liveAgentModel struct {
	fakeToolCallingChatModel
	stream func(context.Context, []*schema.Message, []model.Option) (*schema.StreamReader[*schema.Message], error)
}

func (m *liveAgentModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	m.tools = tools
	return m, nil
}

func (m *liveAgentModel) Stream(ctx context.Context, input []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	return m.stream(ctx, input, opts)
}

func TestAgent_LiveReActPreservesDeltasAndPrivateChild(t *testing.T) {
	for _, rounds := range []int{1, 8} {
		t.Run(fmt.Sprint(rounds), func(t *testing.T) { testDelegationRounds(t, rounds) })
	}
}

func testDelegationRounds(t *testing.T, budget int) {
	parent := &liveAgentModel{}
	child := &liveAgentModel{stream: func(context.Context, []*schema.Message, []model.Option) (*schema.StreamReader[*schema.Message], error) {
		return nil, errors.New("a subagent must not emit to its supervisor's public stream")
	}}
	rounds := 0
	parent.stream = func(_ context.Context, input []*schema.Message, opts []model.Option) (*schema.StreamReader[*schema.Message], error) {
		rounds++
		if len(parent.tools) != 1 || len(opts) == 0 {
			return nil, fmt.Errorf("missing bound tool or thinking option")
		}
		if rounds%2 == 1 {
			return schema.StreamReaderFromArray([]*schema.Message{
				{Role: schema.Assistant, ReasoningContent: "plan"},
				{Content: "prefix", ToolCalls: []schema.ToolCall{{ID: "task", Type: "function", Function: schema.FunctionCall{Name: parent.tools[0].Name, Arguments: `{"user_prompt":"inspect","reasoning":"delegate","context":"internal"}`}}}},
			}), nil
		}
		tool := input[len(input)-1]
		if tool.Role != schema.Tool || tool.ToolCallID != "task" || !strings.Contains(tool.Content, "ok") {
			return nil, fmt.Errorf("missing child tool response: %v", tool)
		}
		return schema.StreamReaderFromArray([]*schema.Message{
			{Role: schema.Assistant, Content: "a", ReasoningContent: "review"},
			{Content: "a"},
		}), nil
	}
	ctx := WithAgentChatResolver(t.Context(), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		switch id {
		case "parent":
			return parent, nil
		case "child":
			return child, nil
		default:
			return nil, errors.New("unexpected model")
		}
	})
	agent := NewAgentComponent(AgentParam{ModelID: "parent", UserPrompt: "question", Thinking: "enabled", MaxRounds: budget,
		children: []*childAgent{{name: "helper", description: "delegate task", node: NewAgentComponent(AgentParam{ModelID: "child"})}},
	})
	for i := 0; i < 2; i++ {
		var got []string
		output, err := agent.Invoke(runtime.WithMessageEmitter(ctx, func(text, thought string) error { got = append(got, text+"|"+thought); return nil }), nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		if strings.Join(got, ",") != "|plan,prefix|,a|review,a|" || output["content"] != "prefixaa" || output["thinking"] != "planreview" {
			t.Fatal(got, output)
		}
	}
	if rounds != 4 {
		t.Fatalf("called model %d times", rounds)
	}
}

func TestAgent_MessageStreamSkipsUnreferencedOutputs(t *testing.T) {
	for _, tc := range []struct {
		text   string
		format string
		prefix string
		live   bool
	}{
		{"", "", "", true},
		{"A[{{ Agent:1@content }}]/{Agent:1@content}", "markdown", "A[", true},
		{"{Agent:1@content}", "html", "", false},
		{"{{ Agent:1@content | upper }}", "", "", false},
		{"{other@content}", "", "", false},
		{"{Agent:1@content} / {other@content}", "", "", false},
		{"literal", "", "", false},
		{"{Agent:1@thinking}", "", "", false},
	} {
		prefix, live := MessageStreamPrefix(map[string]any{"content": []any{tc.text}, "output_format": tc.format}, "Agent:1")
		if live != tc.live || prefix != tc.prefix {
			t.Errorf("%+v -> %q, %v", tc, prefix, live)
		}
	}
}

func TestAgentExplicitlyEmptyUserPromptUsesCurrentFormAnswer(t *testing.T) {
	var prompts []AgentParam
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		prompts = append(prompts, p)
		return schema.AssistantMessage("ok", nil), nil
	})
	for _, raw := range []any{"", []any{map[string]any{"role": "user", "content": "   "}}, []map[string]any{{"role": "user", "content": ""}}} {
		c, err := New("Agent", map[string]any{"model_id": "stub", "sys_prompt": "User answer: {UserFillUp:age@years}", "prompts": raw})
		if err != nil {
			t.Fatal(err)
		}
		state := runtime.NewCanvasState("run", "task")
		state.SetSys("query", "1")
		ctx := runtime.WithState(t.Context(), state)
		for _, answer := range []string{"21", "22 {sys.query}"} {
			state.SetVar("UserFillUp:age", "years", answer)
			for _, order := range []string{"", "one-off", ""} {
				var args map[string]any
				if order != "" {
					args = map[string]any{"user_prompt": order}
				}
				if _, err := c.Invoke(ctx, nil, args); err != nil {
					t.Fatal(err)
				}
				got := prompts[len(prompts)-1]
				want := "User answer: " + answer
				user := want
				if order != "" {
					user = order
				}
				if got.SystemPrompt != want || got.UserPrompt != user {
					t.Fatalf("system=%q user=%q, want %q, %q", got.SystemPrompt, got.UserPrompt, want, user)
				}
			}
		}
	}
}

type historyAgentModel struct {
	fakeToolCallingChatModel
	requests chan []*schema.Message
}

func (m *historyAgentModel) WithTools([]*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	return m, nil
}

func (m *historyAgentModel) Generate(_ context.Context, messages []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	m.requests <- messages
	return &schema.Message{Role: schema.Assistant, Content: "ok"}, nil
}

func (m *historyAgentModel) Stream(_ context.Context, messages []*schema.Message, _ ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	m.requests <- messages
	return schema.StreamReaderFromArray([]*schema.Message{{Role: schema.Assistant, Content: "ok"}}), nil
}

func TestAgentReActHistoryAtModel(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, withTools := range []bool{false, true} {
			t.Run(fmt.Sprintf("stream=%t/tools=%t", stream, withTools), func(t *testing.T) {
				state := runtime.NewCanvasState("run", "canvas")
				state.AppendHistory("user", "first")
				state.AppendHistory("assistant", "answer")
				state.AppendCurrentUser("question")
				probe := &historyAgentModel{requests: make(chan []*schema.Message, 2)}
				ctx := WithAgentChatResolver(runtime.WithState(t.Context(), state), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
					if id != "fixture" {
						return nil, errors.New("wrong model")
					}
					return probe, nil
				})
				if stream {
					ctx = runtime.WithMessageEmitter(ctx, func(content, reasoning string) error { return nil })
				}
				params := map[string]any{"model_id": "fixture", "user_prompt": "current", "system_prompt": "rules"}
				if withTools {
					params["tools"] = []string{"google"}
				}
				node, err := New("Agent", params)
				if err != nil {
					t.Fatal(err)
				}
				out, err := node.Invoke(ctx, nil, map[string]any{})
				if err != nil || out["content"] != "ok" {
					t.Fatal(out, err)
				}
				if len(probe.requests) != 1 {
					t.Fatalf("model called %d times", len(probe.requests))
				}
				msgs := <-probe.requests
				if len(msgs) != 4 || msgs[0].Role != schema.System || msgs[0].Content != "rules" || msgs[1].Role != schema.User || msgs[1].Content != "first" || msgs[2].Role != schema.Assistant || msgs[2].Content != "answer" || msgs[3].Role != schema.User || msgs[3].Content != "current" {
					t.Fatal(msgs)
				}
			})
		}
	}
}

func TestAgentExecutionFailureKinds(t *testing.T) {
	for _, cause := range []error{errors.New("agent: exhausted rounds without final answer"), errors.New("build model: [GraphRunError] bad credentials"), fmt.Errorf("[GraphRunError] %w", context.Canceled), fmt.Errorf("[GraphRunError] %w", context.DeadlineExceeded)} {
		t.Run(cause.Error(), func(t *testing.T) {
			withAgentRunner(t, func(context.Context, AgentParam) (*schema.Message, error) { return nil, cause })
			result, err := NewAgentComponent(AgentParam{ModelID: "model", UserPrompt: "hello"}).Invoke(t.Context(), nil, nil)
			if !errors.Is(err, cause) || result != nil {
				t.Fatalf("provider or cancellation failure handled as graph output: %v %v", err, result)
			}
		})
	}
	withAgentRunner(t, func(context.Context, AgentParam) (*schema.Message, error) {
		return nil, errors.New("[GraphRunError] credential-data")
	})
	c := NewAgentComponent(AgentParam{ModelID: "model", UserPrompt: "hello"})
	result, err := c.Invoke(t.Context(), nil, nil)
	if err != nil || result["_ERROR"] != "**ERROR**: Agent execution failed." {
		t.Fatal("graph error was not sanitized")
	}
	tool := &childAgent{node: c}
	if answered, err := tool.InvokableRun(t.Context(), `{"user_prompt":"hello","reasoning":"why","context":"here"}`); err == nil || answered != "" || strings.Contains(err.Error(), "credential-data") {
		t.Fatal("child error escaped or became a successful answer")
	}
}

func TestAgentChildAliases(t *testing.T) {
	spec := func(name string) map[string]any {
		return map[string]any{"component_name": "Agent", "name": name, "params": map[string]any{"llm_id": "kid", "description": "from parameters", "message_history_window_size": 0}}
	}
	explicit := spec("展示名")
	explicit["function_name"] = "web_crawler"
	explicit["description"] = "explicit"
	mixed := spec("")
	mixed["id"] = "Agent:foo"
	mixed["component_name"] = " agENT "
	large := spec("")
	large["function_name"] = strings.Repeat("o", 80)
	node, err := agentFromDSL(map[string]any{"llm_id": "parent", "tools": []any{"crawler", spec("Agent"), explicit, spec("你好"), spec("世界"), spec("3rd child"), mixed, large, large}}, 0)
	if err != nil {
		t.Fatal(err)
	}
	expected := []string{"web_crawler", "Agent_1", "web_crawler_2", "agent", "agent_2", "agent_3rd_child", "Agent_foo", strings.Repeat("o", 64), strings.Repeat("o", 62) + "_2"}
	for run := 0; run < 2; run++ {
		tools, err := buildAgentTools(t.Context(), node.param)
		if err != nil || len(tools) != len(expected) {
			t.Fatalf("got %d tools: %v", len(tools), err)
		}
		for index, item := range tools {
			info, err := item.Info(t.Context())
			if err != nil || info.Name != expected[index] {
				t.Fatalf("tool %d = %v %v", index, info, err)
			}
			if index == 0 {
				continue
			}
			want := "from parameters"
			if index == 2 {
				want = "explicit"
			}
			if info.Desc != want {
				t.Fatal(info.Desc)
			}
			child := item.(*childAgent)
			if child.node.param.MessageHistoryWindowSize != 0 || child.node.param.MaxRounds != 5 {
				t.Fatal("lost explicit zero history or missing rounds default")
			}
		}
		if node.param.children[1].name != "web_crawler" {
			t.Fatal("mutated stored alias")
		}
	}
	if _, err := buildAgentTools(t.Context(), AgentParam{Tools: []string{"crawler", "web_crawler"}}); err == nil || !strings.Contains(err.Error(), "duplicate agent tool name") {
		t.Fatal("duplicate exposed static names", err)
	}
}

func TestAgentChildOrdersAndLimits(t *testing.T) {
	var calls int
	withAgentRunner(t, func(_ context.Context, p AgentParam) (*schema.Message, error) {
		calls++
		if p.UserPrompt != "\nREASONING:\nwhy\n\nCONTEXT:\nfacts {sys.query}\n\nQUERY:\nline\n{sys.query}\n" || p.ModelID != "kid" {
			t.Fatal(p.UserPrompt, p.ModelID)
		}
		return schema.AssistantMessage(`{"artifacts":["sample"]}`, nil), nil
	})
	params := map[string]any{"llm_id": "kid"}
	for depth := 1; depth <= 9; depth++ {
		params = map[string]any{"llm_id": "kid", "tools": []any{map[string]any{"component_name": "Agent", "name": "Agent", "params": params}}}
		node, err := agentFromDSL(params, 0)
		if (depth > 8) != (err != nil) {
			t.Fatalf("depth %d: %v", depth, err)
		}
		if depth != 1 {
			continue
		}
		child := node.param.children[0]
		if child.node.param.MessageHistoryWindowSize != 13 {
			t.Fatal("missing history default")
		}
		ctx, cancel := context.WithCancel(t.Context())
		cancel()
		if _, err = child.InvokableRun(ctx, `{"user_prompt":"ignored"}`); !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
		for _, raw := range []string{`{`, `[]`, `{}`, `{"user_prompt":""}`, `{"user_prompt":"This is the order you need to send to the agent."}`, `{"user_prompt":"job","context":null}`, `{"user_prompt":"job","reasoning":42}`, `{"user_prompt":"job","api_key":"override"}`} {
			if _, err := child.InvokableRun(t.Context(), raw); err == nil {
				t.Fatalf("accepted invalid order %q", raw)
			}
		}
		raw := `{"user_prompt":"line\n{sys.query}","context":"facts {sys.query}","reasoning":"why"}`
		state := runtime.NewCanvasState("test", "task")
		state.SetSys("query", "private query")
		output, err := child.InvokableRun(runtime.WithState(t.Context(), state), raw)
		if err != nil || output != `{"content":"{\"artifacts\":[\"sample\"]}"}` {
			t.Fatalf("child output not isolated: %q: %v", output, err)
		}
	}
	if calls != 1 {
		t.Fatalf("model invoked %d times", calls)
	}
}

type staticAgentInfo struct {
	info *schema.ToolInfo
	err  error
}

func (s staticAgentInfo) Info(context.Context) (*schema.ToolInfo, error) { return s.info, s.err }

func TestAgentRejectsInvalidToolMetadata(t *testing.T) {
	cause := errors.New("registry unavailable")
	for _, tool := range []staticAgentInfo{{}, {info: &schema.ToolInfo{Name: "  "}}, {err: cause}} {
		_, err := bindAgentChildren(t.Context(), []einotool.BaseTool{tool}, nil)
		if err == nil || tool.err != nil && !errors.Is(err, cause) {
			t.Fatal("unchecked metadata", err)
		}
	}
}

type configuredAgentSandbox struct{}

func (configuredAgentSandbox) ExecuteCode(context.Context, agenttool.SandboxRequest) (*agenttool.SandboxResponse, error) {
	return &agenttool.SandboxResponse{Stdout: "fixture"}, nil
}

func TestAgentCanvasToolBinding(t *testing.T) {
	prior := agenttool.GetSandboxClient()
	agenttool.SetSandboxClient(configuredAgentSandbox{})
	t.Cleanup(func() { agenttool.SetSandboxClient(prior) })
	node, err := New("Agent", map[string]any{"model_id": "fixture", "user_prompt": "request", "tools": []any{map[string]any{"component_name": " CodeExec "}}})
	if err != nil {
		t.Fatal(err)
	}
	tools, err := buildAgentTools(t.Context(), node.(*AgentComponent).param)
	if err != nil || len(tools) != 1 {
		t.Fatalf("configured sandbox: %v", err)
	}
	info, err := tools[0].Info(t.Context())
	if err != nil || info.Name != "execute_code" {
		t.Fatal("wrong sandbox binding")
	}
	if _, err = bindAgentChildren(t.Context(), append(tools, tools...), nil); err == nil {
		t.Fatal("duplicate non-retrieval accepted")
	}

	for _, ids := range [][]string{{"first", "second"}, {"second", "first"}} {
		rows := make([]any, 0, 2)
		for _, id := range ids {
			rows = append(rows, map[string]any{"component_name": "Retrieval", "params": map[string]any{"dataset_ids": []any{id}}})
		}
		c, err := New("Agent", map[string]any{"model_id": "fixture", "tools": rows, "tool_params": map[string]any{"retrieval": map[string]any{"dataset_ids": []any{"fallback"}}, "SEARCH_MY_DATESET_1": map[string]any{"dataset_ids": []any{"explicit"}}}})
		if err != nil {
			t.Fatal(err)
		}
		p := c.(*AgentComponent).param
		for i, key := range []string{"search_my_dateset_0", "search_my_dateset_1"} {
			selected := p.ToolParams[key]["dataset_ids"].([]any)
			if len(selected) != 1 || selected[0] != []string{ids[0], "explicit"}[i] {
				t.Fatal("tools share settings", p.ToolParams)
			}
		}
		built, err := agenttool.BuildAll(p.Tools, p.ToolParams)
		if err != nil {
			t.Fatal(err)
		}
		mixed, err := bindAgentChildren(t.Context(), built, []*childAgent{{name: "search_my_dateset_1"}})
		if err != nil || len(mixed) != 3 {
			t.Fatal(err)
		}
		names := map[string]bool{}
		for _, tool := range mixed {
			metadata, err := tool.Info(t.Context())
			if err != nil || names[metadata.Name] {
				t.Fatal("tool and child collision")
			}
			names[metadata.Name] = true
		}
	}
}

func TestAgent_LateToolAfterVisibleText(t *testing.T) {
	for _, mode := range []string{"tool", "answer", "provider-error", "invalid-arguments", "cancel", "reader-error"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			parent := &liveAgentModel{}
			visible, stopped := make(chan struct{}), make(chan struct{})
			var rounds, childCalls atomic.Int32
			parent.stream = func(ctx context.Context, input []*schema.Message, _ []model.Option) (*schema.StreamReader[*schema.Message], error) {
				switch rounds.Add(1) {
				case 1:
					if len(parent.tools) != 1 {
						return nil, errors.New("missing delegated tool")
					}
					name := parent.tools[0].Name
					reader, writer := schema.Pipe[*schema.Message](0)
					go func() {
						defer close(stopped)
						defer writer.Close()
						for _, part := range []*schema.Message{{Role: schema.Assistant, ReasoningContent: "plan"}, {Content: "part"}, {Content: "part"}} {
							if writer.Send(part, nil) {
								return
							}
						}
						select {
						case <-visible:
						case <-ctx.Done():
							return
						}
						if mode == "answer" {
							return
						}
						index := 0
						head := schema.ToolCall{Index: &index, ID: "one", Type: "function", Function: schema.FunctionCall{Name: name, Arguments: `{"user_prompt":`}}
						if writer.Send(&schema.Message{ToolCalls: []schema.ToolCall{head}}, nil) {
							return
						}
						if mode == "provider-error" {
							writer.Send(nil, errors.New("private fixture fault"))
						} else if mode != "invalid-arguments" {
							tail := schema.ToolCall{Index: &index, Function: schema.FunctionCall{Arguments: `"inspect","context":"private"}`}}
							writer.Send(&schema.Message{ToolCalls: []schema.ToolCall{tail}}, nil)
						}
					}()
					return reader, nil
				case 2:
					reply := input[len(input)-1]
					if reply.Role != schema.Tool || reply.ToolCallID != "one" || !strings.Contains(reply.Content, "ok") {
						return nil, errors.New("wrong delegated response")
					}
					return schema.StreamReaderFromArray([]*schema.Message{{Role: schema.Assistant, Content: "done"}}), nil
				default:
					return nil, errors.New("unexpected extra request")
				}
			}
			ctx = WithAgentChatResolver(ctx, func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
				if id == "parent" {
					return parent, nil
				}
				if id != "child" {
					return nil, errors.New("wrong child")
				}
				childCalls.Add(1)
				return &fakeToolCallingChatModel{}, nil
			})
			node := NewAgentComponent(AgentParam{ModelID: "parent", UserPrompt: "question", MaxRounds: 2,
				children: []*childAgent{{name: "helper", description: "delegate", node: NewAgentComponent(AgentParam{ModelID: "child"})}},
			})
			var parts []string
			out, err := node.Invoke(runtime.WithMessageEmitter(ctx, func(text, thought string) error {
				parts = append(parts, text+"|"+thought)
				if len(parts) == 3 {
					close(visible)
					if mode == "cancel" {
						cancel()
					} else if mode == "reader-error" {
						return io.ErrClosedPipe
					}
				}
				return nil
			}), nil, nil)
			select {
			case <-stopped:
			case <-time.After(2 * time.Second):
				t.Fatal("model reader was not closed")
			}
			want := "|plan,part|,part|"
			if mode == "tool" {
				want += ",done|"
			}
			if strings.Join(parts, ",") != want || ctx.Err() == context.DeadlineExceeded {
				t.Fatal("truncated, buffered or replayed model output", parts, err)
			}
			if mode == "tool" {
				if err != nil || rounds.Load() != 2 || childCalls.Load() != 1 || out["content"] != "partpartdone" || out["thinking"] != "plan" {
					t.Fatal(rounds.Load(), childCalls.Load(), out, err)
				}
				return
			}
			if rounds.Load() != 1 || childCalls.Load() != 0 {
				t.Fatal("unexpected tool dispatch or retry", rounds.Load(), childCalls.Load())
			}
			if mode == "answer" {
				if err != nil || out["content"] != "partpart" || out["thinking"] != "plan" {
					t.Fatal(out, err)
				}
			} else if (err == nil && out["_ERROR"] == nil) || out["content"] != nil || strings.Contains(fmt.Sprint(out), "private") {
				t.Fatal("partial failure surfaced as success", out, err)
			}
		})
	}
}
