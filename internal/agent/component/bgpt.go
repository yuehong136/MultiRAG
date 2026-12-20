package component

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"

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
func (c *bgptComponent) Inputs() map[string]string {
	return map[string]string{
		"query":     "Scientific search query.",
		"days_back": "Optional recency filter in days.",
		"top_n":     "Maximum number of results.",
	}
}

func (c *bgptComponent) GetInputForm() map[string]any {
	return map[string]any{
		"query": map[string]any{
			"name": "Query",
			"type": "line",
		},
	}
}

func (c *bgptComponent) Outputs() map[string]string {
	return map[string]string{
		"formalized_content": "Rendered scientific paper evidence for downstream LLM prompts.",
		"json":               "Raw BGPT result list.",
	}
}

func (c *bgptComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	query := strings.TrimSpace(stringParam(inputs["query"]))
	if query == "" {
		return map[string]any{"formalized_content": "", "json": []any{}}, nil
	}
	args := map[string]any{
		"query": query,
	}
	if daysBack := toIntParam(inputs["days_back"]); daysBack > 0 {
		args["days_back"] = daysBack
	}
	if topN := toIntParam(inputs["top_n"]); topN > 0 {
		args["num_results"] = topN
	}

	argsJSON, err := json.Marshal(args)
	if err != nil {
		return nil, err
	}
	invoker := c.inner
	if key := strings.TrimSpace(stringParam(inputs["api_key"])); key != "" {
		if bgpt, ok := invoker.(*agenttool.BGPTTool); ok {
			invoker = bgpt.WithAPIKey(key)
		}
	}
	payload, err := invoker.InvokableRun(ctx, string(argsJSON))
	if err != nil {
		return nil, fmt.Errorf("BGPT: %w", err)
	}
	env, err := parseToolEnvelope(payload)
	if err != nil {
		return nil, err
	}
	results, ok := env["results"].([]any)
	if !ok {
		return nil, fmt.Errorf("BGPT: missing results list")
	}
	return map[string]any{"json": results, "formalized_content": renderBGPTResults(results)}, nil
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
func stringParam(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func renderBGPTResults(results []any) string {
	if len(results) == 0 {
		return ""
	}
	blocks := make([]string, 0, len(results))
	for _, item := range results {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		bgptField := func(key string) string {
			v, ok := m[key]
			if !ok || v == nil {
				return "-"
			}
			switch vv := v.(type) {
			case string:
				if text := strings.TrimSpace(vv); text != "" {
					return text
				}
			default:
				if text := strings.TrimSpace(fmt.Sprintf("%v", vv)); text != "" {
					return text
				}
			}
			return "-"
		}
		lines := []string{
			fmt.Sprintf("Title: %s", bgptField("title")),
			fmt.Sprintf("Authors: %s", bgptField("authors")),
			fmt.Sprintf("Journal: %s", bgptField("journal")),
			fmt.Sprintf("Year: %s", bgptField("year")),
			fmt.Sprintf("DOI: %s", bgptField("doi")),
			fmt.Sprintf("Abstract: %s", bgptField("abstract")),
			fmt.Sprintf("Methods: %s", bgptField("methods")),
			fmt.Sprintf("Sample size / population: %s", bgptField("sample_size")),
			fmt.Sprintf("Results: %s", bgptField("results")),
			fmt.Sprintf("Limitations: %s", bgptField("limitations")),
			fmt.Sprintf("Conflicts of interest: %s", bgptField("conflict_of_interest")),
			fmt.Sprintf("Data availability: %s", bgptField("data_availability")),
			fmt.Sprintf("Blind spots: %s", bgptField("blind_spots")),
			fmt.Sprintf("How to falsify: %s", bgptField("falsify")),
		}
		blocks = append(blocks, strings.Join(lines, "\n"))
	}
	return strings.Join(blocks, "\n\n")
}
