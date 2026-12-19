package component

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"

	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

type keenableSearchComponent struct {
	tool              *agenttool.KeenableTool
	query, site, mode string
	topN              int
}

func init() { Register("KeenableSearch", newKeenableSearchComponent) }

func newKeenableSearchComponent(params map[string]any) (Component, error) {
	key, _ := params["api_key"].(string)
	if use, ok := params["use_server_key"].(bool); ok && use {
		key = strings.TrimSpace(os.Getenv("KEENABLE_API_KEY"))
		if key == "" {
			return nil, errors.New("Keenable server API key is not configured")
		}
	} else if _, present := params["use_server_key"]; present && !ok {
		return nil, errors.New("invalid Keenable credential setting")
	}
	node := &keenableSearchComponent{tool: agenttool.NewKeenableToolWithAPIKey(nil, key), topN: 10}
	node.query, _ = params["query"].(string)
	node.site, _ = params["site"].(string)
	node.mode, _ = params["mode"].(string)
	if raw, ok := params["top_n"]; ok {
		node.topN = toIntParam(raw)
		if node.topN <= 0 {
			return nil, errors.New("Keenable top_n must be positive")
		}
	}
	return node, nil
}

func (c *keenableSearchComponent) Name() string { return "KeenableSearch" }
func (c *keenableSearchComponent) Inputs() map[string]string {
	return map[string]string{"query": "Search query.", "site": "Optional domain."}
}
func (c *keenableSearchComponent) Outputs() map[string]string {
	return map[string]string{"formalized_content": "Search results with source URLs.", "json": "Search result records."}
}

func (c *keenableSearchComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	query, _ := inputs["query"].(string)
	site := c.site
	if site == "" {
		site, _ = inputs["site"].(string)
	}
	if query == "" {
		query = c.query
		if runtime.VarRefPattern.MatchString(query) {
			state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
			if err != nil || state == nil {
				return nil, errors.New("Keenable query requires canvas state")
			}
			if query, err = runtime.ResolveTemplate(query, state); err != nil {
				return nil, err
			}
		}
	}
	// Only node configuration can select credentials or override result limits.
	args, err := json.Marshal(map[string]any{"query": query, "site": site, "mode": c.mode, "top_n": c.topN})
	if err != nil {
		return nil, err
	}
	raw, err := c.tool.InvokableRun(ctx, string(args))
	if err != nil {
		return nil, err
	}
	out, err := parseToolEnvelope(raw)
	if err != nil {
		return nil, err
	}
	rows, _ := out["results"].([]any)
	rendered := make([]string, 0, len(rows))
	for _, item := range rows {
		row, _ := item.(map[string]any)
		title, _ := row["title"].(string)
		link, _ := row["url"].(string)
		content, _ := row["snippet"].(string)
		if content == "" {
			content, _ = row["description"].(string)
		}
		rendered = append(rendered, strings.TrimSpace(title+"\n"+link+"\n"+strings.Join(strings.Fields(content), " ")))
	}
	return map[string]any{"json": rows, "formalized_content": strings.Join(rendered, "\n\n")}, nil
}

func (c *keenableSearchComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := c.Invoke(ctx, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}
