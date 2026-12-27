package component

import (
	"context"
	"reflect"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
	agenttool "multirag/internal/agent/tool"
)

type artifactModel struct{ fakeToolCallingChatModel }

func (m *artifactModel) WithTools([]*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	return m, nil
}
func (m *artifactModel) Generate(_ context.Context, in []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	if in[len(in)-1].Role == schema.Tool {
		return schema.AssistantMessage("done", nil), nil
	}
	return schema.AssistantMessage("", []schema.ToolCall{{ID: "one", Type: "function", Function: schema.FunctionCall{Name: "execute_code", Arguments: `{"language":"python","code":"def main(): return 1"}`}}}), nil
}

func TestAgentReActToolArtifacts(t *testing.T) {
	old := agenttool.GetSandboxClient()
	t.Cleanup(func() { agenttool.SetSandboxClient(old) })
	agenttool.SetSandboxClient(canvasSandboxFixture(func(_ context.Context, req agenttool.SandboxRequest) (*agenttool.SandboxResponse, error) {
		return &agenttool.SandboxResponse{Stdout: "1", Metadata: map[string]any{"artifacts": []map[string]any{
			{"name": "chart.png", "url": "/artifact/chart.png?run=1", "content_b64": "private"},
			{"name": "duplicate", "url": "/artifact/chart.png?run=1"},
			{"name": "report", "url": "/artifact/report"},
			{"url": "/artifact/missing"},
			{"name": "external", "url": "//other.invalid/path"},
		}}}, nil
	}))
	ctx := WithModelResolver(t.Context(), func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) {
		return &artifactModel{}, nil
	})
	a := NewAgentComponent(AgentParam{ModelID: "42", UserPrompt: "plot", Tools: []string{"code_exec"}, MaxRounds: 4})
	out, err := a.Invoke(ctx, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	files := out["artifacts"].([]map[string]any)
	if len(files) != 2 || files[0]["content_b64"] != nil || out["content"] != "done\n\n![chart.png](/artifact/chart.png?run=1)\n\n[Download report](/artifact/report)" {
		t.Fatal(out)
	}
	stream, err := a.Stream(ctx, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if frame := <-stream; !reflect.DeepEqual(frame, out) {
		t.Fatalf("stream did not preserve generated artifacts: %v", frame)
	}
	if _, ok := <-stream; ok {
		t.Fatal("unexpected extra frame")
	}
	if got := artifactMarkdown(files, out["content"].(string)); got != "" {
		t.Fatal(got)
	}
}

func TestAgentArtifactTextParts(t *testing.T) {
	msg := &schema.Message{Role: schema.Tool, UserInputMultiContent: []schema.MessageInputPart{{Type: schema.ChatMessagePartTypeText, Text: `{"_ARTIFACTS":[false,{},{"name":"test","url":"javascript:bad"},{"name":"test","url":"/file","mime_type":"image/png"}]}`}}}
	files := toolArtifacts(msg)
	if len(files) != 1 || artifactMarkdown(files, "") != "\n\n![test](/file)" {
		t.Fatal(files)
	}
}
