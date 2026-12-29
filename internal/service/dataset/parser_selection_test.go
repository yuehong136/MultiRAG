package dataset

import (
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func TestParserSelectionPreservesLegacyDataset(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	svc := NewDatasetService()
	for _, req := range []coresvc.CreateDatasetRequest{
		{ParserID: new("book")}, {PipelineID: new("")}, {ParseType: new(1)}, {ParseType: new(2)},
		{ParseType: new(1), ParserID: new("tag")}, {ParserConfig: map[string]any{"ext": map[string]any{"parser_id": "naive"}}},
		{ParseType: new(1), ParserID: new(" ")}, {ParseType: new(2), PipelineID: new(" ")},
	} {
		req.Name = "invalid selection"
		if _, code, err := svc.CreateDataset(t.Context(), &req, "owner"); code != common.CodeDataError || err == nil {
			t.Fatalf("accepted %v: %d %v", req, code, err)
		}
	}
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_knowledgebases WHERE name='invalid selection'").Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
	if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", tagKB).Updates(map[string]any{"parser_id": "tag", "parser_config": entity.JSONMap{"legacy": true}}).Error; err != nil {
		t.Fatal(err)
	}
	update := func(user string, req coresvc.UpdateDatasetRequest, ok bool) {
		t.Helper()
		_, code, err := svc.UpdateDataset(t.Context(), tagKB, user, req, nil)
		if ok != (code == 0 && err == nil) || !ok && (code == 0 || err == nil) {
			t.Fatal(req, code, err)
		}
	}
	update("owner", coresvc.UpdateDatasetRequest{Description: new("retained")}, true)
	update("owner", coresvc.UpdateDatasetRequest{ParseType: new(1), ParserID: new("tag")}, false)
	change := coresvc.UpdateDatasetRequest{ParseType: new(1), ParserID: new("book"), PipelineID: new("stale")}
	update("foreign", change, false)
	var id string
	check := func(want string, legacy bool) {
		t.Helper()
		var saved, unbound bool
		if err := f.Read.QueryRow("SELECT parser_id, parser_config ? 'legacy', pipeline_id IS NULL FROM t_ai_knowledgebases WHERE id=$1 AND description='retained'", tagKB).Scan(&id, &saved, &unbound); err != nil || id != want || saved != legacy || !unbound {
			t.Fatal(id, saved, unbound, err)
		}
	}
	check("tag", true)
	update("owner", change, true)
	check("book", false)
}

func TestDatasetPipelineSelectedPages(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	id := "12341234123412341234123412341234"
	dsl := entity.JSONMap{"components": map[string]any{
		"File": map[string]any{"obj": map[string]any{"component_name": "File", "params": map[string]any{}}, "downstream": []string{"read"}},
		"read": map[string]any{"obj": map[string]any{"component_name": "Parser", "params": map[string]any{"setups": map[string]any{"pdf": map[string]any{"output_format": "json", "parse_method": "plain_text"}}}}},
	}}
	if err := f.DB.Create(&entity.UserCanvas{ID: id, UserID: "owner", CanvasCategory: "dataflow_canvas", DSL: dsl}).Error; err != nil {
		t.Fatal(err)
	}
	config := func(pages any) map[string]any {
		return map[string]any{"read": map[string]any{"pdf": map[string]any{"pages": pages}}}
	}
	svc := NewDatasetService()
	req := &coresvc.CreateDatasetRequest{Name: "pages-snapshot", ParseType: new(2), PipelineID: &id, ParserConfig: config([][]int{{4, 4}, {1, 2}, {2, 2}})}
	obj, code, err := svc.CreateDataset(t.Context(), req, "owner")
	if err != nil || code != 0 {
		t.Fatal(code, err)
	}
	kb := obj["id"].(string)
	check := func(want string) {
		t.Helper()
		var ok bool
		if err := f.Read.QueryRow("SELECT parser_config#>'{read,pdf,pages}'=$2::jsonb AND parser_config#>>'{read,pdf,parse_method}'='plain_text' FROM t_ai_knowledgebases WHERE id=$1", kb, want).Scan(&ok); err != nil || !ok {
			t.Fatal(want, err)
		}
	}
	check("[[1,2],[4,4]]")
	update := func(pages any, valid bool) {
		t.Helper()
		_, code, err := svc.UpdateDataset(t.Context(), kb, "owner", coresvc.UpdateDatasetRequest{ParserConfig: config(pages)}, nil)
		if valid && (code != 0 || err != nil) || !valid && (code != common.CodeDataError || err == nil) {
			t.Fatal(code, err)
		}
	}
	update([][]int{{3, 4}, {1, 2}}, true)
	check("[[1,4]]")
	update([][]int{{7, 8}, {3, 2}}, false)
	check("[[1,4]]")
	update([]any{}, true)
	check("[]")
	req.Name = "rejected-page-create"
	req.ParserConfig = config([]any{[]any{0, 1}})
	if _, code, err := svc.CreateDataset(t.Context(), req, "owner"); code != common.CodeDataError || err == nil {
		t.Fatal(code, err)
	}
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_knowledgebases WHERE name=$1", req.Name).Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
}
