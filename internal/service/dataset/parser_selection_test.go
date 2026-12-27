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
		{ParseType: new(1), ParserID: new("tag")}, {Ext: map[string]any{"parser_id": "naive"}},
		{ParseType: new(1), ParserID: new(" ")}, {ParseType: new(2), PipelineID: new(" ")},
	} {
		req.Name = "invalid selection"
		if _, code, err := svc.CreateDataset(&req, "owner"); code != common.CodeDataError || err == nil {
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
