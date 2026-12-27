package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"

	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"
	"multirag/internal/agent/runtime"
)

// A saved graph embeds child Agents recursively in tools[].params.
// Bound construction before a malformed graph can recurse indefinitely.
const maxChildAgentDepth = 8

var (
	savedChildName  = regexp.MustCompile("^[a-zA-Z_][a-zA-Z0-9_-]{0,53}$")
	childSeparators = regexp.MustCompile("[^a-zA-Z0-9_-]+")
)

func isChildAgent(spec map[string]any) bool {
	component, _ := stringFrom(spec, "component_name")
	return strings.EqualFold(strings.TrimSpace(component), "Agent")
}

func childAlias(spec map[string]any, index int) string {
	explicit, _ := stringFrom(spec, "function_name")
	display, _ := stringFrom(spec, "name")
	name := strings.TrimSpace(explicit)
	if name == "" {
		name = strings.TrimSpace(display)
		// Existing parent histories reference these indexed display names.
		if saved := strings.ReplaceAll(name, " ", "_"); savedChildName.MatchString(saved) {
			return fmt.Sprintf("%s_%d", saved, index)
		}
		if name == "" {
			name, _ = stringFrom(spec, "id")
		}
	}
	name = strings.Trim(childSeparators.ReplaceAllString(name, "_"), "_-")
	if name == "" {
		return "agent"
	}
	if name[0] >= '0' && name[0] <= '9' {
		name = "agent_" + name
	}
	return name[:min(64, len(name))]
}

func uniqueChildAlias(base string, used map[string]bool) string {
	alias := base
	for n := 2; used[alias]; n++ {
		suffix := fmt.Sprintf("_%d", n)
		alias = base[:min(64-len(suffix), len(base))] + suffix
	}
	return alias
}

type childAgent struct {
	name        string
	description string
	node        *AgentComponent
}

func agentFromDSL(params map[string]any, depth int) (*AgentComponent, error) {
	if depth > maxChildAgentDepth {
		return nil, errors.New("Agent nesting limit exceeded")
	}
	if err := validateTemperature(params); err != nil {
		return nil, err
	}
	if _, present := params["top_p"]; present {
		value, ok := floatFrom(params, "top_p")
		if !ok || value < 0 || value > 1 {
			return nil, &ParamError{Field: "top_p", Reason: "must be between 0 and 1"}
		}
	}
	if _, present := params["message_history_window_size"]; present {
		if value, ok := intFrom(params, "message_history_window_size"); !ok || value < 0 {
			return nil, &ParamError{Field: "message_history_window_size", Reason: "must be a non-negative integer"}
		}
	}
	p := mergeAgentParam(AgentParam{MessageHistoryWindowSize: defaultAgentMessageHistoryWindowSize}, params, false)
	if depth > 0 && (p.ModelID == "" || p.Driver != "" || p.APIKey != "" || p.BaseURL != "") {
		return nil, errors.New("child Agent requires a tenant model reference")
	}
	raw, _ := params["tools"].([]any)
	for i, entry := range raw {
		object, ok := entry.(map[string]any)
		if !ok || !isChildAgent(object) {
			continue
		}
		saved, ok := object["params"].(map[string]any)
		if !ok {
			return nil, errors.New("child Agent parameters are missing")
		}
		child, err := agentFromDSL(saved, depth+1)
		if err != nil {
			return nil, err
		}
		description, _ := stringFrom(object, "description")
		if strings.TrimSpace(description) == "" {
			description, _ = stringFrom(saved, "description")
		}
		if strings.TrimSpace(description) == "" {
			description = "This is an agent for a specific task."
		}
		p.children = append(p.children, &childAgent{name: childAlias(object, i), description: strings.TrimSpace(description), node: child})
	}
	return NewAgentComponent(p), nil
}

func (a *childAgent) Info(context.Context) (*schema.ToolInfo, error) {
	return &schema.ToolInfo{
		Name: a.name, Desc: a.description,
		ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"user_prompt": {Type: schema.String, Desc: "The task for this Agent.", Required: true},
			"reasoning":   {Type: schema.String, Desc: "Why this task was delegated.", Required: true},
			"context":     {Type: schema.String, Desc: "Facts the Agent needs for this task.", Required: true},
		}),
	}, nil
}

func (a *childAgent) InputForm() map[string]any { return a.node.GetInputForm() }

// The supervisor can supply an order, never a model, provider or tool list.
// Keep the caller's execution context, including cancellation and tenant scope.
func (a *childAgent) InvokableRun(ctx context.Context, raw string, _ ...tool.Option) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	var args map[string]any
	if json.Unmarshal([]byte(raw), &args) != nil {
		return "", errors.New("invalid child Agent order")
	}
	prompt, ok := args["user_prompt"].(string)
	if !ok || shouldFallbackToSysQuery(prompt) {
		return "", errors.New("invalid child Agent order")
	}
	for name, value := range args {
		if _, ok := value.(string); !ok {
			return "", errors.New("invalid child Agent order")
		}
		switch name {
		case "user_prompt", "reasoning", "context":
		default:
			return "", errors.New("unexpected child Agent argument")
		}
	}
	order := formatAgentRuntimePrompt(args, prompt)
	output, err := a.node.invoke(ctx, runtime.ComponentDB(ctx), nil, order)
	if err != nil || output["_ERROR"] != nil {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		return "", errors.New("child Agent request failed")
	}
	// A child's answer is model text, not the tool artifact envelope.
	answer, err := json.Marshal(map[string]any{"content": output["content"]})
	return string(answer), err
}
