package component

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/compose"
	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

func TestAgentRecordsActualToolCalls(t *testing.T) {
	old := agenttool.GetSandboxClient()
	t.Cleanup(func() { agenttool.SetSandboxClient(old) })
	agenttool.SetSandboxClient(canvasSandboxFixture(func(context.Context, agenttool.SandboxRequest) (*agenttool.SandboxResponse, error) {
		return &agenttool.SandboxResponse{Stdout: "private tool output"}, nil
	}))
	ctx := WithModelResolver(t.Context(), func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) {
		return &artifactModel{}, nil
	})
	ctx = runtime.WithNodeID(ctx, "node")
	var calls []AgentToolInvocation
	ctx = WithInvocationRecorder(ctx, func(_ context.Context, id string, call AgentToolInvocation) {
		if id != "node" {
			t.Error("untrusted component ID")
		}
		calls = append(calls, call)
	})
	out, err := NewAgentComponent(AgentParam{ModelID: "42", UserPrompt: "plot", Tools: []string{"code_exec"}, MaxRounds: 3, Meta: AgentMeta{Name: "Plotter"}}).Invoke(ctx, nil, map[string]any{"__cpn_id__": "forged"})
	if err != nil || len(calls) != 1 {
		t.Fatalf("invocations: %v %v", calls, err)
	}
	got := calls[0]
	if got.Path != "Plotter" || got.ToolName != "execute_code" || !strings.Contains(string(got.Arguments), "def main") || !strings.Contains(got.Result, "private tool output") || got.Status != "success" || got.ElapsedTime < 0 || got.Timestamp == 0 {
		t.Fatalf("incomplete private call: %+v", got)
	}
	raw, _ := json.Marshal(out)
	if strings.Contains(string(raw), "private tool output") || strings.Contains(string(raw), "def main") {
		t.Fatal("invocations leaked to workflow")
	}
}

func TestAgentInvocationFailureAndCancellation(t *testing.T) {
	ctx := runtime.WithNodeID(t.Context(), "agent")
	var seen []AgentToolInvocation
	ctx = WithInvocationRecorder(ctx, func(_ context.Context, _ string, call AgentToolInvocation) { seen = append(seen, call) })
	sentinel := errors.New("private diagnostic")
	middleware := agentInvocationMiddleware(ctx, "")[0]
	endpoint := middleware.Invokable(func(ctx context.Context, _ *compose.ToolInput) (*compose.ToolOutput, error) {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return nil, sentinel
	})
	input := &compose.ToolInput{Name: "lookup", Arguments: "{"}
	_, err := endpoint(ctx, input)
	if !errors.Is(err, sentinel) || len(seen) != 1 || seen[0].Status != "failed" || len(seen[0].Arguments) > 0 || seen[0].Result != "" {
		t.Fatal("failed invocation must not publish invalid JSON or diagnostics")
	}
	ctx, cancel := context.WithCancel(ctx)
	cancel()
	if _, err = endpoint(ctx, input); !errors.Is(err, context.Canceled) || len(seen) != 1 {
		t.Fatal("cancelled invocation recorded")
	}
}
