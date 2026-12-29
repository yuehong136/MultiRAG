package service

import (
	"context"
	"errors"
	"testing"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/ingestion/testutil"
)

type artifactReadStore struct {
	engine.DocEngine
	snapshots [][]map[string]any
}

func (s *artifactReadStore) ChunkStoreExists(context.Context, string, string) (bool, error) {
	return true, nil
}
func (s *artifactReadStore) Search(_ context.Context, query *types.SearchRequest) (*types.SearchResult, error) {
	if len(s.snapshots) == 0 || len(query.KbIDs) != 1 || query.KbIDs[0] != "kb" || query.Filter["compile_kwd"] != "skill_all" || !query.IncludeUnavailable {
		return nil, errors.New("unexpected skill scope")
	}
	rows := s.snapshots[0]
	s.snapshots = s.snapshots[1:]
	return &types.SearchResult{Total: int64(len(rows)), Chunks: rows}, nil
}

func TestArtifactSnapshotBoundaries(t *testing.T) {
	ctx := t.Context()
	a := DatasetArtifacts{kb: entity.Knowledgebase{ID: "kb", TenantID: "tenant"}, docs: map[string]entity.Document{"doc": {ID: "doc"}}}
	row := func(id, key string, parents, children []string) map[string]any {
		return map[string]any{"id": id, "kb_id": "kb", "tenant_id": "tenant", "kwd": key, "compile_kwd": "skill_all", "source_doc_ids": []string{"doc"}, "inlinks_kwd": parents, "outlinks_kwd": children}
	}
	wrong := row("1", "root", nil, nil)
	wrong["tenant_id"] = "foreign"
	for _, bad := range [][]map[string]any{
		{wrong},
		{row("1", "root", nil, nil), row("2", "root", nil, nil)},
		{row("1", "root", nil, []string{"missing"})},
		{row("1", "a", []string{"b"}, []string{"b"}), row("2", "b", []string{"a"}, []string{"a"})},
	} {
		a.store = &artifactReadStore{snapshots: [][]map[string]any{bad}}
		if _, err := a.skillSnapshot(ctx); err == nil {
			t.Fatal("invalid skill tree accepted")
		}
	}
	a.store = &artifactReadStore{snapshots: [][]map[string]any{{row("v1", "root", nil, nil)}, {row("v2", "root", nil, nil)}}}
	var status *CompilationError
	if result, err := a.Skills(ctx, "", false, false); !errors.As(err, &status) || status.Status != 409 || result != nil {
		t.Fatal("stale skill", result, err)
	}
}

func TestArtifactCanvasBindings(t *testing.T) {
	db := testutil.SetupTestDB(t, &entity.UserCanvas{}, &entity.CompilationTemplateGroup{})
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	id, done := "flow", "3"
	doc := entity.Document{ID: "doc", PipelineID: &id, Run: &done, ParserConfig: entity.JSONMap{}}
	a := DatasetArtifacts{kb: entity.Knowledgebase{TenantID: "t"}, user: "member", docs: map[string]entity.Document{doc.ID: doc}, db: db}
	if err := db.Create(&entity.CompilationTemplateGroup{ID: "g", TenantID: "t", Name: "Test", Templates: entity.JSONSlice{map[string]any{"id": "x", "name": "Visible graph", "kind": "knowledge_graph"}}}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.UserCanvas{ID: id, UserID: "t", CanvasCategory: "dataflow_canvas", Permission: "me", DSL: entity.JSONMap{"components": map[string]any{"c": map[string]any{"obj": map[string]any{"component_name": "Compiler", "params": map[string]any{"compilation_template_group_id": "g"}}}}}}).Error; err != nil {
		t.Fatal(err)
	}
	check := func(expected bool) {
		t.Helper()
		b, err := a.bindings()
		if err != nil || b.selected[doc.ID]["x"] != expected {
			t.Fatal(expected, b, err)
		}
	}
	check(false)
	if err := db.Model(&entity.UserCanvas{}).Where("id=?", id).Update("permission", "team").Error; err != nil {
		t.Fatal(err)
	}
	check(true)
	doc.ParserConfig["c"] = map[string]any{"compilation_template_group_ids": []string{"g"}}
	check(false)
}
