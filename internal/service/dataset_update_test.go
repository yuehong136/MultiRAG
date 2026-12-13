package service

import (
	"multirag/internal/dao"
	"multirag/internal/entity"
	"testing"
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
