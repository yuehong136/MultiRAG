package dataset

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func TestDatasetParserMetadataSurvivesPipelineEdits(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	id := strings.Repeat("f", 32)
	var graph entity.JSONMap
	if err := json.Unmarshal([]byte(`{"dsl":{"components":{
 "File":{"obj":{"component_name":"File","params":{}},"downstream":["read"]},
 "read":{"obj":{"component_name":"Parser","params":{"setups":{"pdf":{"parse_method":"plain_text","output_format":"markdown","remove_toc":false}}}},"upstream":["File"]}
 }}}`), &graph); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.UserCanvas{ID: id, UserID: "owner", CanvasCategory: "dataflow_canvas", DSL: graph}).Error; err != nil {
		t.Fatal(err)
	}
	svc := NewDatasetService()
	ctx := t.Context()
	read := func() map[string]any {
		t.Helper()
		var raw []byte
		if err := f.Read.QueryRowContext(ctx, "SELECT parser_config FROM t_ai_knowledgebases WHERE id=$1", tagKB).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		var config map[string]any
		if err := json.Unmarshal(raw, &config); err != nil {
			t.Fatal(err)
		}
		return config
	}
	active := map[string]any{"metadata": []any{map[string]any{"key": "topic", "type": "string"}}, "built_in_metadata": []any{map[string]any{"key": "title"}}, "enable_metadata": true}
	clear := map[string]any{"metadata": []any{}, "built_in_metadata": []any{}, "enable_metadata": false}
	parser := map[string]any{"read": map[string]any{"pdf": map[string]any{"remove_toc": true}}}
	update := func(req coresvc.UpdateDatasetRequest, want map[string]any) map[string]any {
		t.Helper()
		if _, code, err := svc.UpdateDataset(ctx, tagKB, "owner", req, nil); err != nil || code != 0 {
			t.Fatalf("save: %d %v", code, err)
		}
		got := read()
		for k, v := range want {
			if !reflect.DeepEqual(got[k], v) {
				t.Fatalf("lost %s want %v got %v", k, v, got[k])
			}
		}
		return got
	}
	builtin, canvas, method := 1, 2, "naive"
	update(coresvc.UpdateDatasetRequest{ParseType: &canvas, PipelineID: &id, ParserConfig: active}, active)
	saved := update(coresvc.UpdateDatasetRequest{ParserConfig: parser}, active)
	if saved["read"].(map[string]any)["pdf"].(map[string]any)["remove_toc"] != true {
		t.Fatalf("node edit lost: %v", saved)
	}
	update(coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"enable_metadata": false}}, map[string]any{"enable_metadata": false, "metadata": active["metadata"], "built_in_metadata": active["built_in_metadata"]})
	update(coresvc.UpdateDatasetRequest{ParserConfig: clear}, clear)
	update(coresvc.UpdateDatasetRequest{ParseType: &builtin, ParserID: &method}, clear)
	update(coresvc.UpdateDatasetRequest{ParseType: &canvas, PipelineID: &id}, clear)
	before := read()
	if _, code, err := svc.UpdateDataset(ctx, tagKB, "foreign", coresvc.UpdateDatasetRequest{ParserConfig: active}, nil); err == nil || code == 0 || !reflect.DeepEqual(read(), before) {
		t.Fatalf("foreign metadata update changed state: %d %v", code, err)
	}
	var unchanged bool
	raw, err := json.Marshal(graph)
	if err != nil {
		t.Fatal(err)
	}
	if err = f.Read.QueryRowContext(ctx, "SELECT dsl=$1::jsonb FROM t_ai_user_canvases WHERE id=$2", string(raw), id).Scan(&unchanged); err != nil || !unchanged {
		t.Fatal("canvas changed", err)
	}
}
