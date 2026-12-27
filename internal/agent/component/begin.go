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
	"fmt"
	"maps"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
)

// mapsCopy is a thin alias for the stdlib maps.Copy to keep the call
// sites uniform with the rest of the package (which uses the same name
// in switch.go and message.go).
func mapsCopy(dst, src map[string]any) {
	maps.Copy(dst, src)
}

const componentNameBegin = "Begin"

// BeginComponent is the canvas entry node. Its declared form fields are the
// only fields that may use the initial question as their default.
type BeginComponent struct {
	name        string
	inputFields []string
}

// NewBeginComponent collects field names without retaining the caller's DSL.
func NewBeginComponent(params map[string]any) (Component, error) {
	return &BeginComponent{name: componentNameBegin, inputFields: beginInputFields(params)}, nil
}

func beginInputFields(params map[string]any) []string {
	declared, _ := params["inputs"].(map[string]any)
	fields := make([]string, 0, len(declared))
	for field := range declared {
		switch field {
		case "", "state", "user_id", "tenant_id", "webhook_payload":
			continue
		}
		if !strings.HasPrefix(field, "__") {
			fields = append(fields, field)
		}
	}
	return fields
}

// Name returns the registered component name. Used by the registry and
// the eino node-name injection in BuildWorkflow.
func (b *BeginComponent) Name() string { return b.name }

// Invoke preserves explicit values and only infers fields for the Begin form.
// A subsequent UserFillUp must still interrupt and request a new answer.
func (b *BeginComponent) Invoke(ctx context.Context, _ *gorm.DB, inputs map[string]any) (map[string]any, error) {
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err != nil {
		return nil, fmt.Errorf("Begin: %w", err)
	}
	if state == nil {
		return nil, fmt.Errorf("Begin: nil canvas state")
	}

	uid, _ := inputs["user_id"].(string)
	if current, _ := state.GetSys("user_id").(string); uid != "" && current != "" && current != uid {
		return nil, fmt.Errorf("Begin: user_id does not match the authenticated run")
	}
	query, provided := inputs["query"]
	if !provided {
		query = state.GetSys("query")
	}
	if query == nil {
		query = ""
	}
	state.SetSys("query", query)
	if uid != "" {
		state.SetSys("user_id", uid)
	}

	if payload, ok := inputs["webhook_payload"].(map[string]any); ok && len(payload) > 0 {
		state.SetSys("webhook_payload", payload)
	}

	// Passthrough: a shallow copy keeps the caller's map un-aliased.
	out := make(map[string]any, len(inputs))
	mapsCopy(out, inputs)
	submitted, _ := inputs["inputs"].(map[string]any)
	if len(submitted) == 0 {
		// RunAgent flattens submitted fields onto the root input. Those values
		// already went through the HTTP form decoder, including opaque JSON.
		for key := range inputs {
			switch key {
			case "query", "state", "user_id", "tenant_id", "webhook_payload", "inputs":
				continue
			}
			return out, nil
		}
		if fields, ok := query.(map[string]any); ok {
			submitted = fields
		} else if len(b.inputFields) == 1 && query != "" {
			field := b.inputFields[0]
			if _, explicit := inputs[field]; !explicit {
				out[field] = query
			}
		}
	}
	for _, field := range b.inputFields {
		if _, explicit := inputs[field]; explicit && field != "query" {
			continue
		}
		if value, ok := submitted[field]; ok {
			out[field] = unwrapBeginInputValue(value)
		}
	}
	return out, nil
}

func unwrapBeginInputValue(value any) any {
	if wrapper, ok := value.(map[string]any); ok {
		if _, hasValue := wrapper["value"]; hasValue {
			return runtime.FormValue(wrapper)
		}
	}
	return value
}

// Stream is a synchronous facade over Invoke for P0. SSE streaming of
// Begin output is not meaningful (Begin has no I/O), so the channel
// receives a single payload and closes — same shape as Invoke's return.
func (b *BeginComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	out, err := b.Invoke(ctx, db, inputs)
	if err != nil {
		return nil, err
	}
	ch := make(chan map[string]any, 1)
	ch <- out
	close(ch)
	return ch, nil
}

// Inputs returns parameter metadata. Descriptions are short; the doc
// strings live on the struct / method above.
func (b *BeginComponent) Inputs() map[string]string {
	return map[string]string{
		"query":           "User query string (the chat input).",
		"user_id":         "Optional user/tenant identifier.",
		"webhook_payload": "Optional structured webhook request.",
		"inputs":          "Optional free-form inputs map; passthrough only.",
	}
}

// Outputs returns the same keys as Inputs (Begin is a passthrough).
func (b *BeginComponent) Outputs() map[string]string {
	return map[string]string{
		"query":           "Query string (passthrough).",
		"webhook_payload": "Structured webhook request.",
		"user_id":         "User id, if provided (passthrough).",
		"inputs":          "Raw inputs map (passthrough).",
	}
}

func init() {
	Register(componentNameBegin, NewBeginComponent)
}
