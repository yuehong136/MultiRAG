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
)

// A saved graph embeds child Agents recursively in tools[].params.
// Bound construction before a malformed graph can recurse indefinitely.
const maxChildAgentDepth = 8

var childAgentName = regexp.MustCompile("^[a-zA-Z0-9_-]{1,54}$")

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
		if !ok || object["component_name"] != "Agent" {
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
		name, _ := stringFrom(object, "name")
		name = strings.ReplaceAll(strings.TrimSpace(name), " ", "_")
		if !childAgentName.MatchString(name) {
			name = "Agent"
		}
		description, _ := stringFrom(saved, "description")
		if description == "" {
			description = "Delegate a task to this Agent."
		}
		p.children = append(p.children, &childAgent{name: fmt.Sprintf("%s_%d", name, i), description: description, node: child})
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
	var args map[string]string
	if json.Unmarshal([]byte(raw), &args) != nil || shouldFallbackToSysQuery(args["user_prompt"]) {
		return "", errors.New("invalid child Agent order")
	}
	for name := range args {
		switch name {
		case "user_prompt", "reasoning", "context":
		default:
			return "", errors.New("unexpected child Agent argument")
		}
	}
	order := formatAgentRuntimePrompt(map[string]any{"reasoning": args["reasoning"], "context": args["context"]}, args["user_prompt"])
	output, err := a.node.invoke(ctx, nil, order)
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
