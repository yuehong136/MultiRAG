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

package tool

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"
	"strings"
)

const (
	wencaiToolName         = "iwencai"
	defaultWencaiTopN      = 10
	defaultWencaiQueryType = "stock"
)

const wencaiToolDescription = "WenCai (同花顺) stock screening is unavailable."

var wencaiQueryTypes = map[string]struct{}{
	"stock":            {},
	"zhishu":           {},
	"fund":             {},
	"hkstock":          {},
	"usstock":          {},
	"threeboard":       {},
	"conbond":          {},
	"insurance":        {},
	"futures":          {},
	"lccp":             {},
	"foreign_exchange": {},
}

// wencaiParams mirrors Python WenCaiParam. Query is model-provided runtime
// input; top_n and query_type are Canvas node configuration.
type wencaiParams struct {
	TopN      int    `json:"top_n"`
	QueryType string `json:"query_type"`
}

type wencaiEnvelope struct {
	Report string `json:"report"`
	Error  string `json:"_ERROR,omitempty"`
}

// WencaiTool keeps previously saved Canvas nodes readable. Neither backend has
// a working provider, so it is not advertised to an agent through BuildByName.
type WencaiTool struct {
	defaults wencaiParams
}

func NewWencaiTool() *WencaiTool {
	return newWencaiTool(wencaiParams{})
}

func newWencaiTool(defaults wencaiParams) *WencaiTool {
	if defaults.TopN == 0 {
		defaults.TopN = defaultWencaiTopN
	}
	if strings.TrimSpace(defaults.QueryType) == "" {
		defaults.QueryType = defaultWencaiQueryType
	}
	return &WencaiTool{defaults: defaults}
}

// Info exposes only Python meta.parameters. Node configuration does not
// belong in the model-emitted function-call schema.
func (w *WencaiTool) Info(_ context.Context) (*schema.ToolInfo, error) {
	return &schema.ToolInfo{
		Name: wencaiToolName,
		Desc: strings.TrimSpace(wencaiToolDescription),
		ParamsOneOf: schema.NewParamsOneOfByParams(map[string]*schema.ParameterInfo{
			"query": {
				Type:     schema.String,
				Desc:     "The question/conditions to select stocks.",
				Required: true,
			},
		}),
	}, nil
}

// InvokableRun never sends financial queries to an unconfigured third party.
func (w *WencaiTool) InvokableRun(ctx context.Context, argsJSON string, _ ...tool.Option) (string, error) {
	if err := ctx.Err(); err != nil {
		return wencaiErrJSON(err), err
	}
	var args struct {
		Query string `json:"query"`
	}
	if err := json.Unmarshal([]byte(argsJSON), &args); err != nil {
		err = fmt.Errorf("wencai: parse arguments: %w", err)
		return wencaiErrJSON(err), err
	}
	if strings.TrimSpace(args.Query) == "" {
		return wencaiJSON(wencaiEnvelope{}), nil
	}
	err := fmt.Errorf("%w: WenCai (同花顺)", ErrToolUnavailable)
	return wencaiErrJSON(err), err
}

func isWencaiQueryTypeSupported(queryType string) bool {
	_, ok := wencaiQueryTypes[queryType]
	return ok
}

func wencaiJSON(env wencaiEnvelope) string {
	b, err := json.Marshal(env)
	if err != nil {
		return fmt.Sprintf(`{"_ERROR":"wencai: marshal result: %s"}`, err)
	}
	return string(b)
}

func wencaiErrJSON(err error) string {
	return wencaiJSON(wencaiEnvelope{Error: err.Error()})
}

// NewWencaiNodeTool validates a saved node without enabling agent calls.
func NewWencaiNodeTool(params map[string]any) (*WencaiTool, error) {
	defaults := wencaiParams{}
	for key := range params {
		switch key {
		case "top_n", "query_type":
		default:
			return nil, fmt.Errorf("agent tool: tool %q does not accept node-level param %s", "wencai", key)
		}
	}
	if _, ok := params["top_n"]; ok {
		topN, valid := intParam(params, "top_n")
		if !valid || topN <= 0 {
			return nil, fmt.Errorf("agent tool: tool %q requires positive integer node-level param top_n", "wencai")
		}
		defaults.TopN = topN
	}
	if value, ok := params["query_type"]; ok {
		queryType, valid := value.(string)
		if !valid || !isWencaiQueryTypeSupported(queryType) {
			return nil, fmt.Errorf("agent tool: tool %q has unsupported query_type %q", "wencai", queryType)
		}
		defaults.QueryType = queryType
	}
	return newWencaiTool(defaults), nil
}

func (w *WencaiTool) ComponentSpec() ComponentSpec {
	return ComponentSpec{
		Inputs: map[string]string{
			"query": "The question/conditions to select stocks.",
		},
		Outputs: map[string]string{
			"report": "WenCai query report.",
		},
		InputForm: map[string]any{
			"query": map[string]any{
				"name": "Query",
				"type": "line",
			},
		},
	}
}

func (w *WencaiTool) BuildComponentOutputs(envelope map[string]any) map[string]any {
	report, _ := envelope["report"].(string)
	return map[string]any{"report": report}
}
