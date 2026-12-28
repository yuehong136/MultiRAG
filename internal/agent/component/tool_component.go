//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package component

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

// ToolBackedComponent is the single Canvas adapter for tools that implement
// agenttool.ToolComponent.
type ToolBackedComponent struct {
	name   string
	tool   agenttool.ToolComponent
	spec   agenttool.ComponentSpec
	params map[string]any
}

func newToolComponentFactory(componentName, toolName string) Factory {
	return func(params map[string]any) (Component, error) {
		config := make(map[string]any, len(params))
		maps.Copy(config, params)
		// The variable picker saves query references in the node alongside
		// connection options. Resolve those per invocation, never at registration.
		delete(config, "query")
		switch componentName {
		case "ExeSQL":
			config = translateExeSQLParamsToToolShape(config)
		case "Email":
			if config["smtp_port"] == nil {
				config["smtp_port"] = 465
			}
		case "KeenableSearch":
			if config["api_key"] == "" {
				delete(config, "api_key")
			}
		}
		var tool agenttool.ToolComponent
		if componentName == "WenCai" {
			// Existing nodes remain inspectable without advertising a working
			// provider to the model. Non-empty queries return an explicit error.
			options := make(map[string]any)
			for _, k := range []string{"top_n", "query_type"} {
				if v, ok := config[k]; ok {
					options[k] = v
				}
			}
			w, err := agenttool.NewWencaiNodeTool(options)
			if err != nil {
				return nil, err
			}
			tool = w
		} else {
			base, err := agenttool.BuildByName(toolName, config)
			if err != nil {
				return nil, fmt.Errorf("canvas: %s: %w", componentName, err)
			}
			var ok bool
			tool, ok = base.(agenttool.ToolComponent)
			if !ok {
				return nil, fmt.Errorf("%s: tool %q does not implement ToolComponent", componentName, toolName)
			}
		}
		return newToolBackedComponent(componentName, tool, params), nil
	}
}

func newToolBackedComponent(name string, tool agenttool.ToolComponent, params map[string]any) *ToolBackedComponent {
	spec := tool.ComponentSpec()
	saved := make(map[string]any)
	for k := range spec.Inputs {
		if v, ok := params[k]; ok && k != "api_key" {
			saved[k] = v
		}
	}
	switch name {
	case "QueritSearch":
		if _, ok := saved["query"]; !ok {
			saved["query"] = "{sys.query}"
		}
	case "BGPT":
		// The configured tool already owns the recency and result defaults.
		delete(saved, "top_n")
		delete(saved, "days_back")
	case "KeenableSearch":
		for _, k := range []string{"mode", "top_n"} {
			if value, ok := params[k]; ok {
				saved[k] = value
			}
		}
	case "ExeSQL":
		if strings.TrimSpace(stringParam(saved["sql"])) == "" {
			saved["sql"] = "{sys.query}"
		}
	case "Google":
		if _, ok := saved["q"]; !ok {
			saved["q"] = params["query"]
		}
	}
	return &ToolBackedComponent{name: name, tool: tool, spec: spec, params: saved}
}

func (c *ToolBackedComponent) Name() string                 { return c.name }
func (c *ToolBackedComponent) Inputs() map[string]string    { return maps.Clone(c.spec.Inputs) }
func (c *ToolBackedComponent) Outputs() map[string]string   { return maps.Clone(c.spec.Outputs) }
func (c *ToolBackedComponent) GetInputForm() map[string]any { return c.tool.ComponentSpec().InputForm }

func (c *ToolBackedComponent) arguments(ctx context.Context, inputs map[string]any) (map[string]any, error) {
	args := maps.Clone(c.params)
	if args == nil {
		args = make(map[string]any)
	}
	_, forwarded := inputs["__cpn_id__"]
	state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	for k := range c.spec.Inputs {
		if k == "api_key" {
			continue
		}
		v, supplied := inputs[k]
		if c.name == "Google" && k == "q" && !supplied {
			v, supplied = inputs["query"]
		}
		if c.name == "Email" && forwarded || k == "site" && strings.TrimSpace(stringParam(c.params[k])) != "" || k == "sql" && strings.TrimSpace(stringParam(v)) == "" {
			supplied = false
		}
		if supplied {
			args[k] = v
		}
		if c.name == "Email" {
			args[k] = runtime.ResolveTemplateForDisplay(stringParam(args[k]), state)
			continue
		}
		text, ok := args[k].(string)
		if !ok {
			continue
		}
		switch k {
		case "query", "q", "stock_code", "site", "sql", "urls":
			if c.name != "SearXNG" {
				text = strings.TrimSpace(text)
			}
			if !supplied && k != "sql" {
				if candidate := "{" + text + "}"; runtime.VarRefPattern.FindString(candidate) == candidate {
					text = candidate
				}
			}
			if (!supplied || k == "sql" || c.name == "KeenableSearch") && runtime.VarRefPattern.MatchString(text) {
				if state == nil {
					return nil, fmt.Errorf("%s template requires canvas state", c.name)
				}
				resolved, err := runtime.ResolveTemplate(text, state)
				if err != nil {
					return nil, err
				}
				text = strings.TrimSpace(resolved)
			}
			args[k] = text
		}
	}
	// query is a runtime alias, never a second advertised parameter or a
	// reason to override an explicit stock code on the node.
	if c.name == "YahooFinance" && !forwarded && strings.TrimSpace(stringParam(args["stock_code"])) == "" {
		if query, ok := inputs["query"]; ok {
			args["query"] = query
		}
	}
	if c.name == "BGPT" {
		if limit := toIntParam(args["top_n"]); limit > 0 {
			args["num_results"] = limit
		}
		delete(args, "top_n")
		if toIntParam(args["days_back"]) <= 0 {
			delete(args, "days_back")
		}
	}
	return args, nil
}

func (c *ToolBackedComponent) Invoke(ctx context.Context, _ *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	args, err := c.arguments(ctx, inputs)
	if err != nil {
		if c.name == "ExeSQL" {
			return c.tool.BuildComponentOutputs(map[string]any{"_ERROR": err.Error()}), nil
		}
		return nil, err
	}
	for _, key := range []string{"query", "q"} {
		if _, hasQuery := c.spec.Inputs[key]; c.name != "QueritSearch" && hasQuery && strings.TrimSpace(stringParam(args[key])) == "" {
			return c.tool.BuildComponentOutputs(map[string]any{"results": []any{}}), nil
		}
	}
	// Direct debug calls may supply request-scoped credentials. Neither the
	// saved node nor the next invocation may inherit the override.
	invoker := c.tool
	if _, forwarded := inputs["__cpn_id__"]; !forwarded {
		if key := strings.TrimSpace(stringParam(inputs["api_key"])); key != "" {
			switch t := invoker.(type) {
			case *agenttool.BGPTTool:
				invoker = t.WithAPIKey(key)
			case *agenttool.TavilyTool:
				invoker = t.WithAPIKey(key)
			case *agenttool.TavilyExtractTool:
				invoker = t.WithAPIKey(key)
			}
		}
	}
	argsJSON, err := json.Marshal(args)
	if err != nil {
		return nil, fmt.Errorf("canvas: %s: encode inputs: %w", c.name, err)
	}
	raw, invokeErr := invoker.InvokableRun(ctx, string(argsJSON))
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	decoded, decodeErr := parseToolEnvelope(raw)
	if decodeErr != nil {
		if invokeErr != nil {
			return nil, fmt.Errorf("canvas: %s: %w", c.name, invokeErr)
		}
		return nil, fmt.Errorf("canvas: %s: %w", c.name, decodeErr)
	}
	// These two nodes historically surface transport/validation errors to
	// the scheduler, rather than yielding an empty successful search.
	if invokeErr != nil && (c.name == "KeenableSearch" || c.name == "Google") {
		return nil, fmt.Errorf("canvas: %s: %w", c.name, invokeErr)
	}
	if existing, _ := decoded["_ERROR"].(string); strings.TrimSpace(existing) != "" {
		outputs := c.tool.BuildComponentOutputs(decoded)
		if outputs == nil {
			outputs = make(map[string]any, 1)
		}
		outputs["_ERROR"] = existing
		return outputs, nil
	}
	if invokeErr != nil {
		return nil, fmt.Errorf("canvas: %s: %w", c.name, invokeErr)
	}

	if builder, ok := c.tool.(agenttool.ReferenceBuilder); ok {
		// Querit validates a nested results.result list in the provider adapter.
		if _, search := c.spec.Outputs["json"]; search && c.name != "QueritSearch" {
			if _, valid := decoded["results"].([]any); !valid {
				return nil, fmt.Errorf("canvas: %s: invalid results list", c.name)
			}
		}
		chunks, docAggs := builder.BuildReferences(ctx, decoded)
		if state, _, stateErr := runtime.GetStateFromContext[*runtime.CanvasState](ctx); stateErr == nil && state != nil {
			state.SetRetrievalReferences(chunks, docAggs)
		}
	}

	out := c.tool.BuildComponentOutputs(decoded)
	if message := stringParam(out["_ERROR"]); message != "" {
		return nil, fmt.Errorf("canvas: %s: %s", c.name, message)
	}
	return out, nil
}

func (c *ToolBackedComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	result, err := c.Invoke(ctx, db, inputs)
	if err != nil {
		return nil, err
	}
	stream := make(chan map[string]any, 1)
	stream <- result
	close(stream)
	return stream, nil
}

var toolComponentRegistrations = []struct {
	componentName string
	toolName      string
}{
	{componentName: "GitHub", toolName: "github"},
	{componentName: "BGPT", toolName: "bgpt"},
	{componentName: "ArXiv", toolName: "arxiv"},
	{componentName: "DuckDuckGo", toolName: "duckduckgo"},
	{componentName: "Email", toolName: "email"},
	{componentName: "ExeSQL", toolName: "execute_sql"},
	{componentName: "Google", toolName: "google"},
	{componentName: "GoogleScholar", toolName: "google_scholar"},
	{componentName: "KeenableSearch", toolName: "keenable"},
	{componentName: "PubMed", toolName: "pubmed"},
	{componentName: "QueritSearch", toolName: "querit_search"},
	{componentName: "SearXNG", toolName: "searxng"},
	{componentName: "TavilySearch", toolName: "tavily"},
	{componentName: "TavilyExtract", toolName: "tavily_extract"},
	{componentName: "WenCai", toolName: "wencai"},
	{componentName: "Wikipedia", toolName: "wikipedia"},
	{componentName: "YahooFinance", toolName: "yahoo_finance"},
}

func init() {
	for _, registration := range toolComponentRegistrations {
		Register(
			registration.componentName,
			newToolComponentFactory(registration.componentName, registration.toolName),
		)
	}
}
