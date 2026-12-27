package component

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	einotool "github.com/cloudwego/eino/components/tool"

	"multirag/internal/agent/runtime"
)

type exesqlInvokerStub struct {
	arguments string
	result    string
	err       error
}

func (s *exesqlInvokerStub) InvokableRun(_ context.Context, arguments string, _ ...einotool.Option) (string, error) {
	s.arguments = arguments
	return s.result, s.err
}

func TestExeSQLComponentResolvesConfiguredSQL(t *testing.T) {
	stub := &exesqlInvokerStub{
		result: `{"columns":["id","status"],"rows":[{"id":1,"status":"Completed"}]}`,
	}
	state := runtime.NewCanvasState("run", "task")
	state.SetVar("Agent:SparklyMooseDivide", "content", "SELECT id FROM orders WHERE status = 'Completed'")
	c := fixtureToolComponent("ExeSQL", stub, map[string]any{"sql": "{Agent:SparklyMooseDivide@content}"})

	out, err := c.Invoke(runtime.WithState(context.Background(), state), nil, map[string]any{
		"content": "this must not be used as SQL",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	var arguments map[string]any
	if err := json.Unmarshal([]byte(stub.arguments), &arguments); err != nil {
		t.Fatalf("decode tool arguments: %v", err)
	}
	if got := arguments["sql"]; got != "SELECT id FROM orders WHERE status = 'Completed'" {
		t.Fatalf("sql argument = %#v, want resolved SQL", got)
	}
	if _, exists := arguments["content"]; exists {
		t.Fatalf("tool arguments unexpectedly contain upstream content: %s", stub.arguments)
	}
	formalized, ok := out["formalized_content"].(string)
	if !ok || !strings.Contains(formalized, "Completed") {
		t.Fatalf("formalized_content = %#v, want rendered row", out["formalized_content"])
	}
	jsonResult, ok := out["json"].([]any)
	if !ok || len(jsonResult) != 1 {
		t.Fatalf("json = %#v, want one statement result", out["json"])
	}
}

func TestNewExeSQLComponentKeepsConfiguredSQL(t *testing.T) {
	component, err := New("ExeSQL", map[string]any{
		"db_type":     "mysql",
		"database":    "demo",
		"username":    "root",
		"host":        "db.example.com",
		"port":        3306,
		"password":    "secret",
		"max_records": 100,
		"sql":         "{Agent:SparklyMooseDivide@content}",
	})
	if err != nil {
		t.Fatalf("newExeSQLComponent: %v", err)
	}
	exeSQL, ok := component.(*ToolBackedComponent)
	if !ok {
		t.Fatalf("component type = %T, want *ToolBackedComponent", component)
	}
	if exeSQL.params["sql"] != "{Agent:SparklyMooseDivide@content}" {
		t.Fatalf("configured SQL = %q", exeSQL.params["sql"])
	}
}

func TestExeSQLComponentPreservesToolErrorAsCanvasOutput(t *testing.T) {
	stub := &exesqlInvokerStub{
		result: `{"_ERROR":"exesql: empty sql"}`,
		err:    errors.New("exesql: empty sql"),
	}
	c := fixtureToolComponent("ExeSQL", stub, map[string]any{"sql": ""})

	out, err := c.Invoke(context.Background(), nil, map[string]any{"sql": ""})
	if err != nil {
		t.Fatalf("Invoke returned a hard error: %v", err)
	}
	if got := out["_ERROR"]; got != "exesql: empty sql" {
		t.Fatalf("_ERROR = %#v, want tool error", got)
	}
}

func TestExeSQLComponentSavedDefaultsAndRuntimeInput(t *testing.T) {
	raw := map[string]any{"database": "demo", "username": "reader", "host": "db.example.com", "outputs": map[string]any{"json": map[string]any{"type": "Array<Object>"}}}
	node, err := New("ExeSQL", raw)
	if err != nil {
		t.Fatal(err)
	}
	c := node.(*ToolBackedComponent)
	if c.params["sql"] != "{sys.query}" || len(c.Inputs()) != 1 || len(c.GetInputForm()) != 1 || len(c.Outputs()) != 2 {
		t.Fatal("node contract changed")
	}
	state := runtime.NewCanvasState("run", "task")
	state.SetSys("query", "SELECT 'from query'")
	ctx := runtime.WithState(t.Context(), state)
	stub := &exesqlInvokerStub{result: `{"columns":["content"],"rows":[{"content":"real | text\nline"}]}`}
	c.tool = &testToolInvoker{c.tool, stub}
	for _, tc := range []struct{ template, input, want string }{
		{"{sys.query}", "", "SELECT 'from query'"},
		{"{{ sys.query }}", "", "SELECT 'from query'"},
		{"{sys.query}", "SELECT 2", "SELECT 2"},
	} {
		c.params["sql"] = tc.template
		out, err := c.Invoke(ctx, nil, map[string]any{"sql": tc.input, "database": "ignored", "password": "ignored", "content": "ignored"})
		if err != nil {
			t.Fatal(err)
		}
		var args map[string]any
		if json.Unmarshal([]byte(stub.arguments), &args) != nil || len(args) != 1 || args["sql"] != tc.want {
			t.Fatalf("unexpected SQL arguments: %s", stub.arguments)
		}
		if !strings.Contains(out["formalized_content"].(string), "real \\| text<br>line") {
			t.Fatal(out)
		}
		group, ok := out["json"].([]any)[0].([]any)
		if !ok || len(group) != 1 {
			t.Fatalf("content column mistaken for empty result: %v", out)
		}
	}
}

func TestExeSQLComponentMixedResultSets(t *testing.T) {
	stub := &exesqlInvokerStub{result: `{"result_sets":[{"columns":["id"],"count":1},{"columns":["a"],"count":0},{"columns":["name"],"count":1}],"rows":[{"id":9007199254740993},{"name":"last"}]}`}
	c := fixtureToolComponent("ExeSQL", stub, map[string]any{"sql": "SELECT 1; SELECT 2; SELECT 3"})
	result, err := c.Invoke(t.Context(), nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	groups := result["json"].([]any)
	if len(groups) != 3 || groups[1].(map[string]any)["content"] != "No record in the database!" {
		t.Fatal(groups)
	}
	rendered := result["formalized_content"].(string)
	for _, want := range []string{"9007199254740993", "No record in the database!", "| name |", "last"} {
		if !strings.Contains(rendered, want) {
			t.Fatalf("missing %q: %s", want, rendered)
		}
	}
	stub.result = `{"empty":true,"rows":[{"content":"No record in the database!"}]}`
	result, err = c.Invoke(t.Context(), nil, nil)
	if err != nil || result["formalized_content"] != "No record in the database!" {
		t.Fatal(result, err)
	}
}

func TestExeSQLComponentRejectsUnresolvedAndInvalidResponses(t *testing.T) {
	stub := &exesqlInvokerStub{}
	c := fixtureToolComponent("ExeSQL", stub, map[string]any{"sql": "SELECT {Agent:missing@value}"})
	if result, err := c.Invoke(t.Context(), nil, nil); err != nil || result["_ERROR"] == nil || stub.arguments != "" {
		t.Fatal("missing state must stop before invoking SQL")
	}
	ctx := runtime.WithState(t.Context(), runtime.NewCanvasState("run", "task"))
	result, err := c.Invoke(ctx, nil, nil)
	if err != nil || result["_ERROR"] == nil || stub.arguments != "" {
		t.Fatal(result, err)
	}
	for _, bad := range []string{"null", "{}", "{}{}", `{"rows":["bad"]}`, `{"rows":[],"result_sets":[{"columns":["id"],"count":1}]}`} {
		stub.result = bad
		if _, err = c.Invoke(ctx, nil, map[string]any{"sql": "SELECT 1"}); err == nil {
			t.Fatalf("accepted %s", bad)
		}
	}
}
