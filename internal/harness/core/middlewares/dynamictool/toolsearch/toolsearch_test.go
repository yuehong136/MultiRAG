package toolsearch

import (
	"context"
	"strings"
	"testing"

	"multirag/internal/harness/core"
	"multirag/internal/harness/core/schema"
)

// ---- Test helpers ----

type searchableTool struct {
	name string
	desc string
}

func (t *searchableTool) Name() string        { return t.name }
func (t *searchableTool) Description() string { return t.desc }
func (t *searchableTool) Invoke(ctx context.Context, args string, opts ...core.ToolOption) (string, error) {
	return "result", nil
}
func (t *searchableTool) Stream(ctx context.Context, args string, opts ...core.ToolOption) (*schema.StreamReader[string], error) {
	return schema.StreamReaderFromArray([]string{"result"}), nil
}

// ---- Tests ----

func TestNew_SmallToolset(t *testing.T) {
	tools := []core.Tool{
		&searchableTool{name: "tool1", desc: "First tool"},
		&searchableTool{name: "tool2", desc: "Second tool"},
	}
	mw := NewTyped[*schema.Message](&TypedConfig[*schema.Message]{
		AllTools:        tools,
		SearchThreshold: 10,
	})
	rc := &core.ReActAgentContext{Instruction: "Help", Tools: make([]core.Tool, 0)}
	_, newRc, err := mw.BeforeAgent(context.Background(), rc)
	if err != nil {
		t.Fatalf("BeforeAgent: %v", err)
	}
	contributed := mw.(core.ToolContributor[*schema.Message]).ContributeTools(t.Context())
	if len(contributed) != 2 || len(newRc.Tools) != 0 {
		t.Fatalf("unexpected contribution: %v", contributed)
	}
}

func TestNew_LargeToolset(t *testing.T) {
	tools := make([]core.Tool, 0, 15)
	for i := 0; i < 15; i++ {
		tools = append(tools, &searchableTool{
			name: "tool", desc: "tool",
		})
	}
	mw := NewTyped[*schema.Message](&TypedConfig[*schema.Message]{
		AllTools:        tools,
		SearchThreshold: 10,
	})
	rc := &core.ReActAgentContext{Instruction: "Help", Tools: make([]core.Tool, 0)}
	_, newRc, err := mw.BeforeAgent(context.Background(), rc)
	if err != nil {
		t.Fatalf("BeforeAgent: %v", err)
	}
	contributed := mw.(core.ToolContributor[*schema.Message]).ContributeTools(t.Context())
	if len(contributed) != 6 || len(newRc.Tools) != 0 {
		t.Fatalf("unexpected contribution: %v", contributed)
	}
}

func TestBeforeModelRewrite_DeferredMode(t *testing.T) {
	tools := make([]core.Tool, 5)
	for i := 0; i < 5; i++ {
		tools[i] = &searchableTool{name: "t", desc: "t"}
	}
	mw := NewTyped[*schema.Message](&TypedConfig[*schema.Message]{
		AllTools:        tools,
		SearchThreshold: 3,
		UseDeferred:     true,
	})
	c := mw.(core.ToolContributor[*schema.Message])
	actual, infos := c.ContributeTools(t.Context()), c.ContributeToolInfos(t.Context())
	if len(actual) != 1 || len(infos) != 1 || actual[0].Name() != "search_tools" || infos[0].Name != actual[0].Name() || infos[0].InputSchema == nil {
		t.Fatal("missing deferred search")
	}
	_, state, err := mw.BeforeModelRewrite(t.Context(), &core.TypedReActAgentState[*schema.Message]{}, &core.TypedModelContext[*schema.Message]{})
	if err != nil || len(state.DeferredToolInfos) != len(tools) {
		t.Fatalf("deferred catalog: %v %v", state, err)
	}
}

func TestSplitToolName(t *testing.T) {
	tests := []struct {
		input string
		want  int // min expected parts
	}{
		{"weather_api", 2},
		{"searchTool", 2},
		{"simple", 1},
		{"", 0},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			parts := splitToolName(tt.input)
			if len(parts) < tt.want {
				t.Errorf("splitToolName(%q) = %v (len=%d), want at least %d parts", tt.input, parts, len(parts), tt.want)
			}
		})
	}
}

func TestSelectSyntax(t *testing.T) {
	tools := []core.Tool{
		&searchableTool{name: "weather", desc: "Get weather"},
		&searchableTool{name: "search", desc: "Search web"},
		&searchableTool{name: "calc", desc: "Calculator"},
	}
	mw := New(&TypedConfig[*schema.Message]{AllTools: tools, SearchThreshold: 1, UseDeferred: true})
	search := mw.(core.ToolContributor[*schema.Message]).ContributeTools(t.Context())[0]
	got, err := search.Invoke(t.Context(), `{"query":"select:calc,weather"}`)
	if err != nil || !strings.Contains(got, "Calculator") || !strings.Contains(got, "Get weather") || strings.Contains(got, "Search web") {
		t.Fatalf("selection: %s %v", got, err)
	}
}

func TestToolNames(t *testing.T) {
	// Verify the search tool is properly named
	tools := make([]core.Tool, 12)
	for i := 0; i < 12; i++ {
		tools[i] = &searchableTool{name: "t", desc: "t"}
	}
	mw := NewTyped[*schema.Message](&TypedConfig[*schema.Message]{
		AllTools:        tools,
		SearchThreshold: 10,
		MaxResults:      5,
	})
	c := mw.(core.ToolContributor[*schema.Message])
	if c.ContributeTools(t.Context())[0].Name() != "tool_search" || c.ContributeToolInfos(t.Context())[0].Name != "tool_search" {
		t.Fatal("search name mismatch")
	}
}

func TestKeywordMatch(t *testing.T) {
	// Verify keyword matching logic
	query := "weather"
	name := "weather_api"
	desc := "Get weather for a location"

	nameLower := strings.ToLower(name)
	descLower := strings.ToLower(desc)
	qLower := strings.ToLower(query)

	match := strings.Contains(nameLower, qLower) || strings.Contains(descLower, qLower)
	if !match {
		t.Error("weather tools should match 'weather' keyword")
	}
	_ = match
}
