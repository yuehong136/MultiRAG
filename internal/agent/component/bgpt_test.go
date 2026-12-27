package component

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/tool"
)

type bgptTestTool struct{ tool.InvokableTool }

func (bgptTestTool) InvokableRun(_ context.Context, args string, _ ...tool.Option) (string, error) {
	if args != `{"query":"sample"}` {
		return "", errors.New("unexpected model-visible arguments")
	}
	return `{"results":[{"title":"sample"}]}`, nil
}

func TestBGPTCanvasDispatch(t *testing.T) {
	node, err := New("BGPT", map[string]any{"top_n": 3})
	if err != nil {
		t.Fatal(err)
	}
	adapter := node.(*ToolBackedComponent)
	adapter.tool = &testToolInvoker{adapter.tool, bgptTestTool{}}
	stream, err := node.Stream(t.Context(), nil, map[string]any{"query": "sample", "api_key": "unused"})
	if err != nil {
		t.Fatal(err)
	}
	out := <-stream
	if len(out["json"].([]any)) != 1 || !strings.Contains(out["formalized_content"].(string), "Title: sample") {
		t.Fatal(out)
	}
}
