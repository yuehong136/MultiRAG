package component

import (
	"encoding/json"
	"reflect"
	"testing"

	"multirag/internal/agent/runtime"
)

func TestVariableAssignerFormUsesOnlyDirectOverrides(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.SetVar("node_1", "x", 0)
	state.SetVar("node_2", "value", false)
	ctx := runtime.WithState(t.Context(), state)
	node, err := New("VariableAssigner", map[string]any{"variables": []any{
		map[string]any{"variable": "node_1@x", "operator": "set", "parameter": 7},
	}})
	if err != nil {
		t.Fatal(err)
	}
	items := "[{\"variable\":\"node_1@x\",\"operator\":\"overwrite\",\"parameter\":\"{{node_2@value}}\"}]"
	if _, err := node.Invoke(ctx, nil, map[string]any{"items": items}); err != nil {
		t.Fatal(err)
	}
	if got, _ := state.GetVar("node_1@x"); got != false {
		t.Fatal(got)
	}
	if _, err := node.Invoke(ctx, nil, map[string]any{"items": items, "__cpn_id__": "other"}); err != nil {
		t.Fatal(err)
	}
	if got, _ := state.GetVar("node_1@x"); got != 7 {
		t.Fatal(got)
	}
	for _, bad := range []string{"{}", items + " extra", "[0]"} {
		if _, err := node.Invoke(ctx, nil, map[string]any{"items": bad}); err == nil {
			t.Fatal(bad)
		}
		if got, _ := state.GetVar("node_1@x"); got != 7 {
			t.Fatal(got)
		}
	}
}

func TestStringTransformFormAndSinglePassValues(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.SetVar("node_1", "obj@name", "{{named}}")
	state.SetSys("query", "original")
	state.Globals["__item__"] = false
	state.Globals["__index__"] = 0
	ctx := runtime.WithState(t.Context(), state)
	node, err := New("StringTransform", map[string]any{"method": "merge", "script": "{node_1@obj@name} / {{ sys.query }} / {{named}} / {{item}} / {index}"})
	if err != nil {
		t.Fatal(err)
	}
	out, err := node.Invoke(ctx, nil, map[string]any{"named": "{sys.query}"})
	if err != nil || out["result"] != "{{named}} / original / {sys.query} / false / 0" {
		t.Fatal(out, err)
	}
	split, err := New("StringTransform", map[string]any{"method": "split", "split_ref": "sys.query", "delimiters": []string{","}})
	if err != nil {
		t.Fatal(err)
	}
	out, err = split.Invoke(ctx, nil, map[string]any{"line": ""})
	if err != nil || !reflect.DeepEqual(out["result"], []string{""}) {
		t.Fatal(out, err)
	}
}

func TestDataOperationsFormAcceptsBareAndWrappedSelectors(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.SetVar("node_1", "obj@name", map[string]any{"count": 1})
	state.SetEnv("more", map[string]any{"count": 0})
	ctx := runtime.WithState(t.Context(), state)
	node, err := New("DataOperations", map[string]any{"query": []string{"{{ node_1@obj@name }} {env.more}", "env.more"}, "operations": "select_keys", "select_keys": []string{"count"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, inputs := range []map[string]any{nil, {"node_1@obj@name": "[{\"count\":9007199254740993}]"}, nil} {
		out, err := node.Invoke(ctx, nil, inputs)
		var want any = 1
		if inputs != nil {
			want = json.Number("9007199254740993")
		}
		if err != nil || !reflect.DeepEqual(out["result"], []any{map[string]any{"count": want}, map[string]any{"count": 0}, map[string]any{"count": 0}}) {
			t.Fatal(out, err)
		}
	}
	if _, err := node.Invoke(ctx, nil, map[string]any{"env.more": "bad json"}); err == nil {
		t.Fatal("invalid debug JSON accepted")
	}
}
