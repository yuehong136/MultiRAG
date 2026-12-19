package component

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/cloudwego/eino/components/tool"
	agenttool "multirag/internal/agent/tool"
)

type bgptComponent struct{ inner tool.InvokableTool }

func init() {
	Register("BGPT", func(params map[string]any) (Component, error) {
		config := map[string]any{}
		for _, key := range []string{"api_key", "top_n", "days_back"} {
			if value, ok := params[key]; ok {
				config[key] = value
			}
		}
		instance, err := agenttool.BuildByName("bgpt", config)
		if err != nil {
			return nil, err
		}
		invoker, ok := instance.(tool.InvokableTool)
		if !ok {
			return nil, fmt.Errorf("BGPT tool unavailable")
		}
		return &bgptComponent{inner: invoker}, nil
	})
}

func (*bgptComponent) Name() string { return "BGPT" }
func (*bgptComponent) Inputs() map[string]string {
	return map[string]string{"query": "Paper search query."}
}
func (*bgptComponent) Outputs() map[string]string {
	return map[string]string{"json": "Papers.", "formalized_content": "Structured paper summaries."}
}
func (c *bgptComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	args, err := json.Marshal(map[string]any{"query": inputs["query"]})
	if err != nil {
		return nil, err
	}
	payload, err := c.inner.InvokableRun(ctx, string(args))
	if err != nil {
		return nil, err
	}
	env, err := parseToolEnvelope(payload)
	if err != nil {
		return nil, err
	}
	return map[string]any{"json": env["results"], "formalized_content": payload}, nil
}
func (c *bgptComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	result, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	out := make(chan map[string]any, 1)
	out <- result
	close(out)
	return out, nil
}
