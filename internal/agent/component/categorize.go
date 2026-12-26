// Package component implements registered Go Canvas nodes.
package component

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"multirag/internal/agent/runtime"
	"slices"
	"sort"
	"strings"

	"github.com/cloudwego/eino/schema"
)

// CategorizeComponent is an LLM classifier.
type CategorizeComponent struct {
	param CategorizeParam
}

// CategorizeParam captures the (resolved) DSL parameters for a Categorize node.
type CategorizeParam struct {
	ModelID                  string
	Items                    []string
	Categories               []string
	CategoryRoutes           map[string][]string
	CategoryDescriptions     map[string]string
	CategoryExamples         map[string][]string
	Query                    string
	MessageHistoryWindowSize int
	SysPrompt                string
	DefaultCategory          string
	Driver                   string
	APIKey                   string
	BaseURL                  string
}

// CategorizeOutput mirrors the outputs map (per plan §2.11.3 row 6):
//
//	"category" string             — chosen category name (or default if
//	                                model returned something not in list)
//	"scores"   map[string]float64
//	"_next"    []string           — reserved for Phase 5 eino MultiBranch
type CategorizeOutput struct {
	Category string
	Scores   map[string]float64
	Next     []string
}

// NewCategorizeComponent builds a CategorizeComponent from raw params.
func NewCategorizeComponent(p CategorizeParam) *CategorizeComponent {
	return &CategorizeComponent{param: p}
}

// Name returns the registered component name.
func (c *CategorizeComponent) Name() string { return "Categorize" }

// Invoke calls the chat model, parses the response for a category, and
// returns the chosen category (or the default if the model returned
// something outside the configured set).
func (c *CategorizeComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	p := c.param
	// A predecessor supplies values, not a replacement model or routing table.
	if _, forwarded := inputs["__cpn_id__"]; !forwarded {
		p = mergeCategorizeParam(p, inputs)
	}
	if p.Driver != "" || p.APIKey != "" || p.BaseURL != "" {
		return nil, fmt.Errorf("DSL provider credentials and endpoints are not accepted")
	}
	if strings.TrimSpace(p.ModelID) == "" {
		return nil, &ParamError{Field: "model_id", Reason: "required"}
	}
	if len(p.Categories) == 0 {
		return nil, &ParamError{Field: "categories", Reason: "at least one category is required"}
	}
	if p.MessageHistoryWindowSize < 0 {
		return nil, &ParamError{Field: "message_history_window_size", Reason: "must be a non-negative integer"}
	}
	for _, name := range p.Categories {
		if strings.TrimSpace(name) == "" {
			return nil, &ParamError{Field: "categories", Reason: "category name is required"}
		}
	}
	if p.DefaultCategory != "" && !slices.Contains(p.Categories, p.DefaultCategory) {
		return nil, &ParamError{Field: "default_category", Reason: "must be a configured category"}
	}
	if p.DefaultCategory == "" {
		// Fall back to the first category so the run never fails purely
		// because the user omitted the default.
		p.DefaultCategory = p.Categories[0]
	}

	inv := chatInvokerFor(ctx)
	sysPrompt := p.SysPrompt
	if sysPrompt == "" {
		sysPrompt = buildCategorizeSystemPrompt(p)
	}
	query, err := resolveCategorizeQuery(ctx, p.Query, inputs)
	if err != nil {
		return nil, err
	}
	userPrompt := buildCategorizePrompt(categorizeHistory(ctx, p.MessageHistoryWindowSize, query))
	msgs := []schema.Message{
		{Role: schema.System, Content: sysPrompt},
		{Role: schema.User, Content: userPrompt},
	}
	resp, err := inv.Invoke(ctx, ChatInvokeRequest{
		Driver:    p.Driver,
		ModelName: p.ModelID,
		APIKey:    p.APIKey,
		BaseURL:   p.BaseURL,
		Messages:  msgs,
	})
	if err != nil {
		return nil, fmt.Errorf("component: Categorize.Invoke: %w", err)
	}

	if resp == nil {
		return nil, fmt.Errorf("component: Categorize: model returned no response")
	}
	chosen, score := pickCategory(resp.Content, p.Categories, p.DefaultCategory)
	out := map[string]any{"category": chosen, "category_name": chosen, "scores": score}
	if next := p.CategoryRoutes[chosen]; len(next) != 0 {
		out["_next"] = slices.Clone(next)
	}
	return out, nil
}

// Stream mirrors Invoke as a single chunk.
func (c *CategorizeComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	out := make(chan map[string]any, 1)
	go func() {
		defer close(out)
		result, err := c.Invoke(ctx, inputs)
		if err != nil {
			out <- map[string]any{"error": err.Error()}
			return
		}
		out <- result
	}()
	return out, nil
}

// Inputs returns parameter metadata for tooling.
func (c *CategorizeComponent) Inputs() map[string]string {
	return map[string]string{
		"model_id":                    "Provider-side model identifier",
		"query":                       "Variable reference to classify. Defaults to sys.query.",
		"items":                       "Optional list of items to classify (added to the prompt as context)",
		"categories":                  "List of allowed category names (response must match one)",
		"sys_prompt":                  "Optional system prompt; defaults to a strict classifier instruction",
		"default_category":            "Category returned if the model's answer is not in `categories` (defaults to categories[0])",
		"message_history_window_size": "Maximum messages in the classification prompt. Zero keeps only the current query.",
		"category_description":        "Descriptions, examples and downstream component IDs by category",
	}
}

func (c *CategorizeComponent) GetInputForm() map[string]any {
	return map[string]any{
		"query": map[string]any{
			"type": "line",
			"name": "Query",
		},
	}
}

// Outputs returns output metadata.
func (c *CategorizeComponent) Outputs() map[string]string {
	return map[string]string{
		"category":      "Chosen category name (one of the configured list, or the default)",
		"category_name": "Selected category",
		"_next":         "Selected downstream component IDs",
		"scores":        "Score map (1.0 for the chosen category, 0.0 for the rest)",
	}
}

func buildCategorizeSystemPrompt(p CategorizeParam) string {
	cats := append([]string(nil), p.Categories...)
	sort.Strings(cats)
	var b strings.Builder
	b.WriteString("You are an advanced classification system that categorizes user questions into specific types. Analyze the input question and classify it into ONE of the following categories:\n")
	for _, c := range cats {
		b.WriteString("- ")
		b.WriteString(c)
		b.WriteString("\n")
	}

	if len(p.CategoryDescriptions) > 0 {
		b.WriteString("\nHere's description of each category:\n")
		for _, c := range cats {
			desc := strings.TrimSpace(p.CategoryDescriptions[c])
			if desc == "" {
				continue
			}
			b.WriteString("\n------\nCategory: ")
			b.WriteString(c)
			b.WriteString("\nDescription: ")
			b.WriteString(desc)
			b.WriteString("\n")
		}
	}

	b.WriteString("\n---- Instructions ----\n")
	b.WriteString("- Consider both explicit mentions and implied context\n")
	b.WriteString("- Prioritize the most specific applicable category\n")
	b.WriteString("- Return only the category name without explanations\n")
	if slices.Contains(cats, "Other") {
		b.WriteString("- Use \"Other\" only when no other category fits\n")
	}

	examples := categorizeExamples(p, cats)
	if len(examples) > 0 {
		b.WriteString("\n---- Examples ----\n")
		for _, line := range examples {
			b.WriteString(line)
			b.WriteString("\n")
		}
	}
	return b.String()
}

func categorizeExamples(p CategorizeParam, cats []string) []string {
	var lines []string
	for _, c := range cats {
		for _, example := range p.CategoryExamples[c] {
			example = strings.TrimSpace(strings.ReplaceAll(example, "\n", "    "))
			if example == "" {
				continue
			}
			lines = append(lines, fmt.Sprintf("USER: %q -> %s", example, c))
		}
	}
	for _, it := range p.Items {
		it = strings.TrimSpace(strings.ReplaceAll(it, "\n", "    "))
		if it == "" {
			continue
		}
		lines = append(lines, fmt.Sprintf("USER: %q", it))
	}
	return lines
}

type categorizeHistoryMessage struct {
	Role    string
	Content string
}

func categorizeHistory(ctx context.Context, window int, query string) []categorizeHistoryMessage {
	var messages []categorizeHistoryMessage
	if window > 1 {
		if state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx); err == nil && state != nil {
			history := state.HistorySnapshot()
			// During normal execution the current user turn has already been
			// appended. Debug invocations can end on the last assistant turn.
			if n := len(history); n > 0 && history[n-1]["role"] == "user" {
				history = history[:n-1]
			}
			for _, entry := range history[max(0, len(history)-(window-1)):] {
				role, _ := entry["role"].(string)
				content, _ := entry["content"].(string)
				if (role == "user" || role == "assistant") && content != "" {
					messages = append(messages, categorizeHistoryMessage{Role: role, Content: content})
				}
			}
		}
	}
	return append(messages, categorizeHistoryMessage{Role: "user", Content: query})
}

func buildCategorizePrompt(history []categorizeHistoryMessage) string {
	parts := make([]string, 0, len(history))
	for _, msg := range history {
		role := strings.ToUpper(strings.TrimSpace(msg.Role))
		if role == "" {
			role = "USER"
		}
		content := strings.NewReplacer("\r\n", "", "\n", "", "\r", "").Replace(msg.Content)
		parts = append(parts, fmt.Sprintf("%s: %q", role, content))
	}
	return fmt.Sprintf("\n---- Real Data ----\n%s ->\n", strings.Join(parts, " | "))
}

func resolveCategorizeQuery(ctx context.Context, ref string, inputs map[string]any) (string, error) {
	ref = strings.TrimSpace(ref)
	if ref == "" {
		ref = "sys.query"
	}
	if value, ok := inputs[ref]; ok && value != nil {
		return fmt.Sprint(value), nil
	}
	if _, forwarded := inputs["__cpn_id__"]; !forwarded || ref == "sys.query" {
		if value, ok := inputs["query"]; ok && value != nil {
			return fmt.Sprint(value), nil
		}
	}
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err == nil && state != nil {
		value, err := state.GetVar(ref)
		if err != nil {
			return "", fmt.Errorf("component: Categorize: query: %w", err)
		}
		if value != nil {
			return fmt.Sprint(value), nil
		}
	}
	return "", nil
}

// pickCategory extracts a category from the model's response. Strategy:
//  1. exact match (case-sensitive)
//  2. case-insensitive match
//  3. fall back to default
//
// Substring matching is intentionally avoided — it makes the picker too
// eager ("I have no idea" would match a category named "a"). If the model
// can't produce one of the categories verbatim, the default is used.
//
// Scores are 1.0 for the chosen category, 0.0 for the rest.
func pickCategory(response string, categories []string, def string) (string, map[string]float64) {
	scores := make(map[string]float64, len(categories))
	for _, c := range categories {
		scores[c] = 0
	}
	resp := strings.TrimSpace(response)
	if strings.HasPrefix(resp, "{") {
		var result struct {
			CategoryName string `json:"category_name"`
			Category     string `json:"category"`
		}
		if json.Unmarshal([]byte(resp), &result) == nil {
			resp = result.CategoryName
			if resp == "" {
				resp = result.Category
			}
		}
	}
	resp = strings.Trim(resp, "\"'`\n\r\t ")
	resp = strings.TrimPrefix(resp, "category:")
	resp = strings.TrimPrefix(resp, "Category:")
	resp = strings.TrimSpace(resp)

	for _, c := range categories {
		if resp == c {
			scores[c] = 1
			return c, scores
		}
	}
	lower := strings.ToLower(resp)
	for _, c := range categories {
		if strings.ToLower(c) == lower {
			scores[c] = 1
			return c, scores
		}
	}
	scores[def] = 1
	return def, scores
}

// mergeCategorizeParam accepts the saved Web category_description map and
// the direct component API's explicit categories and item records.
func mergeCategorizeParam(base CategorizeParam, inputs map[string]any) CategorizeParam {
	p := base
	p.Categories = slices.Clone(p.Categories)
	p.CategoryRoutes = maps.Clone(p.CategoryRoutes)
	if v, ok := stringFrom(inputs, "model_id"); ok {
		p.ModelID = v
	} else if v, ok := stringFrom(inputs, "llm_id"); ok {
		p.ModelID = v
	}
	if _, provided := inputs["message_history_window_size"]; provided {
		value, ok := intFrom(inputs, "message_history_window_size")
		if !ok {
			value = -1
		}
		p.MessageHistoryWindowSize = value
	}
	if v, ok := sliceFrom(inputs, "items"); ok {
		p.Items = v
	}
	if v, ok := sliceFrom(inputs, "categories"); ok {
		p.Categories = slices.Clone(v)
	}
	if raw, ok := inputs["category_description"].(map[string]any); ok {
		inferNames := len(p.Categories) == 0
		p.CategoryDescriptions = maps.Clone(p.CategoryDescriptions)
		p.CategoryExamples = maps.Clone(p.CategoryExamples)
		for name, value := range raw {
			if inferNames {
				p.Categories = append(p.Categories, name)
			}
			p.addCategory(name, value)
		}
		if inferNames {
			sort.Strings(p.Categories)
		}
	}
	if raw, ok := inputs["items"].([]any); ok {
		p.CategoryDescriptions = maps.Clone(p.CategoryDescriptions)
		p.CategoryExamples = maps.Clone(p.CategoryExamples)
		for _, value := range raw {
			entry, _ := value.(map[string]any)
			name, _ := entry["name"].(string)
			if name == "" {
				continue
			}
			if !slices.Contains(p.Categories, name) {
				p.Categories = append(p.Categories, name)
			}
			p.addCategory(name, entry)
		}
	}
	if v, ok := stringFrom(inputs, "sys_prompt"); ok {
		p.SysPrompt = v
	} else if v, ok := stringFrom(inputs, "system_prompt"); ok {
		p.SysPrompt = v
	}
	if v, ok := stringFrom(inputs, "default_category"); ok {
		p.DefaultCategory = v
	}
	if v, ok := stringFrom(inputs, "driver"); ok {
		p.Driver = v
	}
	if v, ok := stringFrom(inputs, "api_key"); ok {
		p.APIKey = v
	}
	if v, ok := stringFrom(inputs, "base_url"); ok {
		p.BaseURL = v
	}
	return p
}

func (p *CategorizeParam) addCategory(name string, value any) {
	description, _ := value.(string)
	if entry, ok := value.(map[string]any); ok {
		description, _ = entry["description"].(string)
		if examples, ok := sliceFrom(entry, "examples"); ok {
			if p.CategoryExamples == nil {
				p.CategoryExamples = make(map[string][]string)
			}
			p.CategoryExamples[name] = examples
		}
		if routes := switchGroupTargets(entry); len(routes) > 0 {
			if p.CategoryRoutes == nil {
				p.CategoryRoutes = make(map[string][]string)
			}
			p.CategoryRoutes[name] = routes
		}
	}
	if description != "" {
		if p.CategoryDescriptions == nil {
			p.CategoryDescriptions = make(map[string]string)
		}
		p.CategoryDescriptions[name] = description
	}
}

// init registers CategorizeComponent with the orchestrator-owned registry.
func init() {
	Register("Categorize", func(params map[string]any) (Component, error) {
		p := mergeCategorizeParam(CategorizeParam{MessageHistoryWindowSize: 1}, params)
		p.Query, _ = stringFrom(params, "query")
		return NewCategorizeComponent(p), nil
	})
}
