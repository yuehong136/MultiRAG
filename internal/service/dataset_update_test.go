package service

import (
	"multirag/internal/dao"
	"multirag/internal/entity"
	"testing"
	"time"
)

func TestDatasetUpdateExtensionPrecedence(t *testing.T) {
	zero := float64(0)
	got, err := normalizeDatasetUpdateExt(UpdateDatasetRequest{VectorSimilarityWeight: &zero, Ext: map[string]any{"vector_similarity_weight": 0.7, "similarity_threshold": 0.2}})
	if err != nil || got.VectorSimilarityWeight == nil || *got.VectorSimilarityWeight != 0 || got.SimilarityThreshold == nil || *got.SimilarityThreshold != 0.2 {
		t.Fatal(got, err)
	}
}
func TestDatasetUpdateParentChildConfig(t *testing.T) {
	config := normalizeDatasetUpdateParserConfig(map[string]any{"parent_child": map[string]any{"use_parent_child": true}, "ext": map[string]any{"delimiter": "abc"}})
	if config["children_delimiter"] != "\n" || config["enable_children"] != true || config["delimiter"] != "abc" || config["ext"] != nil {
		t.Fatal(config)
	}
	disabled := normalizeDatasetUpdateParserConfig(map[string]any{"parent_child": map[string]any{"use_parent_child": false}})
	if disabled["enable_children"] != false || disabled["children_delimiter"] != "" || len(disabled["parent_child"].(map[string]any)) != 0 {
		t.Fatal(disabled)
	}
}

func TestDatasetServiceGetDatasetReturnsEmptyConnectorList(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Document{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	if got := datasetConnectorsOrEmpty(nil); got == nil || len(got) != 0 {
		t.Fatal("nil connector projection")
	}
	s := NewDatasetService()
	ctx := t.Context()
	check := func(row map[string]any, want int) {
		t.Helper()
		links, ok := row["connectors"].([]*dao.ConnectorDatasetListItem)
		if !ok || links == nil || len(links) != want || want > 0 && (links[0].ID != "source" || links[0].AutoParse != "0") {
			t.Fatal("connector projection", links)
		}
	}
	read := func(want int) {
		t.Helper()
		row, code, err := s.GetDataset(ctx, tagUUID, "owner")
		if err != nil || code != 0 {
			t.Fatal(code, err)
		}
		check(row, want)
	}
	update := func(want int, connectors *[]DatasetConnectorRequest) {
		t.Helper()
		description := "saved"
		row, code, err := s.UpdateDataset(ctx, tagKB, "owner", UpdateDatasetRequest{Description: &description, Connectors: connectors}, nil)
		if err != nil || code != 0 {
			t.Fatal(code, err)
		}
		check(row, want)
		var n int
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_connector2kb WHERE kb_id=$1", tagKB).Scan(&n); err != nil || n != want {
			t.Fatal(n, err)
		}
		read(want)
	}
	read(0)
	update(0, nil)
	if err := f.DB.Create(&entity.Connector{ID: "source", TenantID: "owner", Name: "Source", Source: "s3", InputType: "poll", Config: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	update(1, &[]DatasetConnectorRequest{{ID: "source", AutoParse: "0"}})
	update(1, nil)
	update(0, &[]DatasetConnectorRequest{})
}

func TestDatasetCompilationTimesAndDocumentDefaults(t *testing.T) {
	f := datasetScratch(t)
	models := []any{&entity.Knowledgebase{}, &entity.Document{}, &entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}}
	if err := f.DB.AutoMigrate(models...); err != nil {
		t.Fatal(err)
	}
	artifact, skill := "artifact-1", "skill-1"
	finished := time.Date(2026, 4, 30, 23, 59, 59, 123456000, time.UTC)
	if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", tagKB).Updates(map[string]any{
		"artifact_task_id": artifact, "artifact_task_finish_at": finished, "skill_task_id": skill, "skill_task_finish_at": nil,
	}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"prior", "idle"} {
		if err := f.DB.Create(&entity.Document{ID: id, KbID: tagKB, ParserID: "naive", CreatedBy: "owner", ParserConfig: entity.JSONMap{}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.DB.Model(&entity.Document{}).Where("id='prior'").Updates(map[string]any{"content_hash": "prior-hash", "run": "3", "status": "0"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.AutoMigrate(&entity.Document{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	for id, want := range map[string][3]string{"prior": {"prior-hash", "3", "0"}, "idle": {"", "0", "1"}} {
		var got [3]string
		if err := f.Read.QueryRow("SELECT content_hash,run,status FROM t_ai_documents WHERE id=$1", id).Scan(&got[0], &got[1], &got[2]); err != nil || got != want {
			t.Fatal(id, got, err)
		}
	}
	var completion string
	if err := f.Read.QueryRow("SELECT artifact_task_finish_at::text FROM t_ai_knowledgebases WHERE id=$1", tagKB).Scan(&completion); err != nil || completion != "2026-04-30 23:59:59.123456" {
		t.Fatal("compilation wall time changed", completion, err)
	}
	row, code, err := NewDatasetService().GetDataset(t.Context(), tagUUID, "owner")
	if err != nil || code != 0 || row["language"] != "English" || row["artifact_task_id"] != artifact || row["skill_task_id"] != skill || row["artifact_task_finish_at"] != "2026-04-30 23:59:59" {
		t.Fatal(code, err, row)
	}
	if _, ok := row["skill_task_finish_at"]; ok {
		t.Fatal("pending skill has a completion time")
	}
	detail, err := (&dao.KnowledgebaseDAO{}).GetDetail(tagKB)
	if err != nil || detail.ArtifactTaskID == nil || *detail.ArtifactTaskID != artifact || detail.SkillTaskID == nil || *detail.SkillTaskID != skill || detail.ArtifactTaskFinishAt == nil || detail.SkillTaskFinishAt != nil {
		t.Fatal("joined task projection", err)
	}
}
