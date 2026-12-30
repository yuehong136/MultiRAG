package dataset

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

const (
	tagKB    = "123e4567e89b12d3a456426614174000"
	tagUUID  = "123e4567-e89b-12d3-a456-426614174000"
	teamKB   = "223e4567e89b42d3a456426614174001"
	otherKB  = "323e4567e89b42d3a456426614174002"
	emptyKB  = "423e4567e89b42d3a456426614174003"
	deniedKB = "523e4567e89b42d3a456426614174004"
)

func datasetScratch(t *testing.T) *scratch.Services {
	t.Helper()
	f := scratch.New(t)
	old := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = old })
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, owner := range []string{"owner", "team", "foreign"} {
		if err := f.DB.Create(&entity.Tenant{ID: owner, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if owner != "foreign" {
			if err := f.DB.Create(&entity.UserTenant{ID: owner, UserID: "owner", TenantID: owner, Role: "normal", Status: &active}).Error; err != nil {
				t.Fatal(err)
			}
		}
	}
	for _, kb := range []entity.Knowledgebase{
		{ID: tagKB, TenantID: "owner", DocNum: 1}, {ID: teamKB, TenantID: "team", DocNum: 1},
		{ID: otherKB, TenantID: "owner", DocNum: 1}, {ID: emptyKB, TenantID: "owner", DocNum: 0},
		{ID: deniedKB, TenantID: "foreign", DocNum: 1},
	} {
		kb.Name, kb.Status, kb.CreatedBy, kb.Permission = kb.ID, &active, kb.TenantID, "team"
		kb.ParserID, kb.ParserConfig = "naive", entity.JSONMap{}
		if err := f.DB.Create(&kb).Error; err != nil {
			t.Fatal(err)
		}
	}
	return f
}

type aggregateTagsMockEngine struct {
	engine.DocEngine
	requests  []*types.SearchRequest
	searchErr error
	rows      map[string][]map[string]any
}

func (e *aggregateTagsMockEngine) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	e.requests = append(e.requests, req)
	if e.searchErr != nil {
		return nil, e.searchErr
	}
	rows := e.rows[req.IndexNames[0]]
	return &types.SearchResult{Total: int64(len(rows)), Chunks: rows[req.Offset:min(req.Offset+req.Limit, len(rows))]}, nil
}

func tagTestStore(t *testing.T, f *scratch.Services) *aggregateTagsMockEngine {
	t.Helper()
	es, err := elasticsearch.NewEngine(f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { es.Close() })
	return &aggregateTagsMockEngine{DocEngine: es, rows: make(map[string][]map[string]any)}
}

func TestDatasetServiceAggregateTags(t *testing.T) {
	f := datasetScratch(t)
	s := NewDatasetService()
	store := tagTestStore(t, f)
	for i := range 10001 {
		store.rows["multirag_owner"] = append(store.rows["multirag_owner"], map[string]any{"id": fmt.Sprint(i), "kb_id": tagKB, "tag_kwd": "finance"})
	}
	store.rows["multirag_owner"] = append(store.rows["multirag_owner"], map[string]any{"id": "0", "kb_id": otherKB, "tag_kwd": "finance###urgent"})
	store.rows["multirag_team"] = []map[string]any{{"id": "0", "kb_id": teamKB, "tag_kwd": []string{"urgent", "internal"}}}
	ctx := t.Context()
	for _, ids := range [][]string{{tagKB, deniedKB}, {tagKB, strings.Repeat("0", 32)}, {tagKB, "bad"}, nil, {" "}} {
		if _, code, err := s.AggregateTags(ctx, ids, "owner", store); err == nil || code == 0 || len(store.requests) != 0 {
			t.Fatalf("unauthorized or invalid selection %v reached store", ids)
		}
	}
	if data, code, err := s.AggregateTags(ctx, []string{emptyKB}, "owner", store); err != nil || code != 0 || len(data) != 0 || len(store.requests) != 0 {
		t.Fatal(data, code, err)
	}
	if _, code, err := s.AggregateTags(ctx, []string{tagKB}, "owner", nil); err == nil || code != common.CodeServerError {
		t.Fatal(code, err)
	}
	got, code, err := s.AggregateTags(ctx, []string{tagUUID, tagKB, teamKB, otherKB, emptyKB}, "owner", store)
	want := []map[string]any{{"value": "finance", "count": 10002}, {"value": "internal", "count": 1}, {"value": "urgent", "count": 2}}
	if err != nil || code != 0 || !reflect.DeepEqual(got, want) || len(store.requests) != 3 {
		t.Fatal(got, code, err, store.requests)
	}
	offsets := map[string][]int{}
	for _, req := range store.requests {
		idx := req.IndexNames[0]
		offsets[idx] = append(offsets[idx], req.Offset)
		ids := []string{tagKB, otherKB}
		if idx == "multirag_team" {
			ids = []string{teamKB}
		}
		if len(req.IndexNames) != 1 || !reflect.DeepEqual(req.KbIDs, ids) || req.Limit != 10000 || !reflect.DeepEqual(req.SelectFields, []string{"id", "kb_id", "tag_kwd"}) {
			t.Fatalf("unexpected search scope %+v", req)
		}
	}
	if !reflect.DeepEqual(offsets, map[string][]int{"multirag_owner": {0, 10000}, "multirag_team": {0}}) {
		t.Fatal(offsets)
	}
	store.rows["multirag_owner"][0]["kb_id"] = deniedKB
	if _, code, err := s.AggregateTags(ctx, []string{tagKB}, "owner", store); err == nil || code != common.CodeServerError {
		t.Fatal("unexpected dataset returned by store", code, err)
	}
	store.searchErr = errors.New("boom")
	if _, code, err := s.AggregateTags(ctx, []string{tagKB}, "owner", store); !errors.Is(err, store.searchErr) || code != common.CodeServerError {
		t.Fatal(code, err)
	}
}
