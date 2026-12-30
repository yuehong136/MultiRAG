package dataset

import (
	"bytes"
	"encoding/json"
	"reflect"
	"testing"

	"multirag/internal/entity"
)

func TestIngestionLogDefinition(t *testing.T) {
	var source entity.JSONMap
	const saved = `{
	"dsl": {
		"components":{"Parser":{"params":{"files":"PRIVATE"},"obj":{"params":{"inputs":"PRIVATE","custom_header":"PRIVATE",
			"setups":{"file":"original","chunks":"section","state":"condition","inputs":"choices"},
			"outputs":{"text":{"value":"PRIVATE"},"json":{"value":[{"vector":[1],"blob":"PRIVATE"}]},"_elapsed_time":{"value":7}}},
			"component_name":"Parser"},"upstream":["File"]}},
		"graph":{"nodes":[{"id":"Parser","data":{"form":{"debug_inputs":"PRIVATE","outputs":{"data":"PRIVATE"},"fields":["file"]}}}],"edges":[]},
		"globals":{"sys.files":"PRIVATE","mode":"default"},"variables":{"file":"name","p":[{"type":"Person_ Da-Ta","value":"PRIVATE","q_1024_vec":[0.5],"q_1024_vector":"keep"}]},
		"path":["File","Parser"],"task_id":"task","messages":["PRIVATE"],"trace":"PRIVATE","history":["PRIVATE"],"state":"PRIVATE"
	}} `
	if err := json.Unmarshal([]byte(saved), &source); err != nil {
		t.Fatal(err)
	}
	row := entity.PipelineOperationLog{DSL: source}
	if _, ok := ingestionLogMap(&row, false)["dsl"]; ok {
		t.Fatal("dataset summary gained a DSL")
	}
	before, err := json.Marshal(row.DSL)
	if err != nil {
		t.Fatal(err)
	}
	projected := ingestionLogMap(&row, true)["dsl"]
	var expected map[string]any
	if err := json.Unmarshal([]byte(`{
		"components":{"Parser":{"params":{},"obj":{"params":{"setups":{"file":"original","chunks":"section","state":"condition","inputs":"choices"}},"component_name":"Parser"},"upstream":["File"]}},
		"graph":{"nodes":[{"id":"Parser","data":{"form":{"fields":["file"]}}}],"edges":[]},
		"globals":{"mode":"default"},"variables":{"file":"name","p":[{"type":"Person_ Da-Ta","value":"[PERSON_DATA_DECRYPTED]","q_1024_vector":"keep"}]},
		"path":["File","Parser"],"task_id":"task"
	}`), &expected); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(projected, expected) {
		t.Fatal("definition lost static fields or retained execution values")
	}
	projected.(map[string]any)["path"].([]any)[0] = "changed"
	if after, err := json.Marshal(row.DSL); err != nil || !bytes.Equal(before, after) {
		t.Fatal("history changed the execution or debug snapshot")
	}
	for _, empty := range []entity.JSONMap{nil, {}, {"outputs": "PRIVATE", "files": "PRIVATE", "debug_inputs": "PRIVATE", "json": "PRIVATE"}} {
		raw, err := json.Marshal(ingestionLogMap(&entity.PipelineOperationLog{DSL: empty}, true)["dsl"])
		if err != nil || string(raw) != "{}" {
			t.Fatal("expected an empty object")
		}
	}
}
