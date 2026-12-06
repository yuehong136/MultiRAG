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
	"strings"
	"testing"
	"time"

	"multirag/internal/utility"
)

func TestMCPToolAdapter_InfoReturnsMCPDescriptor(t *testing.T) {
	descriptor := utility.Tool{Name: "echo", Description: "Echo text", InputSchema: map[string]any{
		"type": "object", "required": []string{"count"},
		"properties": map[string]any{"count": map[string]any{"type": "integer"}},
	}}
	info, err := NewMCPToolAdapter(descriptor).Info(context.Background())
	if err != nil || info.Name != "echo" || info.Desc != "Echo text" {
		t.Fatalf("Info = %#v, %v", info, err)
	}
	schema, err := info.ToJSONSchema()
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(schema)
	if err != nil || !strings.Contains(string(data), `"count":{"type":"integer"}`) ||
		!strings.Contains(string(data), `"required":["count"]`) {
		t.Fatalf("unexpected schema %s (%v)", data, err)
	}
}

func TestMCPToolAdapter_InvokableRunRequiresEndpoint(t *testing.T) {
	adapters := BuildMCPToolAdapters([]utility.Tool{{Name: "echo"}, {Name: "describe"}})
	if len(adapters) != 2 || len(BuildMCPToolAdapters(nil)) != 0 {
		t.Fatalf("unexpected adapter list %#v", adapters)
	}
	if got, err := adapters[0].InvokableRun(context.Background(), `{"private":"caller input"}`); got != "" || err == nil ||
		!strings.Contains(err.Error(), "no MCP server configured") || strings.Contains(err.Error(), "caller input") {
		t.Fatalf("metadata only returned %q, %v", got, err)
	}
}

func TestMCPToolAdapter_InvokableRunUsesPinnedBoundary(t *testing.T) {
	adapter := NewMCPToolAdapterWithServer(utility.Tool{Name: "echo"}, "http://127.0.0.1:1", nil, time.Second)
	if result, err := adapter.InvokableRun(context.Background(), `{"text":"hello"}`); result != "" || err == nil {
		t.Fatalf("loopback MCP call returned %q, %v", result, err)
	}
}

func TestMarshalArguments_ObjectsOnly(t *testing.T) {
	for _, input := range []string{"", "{}", `{"n":9007199254740993}`} {
		got, err := marshalArguments(input)
		if err != nil || string(got) != input && !(input == "" && string(got) == "{}") {
			t.Errorf("marshalArguments(%q) = %s, %v", input, got, err)
		}
	}
	for _, input := range []string{"null", "[]", "{", `"not an object"`} {
		if _, err := marshalArguments(input); err == nil {
			t.Errorf("marshalArguments accepted %q", input)
		}
	}
}
