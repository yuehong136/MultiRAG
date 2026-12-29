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

package handler

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"

	"gorm.io/gorm"
	_ "multirag/internal/agent/component" // registers the production factory
	"multirag/internal/agent/dsl"
	"multirag/internal/entity"
	_ "multirag/internal/ingestion/component"
)

// componentCtx builds a Gin context for one of the
// /agents/:agent_id/components/:component_id/* endpoints. The
// supplied `body` is bound as the request body (empty for GET).
func componentCtx(t *testing.T, method, path, body string) (*gin.Context, *httptest.ResponseRecorder) {
	t.Helper()
	gin.SetMode(gin.TestMode)
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequest(method, path, strings.NewReader(body))
	if body != "" {
		c.Request.Header.Set("Content-Type", "application/json")
	}
	c.Set("user", &entity.User{ID: "u-1"})
	return c, w
}

// beginCanvas returns a UserCanvas whose DSL has a single Begin
// component with a configured query input. Used for
// happy-path tests.
func beginCanvas() *entity.UserCanvas {
	return &entity.UserCanvas{
		ID: "c1",
		DSL: map[string]any{
			"components": map[string]any{
				"begin": map[string]any{
					"obj": map[string]any{
						"component_name": "Begin",
						"params": map[string]any{
							"mode":   "Manual",
							"inputs": map[string]any{"query": map[string]any{"type": "string"}},
						},
						"input_form": map[string]any{"stale": "ignored"},
						"mode":       "stale", "prologue": "stale",
					},
				},
			},
		},
	}
}

// ---------- GetComponentInputForm ----------

func TestGetComponentInputForm_HappyPath(t *testing.T) {
	cv := beginCanvas()
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	c, w := componentCtx(t, "GET", "/api/v1/agents/c1/components/begin/input-form", "")
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.GetComponentInputForm(c)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	var env struct {
		Code int                    `json:"code"`
		Data map[string]interface{} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil {
		t.Fatalf("decode: %v (body=%s)", err, w.Body.String())
	}
	q, ok := env.Data["query"].(map[string]interface{})
	if !ok {
		t.Fatalf("data.query = %v, want a map", env.Data["query"])
	}
	if q["type"] != "string" {
		t.Errorf("data.query.type = %v, want string", q["type"])
	}
}

func TestGetComponentInputForm_CanvasNotFound(t *testing.T) {
	h := &AgentHandler{loader: &fakeCanvasLoader{err: fmt.Errorf("load canvas: %w", gorm.ErrRecordNotFound)}}

	c, w := componentCtx(t, "GET", "/api/v1/agents/c1/components/begin/input-form", "")
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.GetComponentInputForm(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 103 { // CodeOperatingError — python @_require_canvas_access parity
		t.Errorf("code = %d, want 103; msg=%q", code, msg)
	}
	want := "Make sure you have permission to access the agent."
	if msg != want {
		t.Errorf("msg = %q, want %q", msg, want)
	}
}

func TestGetComponentInputForm_ComponentNotFound(t *testing.T) {
	cv := beginCanvas()
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	c, w := componentCtx(t, "GET", "/api/v1/agents/c1/components/missing/input-form", "")
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "missing"},
	}
	h.GetComponentInputForm(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 102 { // CodeDataError
		t.Errorf("code = %d, want 102; msg=%q", code, msg)
	}
	if !strings.Contains(msg, "component not found") {
		t.Errorf("msg = %q, want 'component not found'", msg)
	}
}

func TestGetComponentInputForm_NoInputForm(t *testing.T) {
	cv := &entity.UserCanvas{
		ID: "c1",
		DSL: map[string]any{
			"components": map[string]any{
				"answer": map[string]any{
					"obj": map[string]any{
						"component_name": "Answer",
						// no params.inputs
					},
				},
			},
		},
	}
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	c, w := componentCtx(t, "GET", "/api/v1/agents/c1/components/answer/input-form", "")
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "answer"},
	}
	h.GetComponentInputForm(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 102 {
		t.Errorf("code = %d, want 102; msg=%q", code, msg)
	}
	if !strings.Contains(msg, "no params.inputs") {
		t.Errorf("msg = %q, want 'no params.inputs'", msg)
	}
}

// ---------- DebugComponent ----------

func TestDebugComponent_HappyPath_Begin(t *testing.T) {
	cv := beginCanvas()
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	body := `{"params":{"query":{"value":"hello world"}}}`
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", body)
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.DebugComponent(c)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	var env struct {
		Code int                    `json:"code"`
		Data map[string]interface{} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil {
		t.Fatalf("decode: %v (body=%s)", err, w.Body.String())
	}
	if env.Code != 0 {
		t.Errorf("code = %d, want 0; body=%s", env.Code, w.Body.String())
	}
	if elapsed, ok := env.Data["_elapsed_time"].(float64); !ok || elapsed < 0 {
		t.Fatalf("invalid elapsed time %v", env.Data)
	}
	created, _ := env.Data["_created_time"].(string)
	if _, err := time.Parse(time.RFC3339Nano, created); err != nil {
		t.Fatalf("invalid creation timestamp %v", env.Data)
	}
	if env.Data["query"] != "hello world" {
		t.Errorf("data.query = %v, want 'hello world'", env.Data["query"])
	}
}

func TestDebugComponent_InvalidParams_MissingField(t *testing.T) {
	cv := beginCanvas()
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	// No `params` field.
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", `{}`)
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.DebugComponent(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 101 { // CodeArgumentError
		t.Errorf("code = %d, want 101; msg=%q", code, msg)
	}
	if !strings.Contains(msg, "params") {
		t.Errorf("msg = %q, want 'params'", msg)
	}
}

func TestDebugComponent_InvalidParams_MissingValue(t *testing.T) {
	cv := beginCanvas()
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", `{"params":{"q":{}}}`)
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.DebugComponent(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 101 {
		t.Errorf("code = %d, want 101; msg=%q", code, msg)
	}
	if !strings.Contains(msg, "value") {
		t.Errorf("msg = %q, want mention of 'value'", msg)
	}
}

func TestDebugComponent_UnknownComponent(t *testing.T) {
	cv := beginCanvas()
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}

	body := `{"params":{"x":{"value":1}}}`
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/missing/debug", body)
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "missing"},
	}
	h.DebugComponent(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 102 {
		t.Errorf("code = %d, want 102; msg=%q", code, msg)
	}
	if !strings.Contains(msg, "component not found") {
		t.Errorf("msg = %q, want 'component not found'", msg)
	}
}

func TestDebugComponent_CannotAccessCanvas(t *testing.T) {
	h := &AgentHandler{loader: &fakeCanvasLoader{err: fmt.Errorf("load canvas: %w", gorm.ErrRecordNotFound)}}

	body := `{"params":{"x":{"value":1}}}`
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", body)
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.DebugComponent(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != 103 { // CodeOperatingError
		t.Errorf("code = %d, want 103; msg=%q", code, msg)
	}
	want := "Make sure you have permission to access the agent."
	if msg != want {
		t.Errorf("msg = %q, want %q", msg, want)
	}
}

func TestDebugComponent_LoaderError_NonNotFound(t *testing.T) {
	h := &AgentHandler{loader: &fakeCanvasLoader{err: errors.New("db conn lost")}}

	body := `{"params":{"x":{"value":1}}}`
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", body)
	c.Params = gin.Params{
		{Key: "agent_id", Value: "c1"},
		{Key: "component_id", Value: "begin"},
	}
	h.DebugComponent(c)

	code, _ := errBody(t, w.Body.Bytes())
	if code != 500 { // CodeServerError
		t.Errorf("code = %d, want 500", code)
	}
}

func TestGetComponentInputFormDynamicAgent(t *testing.T) {
	cv := beginCanvas()
	obj := cv.DSL["components"].(map[string]any)["begin"].(map[string]any)["obj"].(map[string]any)
	obj["component_name"] = "Agent"
	obj["params"] = map[string]any{"sys_prompt": "{sys.query} {sys.tenant_id}", "user_prompt": "{prev@topic} {sys.query}"}
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := componentCtx(t, "GET", "/api/v1/agents/c1/components/begin/input-form", "")
	c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
	h.GetComponentInputForm(c)
	var env struct {
		Code int
		Data map[string]map[string]any
	}
	if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil || env.Code != 0 || len(env.Data) != 2 || env.Data["sys.query"]["type"] != "line" || env.Data["prev@topic"]["name"] != "prev@topic" {
		t.Fatalf("unexpected form %s err=%v", w.Body.String(), err)
	}
	params := obj["params"].(map[string]any)
	params["inputs"] = map[string]any{}
	if form, err := componentInputForm(cv.DSL, "begin"); err != nil || form == nil || len(form) != 0 {
		t.Fatalf("explicit empty form was replaced: %v %v", form, err)
	}
	params["inputs"] = "broken"
	if _, err := componentInputForm(cv.DSL, "begin"); !errors.Is(err, dsl.ErrMalformedDSL) {
		t.Fatal(err)
	}
}

func TestDebugComponentCallerAndVariables(t *testing.T) {
	inputs := map[string]any{"sys.tenant_id": "foreign", "sys.user_id": "other", "sys.query": "hello", "prev@topic": "subject", "env.name": "alias"}
	state := componentDebugState("agent", "caller", inputs)
	if inputs["sys.user_id"] != "caller" || inputs["sys.tenant_id"] != "caller" {
		t.Fatal(inputs)
	}
	for ref, want := range map[string]string{"sys.tenant_id": "caller", "sys.user_id": "caller", "sys.query": "hello", "prev@topic": "subject", "env.name": "alias"} {
		if got, err := state.GetVar(ref); err != nil || got != want {
			t.Fatalf("%s = %v, %v", ref, got, err)
		}
	}
}

func TestDebugComponentRejectsBeginOnIngestionGraph(t *testing.T) {
	for _, category := range []string{"agent_canvas", "dataflow_canvas"} {
		cv := beginCanvas()
		cv.CanvasCategory = category
		if category == "agent_canvas" {
			cv.DSL["components"].(map[string]any)["parser"] = map[string]any{"obj": map[string]any{"component_name": "Parser"}}
		}
		h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
		c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", `{"params":{}}`)
		c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
		h.DebugComponent(c)
		if code, msg := errBody(t, w.Body.Bytes()); code != 101 || !strings.Contains(msg, "ingestion pipeline") {
			t.Fatal(category, code, msg)
		}
	}
}

func TestDebugComponentRejectsIngestionNode(t *testing.T) {
	cv := beginCanvas()
	cv.DSL = map[string]any{"components": map[string]any{"p": map[string]any{"obj": map[string]any{"component_name": "Parser", "params": map[string]any{}}}}}
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/p/debug", `{"params":{}}`)
	c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "p"}}
	h.DebugComponent(c)
	code, msg := errBody(t, w.Body.Bytes())
	if code != 101 || !strings.Contains(msg, "ingestion pipeline") {
		t.Fatalf("unexpected response: %d %s", code, msg)
	}
}

func TestDebugComponent_SeedsSysInputsIntoCanvasState(t *testing.T) {
	cv := beginCanvas()
	obj := cv.DSL["components"].(map[string]any)["begin"].(map[string]any)["obj"].(map[string]any)
	obj["component_name"] = "Message"
	obj["params"] = map[string]any{"text": "{sys.query}/{sys.user_id}/{sys.tenant_id}"}
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", `{"params":{"sys.query":{"value":"question"},"sys.tenant_id":{"value":"foreign"},"sys.user_id":{"value":"spoof"}}}`)
	c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
	h.DebugComponent(c)
	var env struct {
		Code int
		Data map[string]any
	}
	if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil || env.Code != 0 || env.Data["content"] != "question/u-1/u-1" {
		t.Fatalf("debug response %s err=%v", w.Body.String(), err)
	}
}

func TestGetComponentInputFormToolNodes(t *testing.T) {
	for _, tc := range []struct {
		name   string
		params map[string]any
		fields map[string]map[string]any
	}{
		{"Email", map[string]any{"smtp_server": "smtp.invalid", "email": "sender@example.test", "password": "private"}, map[string]map[string]any{
			"to_email": {"name": "To", "type": "line"}, "cc_email": {"name": "CC To", "type": "line", "optional": true}, "subject": {"name": "Subject", "type": "line", "optional": true},
		}},
		{"CodeExec", map[string]any{"script": "fixture", "lang": "python", "arguments": map[string]any{"num": "sys.query", "nested": []any{false}}}, map[string]map[string]any{
			"num": {"name": "num", "type": "line"}, "nested": {"name": "nested", "type": "line"},
		}},
		{"VariableAssigner", map[string]any{"variables": []any{}}, map[string]map[string]any{"items": {"name": "Items", "type": "line"}}},
		{"StringTransform", map[string]any{"method": "split", "delimiters": []any{","}}, map[string]map[string]any{"line": {"name": "String", "type": "line"}}},
		{"StringTransform", map[string]any{"method": "merge", "script": "constant"}, map[string]map[string]any{}},
		{"StringTransform", map[string]any{"method": "merge", "script": "{{ sys.query }} {{node_1@field@name}} {sys.query} {sys.user_id}"}, map[string]map[string]any{
			"sys.query": {"name": "sys.query", "type": "line"}, "node_1@field@name": {"name": "node_1@field@name", "type": "line"},
		}},
		{"DataOperations", map[string]any{"query": []any{"node_1@obj@name", "{{ node_1@obj@name }} {env.source} {sys.tenant_id}"}}, map[string]map[string]any{
			"node_1@obj@name": {"name": "node_1@obj@name", "type": "line"}, "env.source": {"name": "env.source", "type": "line"},
		}},
		{"ExeSQL", map[string]any{"database": "db", "username": "demo", "host": "db.invalid", "port": float64(3306), "top_n": float64(50)}, map[string]map[string]any{"sql": {"type": "line", "name": "SQL"}}},
		{"Browser", map[string]any{"llm_id": "model", "prompts": "{sys.query}"}, map[string]map[string]any{"prompts": {"type": "paragraph", "name": "Prompts"}, "upload_sources": {"type": "line", "name": "Upload sources"}}},
		{"YahooFinance", map[string]any{}, map[string]map[string]any{"stock_code": {"type": "line", "name": "Stock code/Company name"}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cv := beginCanvas()
			obj := cv.DSL["components"].(map[string]any)["begin"].(map[string]any)["obj"].(map[string]any)
			obj["component_name"] = tc.name
			obj["params"] = tc.params
			h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
			c, w := componentCtx(t, "GET", "/api/v1/agents/c1/components/begin/input-form", "")
			c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
			h.GetComponentInputForm(c)
			var env struct {
				Code int
				Data map[string]map[string]any
			}
			if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil || w.Code != 200 || env.Code != 0 || !reflect.DeepEqual(env.Data, tc.fields) {
				t.Fatal(w.Body.String(), err)
			}
		})
	}
}
