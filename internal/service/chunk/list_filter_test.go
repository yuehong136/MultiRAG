package chunk

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/service"
)

const listDatasetID = "0123456789abcdef0123456789abcdef"

type listChunkStore struct {
	engine.DocEngine
	kind     engine.EngineType
	searches []*types.SearchRequest
	page     *types.SearchResult
	ids      []string
	row      any
	failure  error
}

func (s *listChunkStore) Type() string { return string(s.kind) }

func (s *listChunkStore) Search(_ context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	s.searches = append(s.searches, req)
	return s.page, s.failure
}

func (s *listChunkStore) GetChunkForManagement(_ context.Context, index, id string, datasets []string) (any, error) {
	if index != "multirag_tenant" || !reflect.DeepEqual(datasets, []string{listDatasetID}) {
		return nil, errors.New("unexpected chunk scope")
	}
	s.ids = append(s.ids, id)
	return s.row, s.failure
}

func setupChunkList(t *testing.T) (*ChunkService, *listChunkStore) {
	t.Helper()
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	pool.SetMaxOpenConns(1)
	previous := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = previous; pool.Close() })
	for _, query := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text,tenant_id text,status text,created_by text,permission text)",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,role text,status text)",
		"CREATE TABLE t_ai_documents(id text,kb_id text,status text,parser_id text,token_num integer,chunk_num integer)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','actor','owner','1'),('tenant','inactive','normal','0')",
		"INSERT INTO t_ai_knowledgebases VALUES('" + listDatasetID + "','tenant','1','actor','team')",
		"INSERT INTO t_ai_documents VALUES('doc','" + listDatasetID + "','1','manual',123,5),('other','foreign','1','manual',8,1),('deleted','" + listDatasetID + "','2','manual',0,0)",
	} {
		if err := db.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	store := &listChunkStore{kind: engine.EngineElasticsearch}
	return &ChunkService{docEngine: store, kbDAO: dao.NewKnowledgebaseDAO()}, store
}

func listedRow(id string) map[string]any {
	return map[string]any{
		"id": id, "chunk_id": "stale", "extra": "private", "kb_id": []string{listDatasetID}, "doc_id": "doc",
		"content_with_weight": "body", "available_int": int32(0),
		"important_keywords": "raw,field", "important_kwd": []string{"decoded"}, "questions": "first\nsecond",
		"img_id": "img", "position_int": [][]int{{1, 2, 3, 4, 5}},
		"vector": []int{4}, "q_2_vec": []int{1, 2}, "a_sm_tks": "private", "content_tks_extra": "private",
	}
}

func TestChunkListExactIDAndPagination(t *testing.T) {
	s, store := setupChunkList(t)
	store.page = &types.SearchResult{Total: 5, Chunks: []map[string]any{listedRow("first")}}
	store.row = listedRow("last")
	page, size, available := 9, 1, 1
	req := &service.ListChunksRequest{DatasetID: listDatasetID, DocID: "doc", Size: &size}
	check := func(wantID string, total int64) {
		t.Helper()
		got, err := s.List(t.Context(), req, "actor")
		if err != nil || got.Total != total || len(got.Chunks) != 1 {
			t.Fatalf("result=%+v err=%v", got, err)
		}
		for field, want := range map[string]any{"id": "doc", "dataset_id": listDatasetID, "chunk_method": "manual", "token_count": int64(123), "chunk_count": int64(5), "run": nil} {
			if value, ok := got.Doc[field]; !ok || value != want {
				t.Fatalf("doc.%s=%v want %v", field, value, want)
			}
		}
		for _, field := range []string{"kb_id", "parser_id", "token_num", "chunk_num"} {
			if _, present := got.Doc[field]; present {
				t.Fatal("raw document key", field)
			}
		}
		row := got.Chunks[0]
		for field, want := range map[string]any{
			"id": wantID, "document_id": "doc", "dataset_id": listDatasetID,
			"content": "body", "available": false,
			"doc_type_kwd": "text", "image_id": "img", "positions": [][]int{{1, 2, 3, 4, 5}},
			"important_keywords": []string{"decoded"},
			"questions":          []string{"first", "second"},
		} {
			if !reflect.DeepEqual(row[field], want) {
				t.Fatalf("chunk.%s=%#v want %#v", field, row[field], want)
			}
		}
		for _, key := range []string{"vector", "q_2_vec", "a_sm_tks", "content_tks_extra", "compile_kwd", "extra", "chunk_id", "content_with_weight", "doc_id", "important_kwd", "question_kwd", "img_id", "available_int", "position_int"} {
			if _, ok := row[key]; ok {
				t.Fatalf("private field %s returned", key)
			}
		}
	}
	check("first", 5)
	initial := store.searches[0]
	if initial.Offset != 0 || initial.Limit != 1 || !initial.IncludeUnavailable ||
		!reflect.DeepEqual(initial.IndexNames, []string{"multirag_tenant"}) || !reflect.DeepEqual(initial.KbIDs, []string{listDatasetID}) ||
		!reflect.DeepEqual(initial.Filter, map[string]any{"doc_id": "doc", "must_not": map[string]any{"exists": "compile_kwd"}}) {
		t.Fatal(initial)
	}
	req.Page, req.Keywords, req.AvailableInt, req.ChunkID = &page, "not-in-content", &available, "last"
	check("last", 1)
	if len(store.searches) != 1 || !reflect.DeepEqual(store.ids, []string{"last"}) {
		t.Fatal("exact ID must bypass search and use one management lookup")
	}
	req.ChunkID = ""
	store.page = &types.SearchResult{Total: 0}
	for _, kind := range []engine.EngineType{engine.EngineElasticsearch, engine.EngineInfinity} {
		store.kind = kind
		result, err := s.List(t.Context(), req, "actor")
		if err != nil || result.Total != 0 || result.Chunks == nil || len(result.Chunks) != 0 {
			t.Fatal(result, err)
		}
		filtered := store.searches[len(store.searches)-1]
		wantFilter := map[string]any{"doc_id": "doc", "available_int": 1, "must_not": map[string]any{"exists": "compile_kwd"}}
		if filtered.Offset != 8 || filtered.Limit != 1 || !reflect.DeepEqual(filtered.Filter, wantFilter) || len(filtered.MatchExprs) != 1 {
			t.Fatal(filtered)
		}
		match, ok := filtered.MatchExprs[0].(*types.MatchTextExpr)
		if !ok || match.MatchingText != req.Keywords || !reflect.DeepEqual(match.Fields, []string{"content_ltks", "content_sm_ltks"}) {
			t.Fatalf("%s keyword search: %+v", kind, filtered.MatchExprs)
		}
	}
}

func TestChunkListAndGetKeepScalarDocumentType(t *testing.T) {
	s, store := setupChunkList(t)
	for _, tc := range []struct {
		value any
		want  string
	}{{nil, "text"}, {[]string{"image"}, "text"}, {123, "text"}, {"", ""}, {"image", "image"}, {"table", "table"}, {"a###b", "a###b"}} {
		row := listedRow("target")
		row["doc_type_kwd"] = tc.value
		store.row = row
		got, err := s.Get(t.Context(), &service.GetChunkRequest{DatasetID: listDatasetID, DocumentID: "doc", ChunkID: "target"}, "actor")
		if err != nil || got.Chunk["doc_type_kwd"] != tc.want {
			t.Fatalf("get type for %#v: %+v %v", tc.value, got, err)
		}
		listed, err := s.List(t.Context(), &service.ListChunksRequest{DatasetID: listDatasetID, DocID: "doc", ChunkID: "target"}, "actor")
		if err != nil || len(listed.Chunks) != 1 || listed.Chunks[0]["doc_type_kwd"] != tc.want {
			t.Fatalf("list type for %#v: %+v %v", tc.value, listed, err)
		}
	}
}

func TestChunkListOptionalFields(t *testing.T) {
	row := map[string]any{"id": "one", "doc_id": "doc", "content": "plain", "important_keywords": "a,b", "available_int": nil}
	got, err := formatListedChunk(row, listDatasetID, "doc")
	if err != nil || got["available"] != true || got["content"] != "plain" || !reflect.DeepEqual(got["important_keywords"], []string{"a", "b"}) || got["questions"] == nil || got["positions"] == nil {
		t.Fatal(got, err)
	}
	row["available_int"] = "invalid"
	if got, err := formatListedChunk(row, listDatasetID, "doc"); err == nil || got != nil {
		t.Fatal("invalid availability exposed", got, err)
	}
}

func TestChunkListScopeAndMissingRows(t *testing.T) {
	s, store := setupChunkList(t)
	req := &service.ListChunksRequest{DatasetID: listDatasetID, DocID: "doc", ChunkID: "target"}
	detail := &service.GetChunkRequest{DatasetID: listDatasetID, DocumentID: "doc", ChunkID: "target"}
	for _, tc := range []struct {
		name, key string
		value     any
	}{
		{"missing", "", nil}, {"empty id", "id", ""}, {"no id", "id", nil}, {"wrong id", "id", "another"},
		{"wrong document", "doc_id", "other"}, {"wrong dataset", "kb_id", "foreign"}, {"multiple datasets", "kb_id", []string{listDatasetID, "foreign"}},
		{"compiled", "compile_kwd", "wiki"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			row := listedRow("target")
			if tc.key == "" {
				row = nil
			} else {
				row[tc.key] = tc.value
			}
			store.row = row
			if result, err := s.List(t.Context(), req, "actor"); result != nil || !errors.Is(err, service.ErrListedChunkNotFound) {
				t.Fatal(result, err)
			}
			if result, err := s.Get(t.Context(), detail, "actor"); result != nil || !errors.Is(err, service.ErrChunkNotFound) {
				t.Fatal(result, err)
			}
			if tc.name != "wrong id" {
				store.page = &types.SearchResult{Total: 2, Chunks: []map[string]any{listedRow("ok"), row}}
				page := *req
				page.ChunkID = ""
				if result, err := s.List(t.Context(), &page, "actor"); result != nil || !errors.Is(err, service.ErrChunkNotFound) {
					t.Fatal(result, err)
				}
			}
		})
	}
	store.row = nil
	store.failure = errors.New("transport failed")
	if result, err := s.List(t.Context(), req, "actor"); result != nil || !errors.Is(err, store.failure) {
		t.Fatal(result, err)
	}
}

func TestChunkListRejectsUnauthorizedBeforeStorage(t *testing.T) {
	s, store := setupChunkList(t)
	for _, tc := range []struct {
		actor, dataset, doc string
		want                error
	}{
		{"outsider", listDatasetID, "doc", service.ErrDatasetAccessDenied},
		{"inactive", listDatasetID, "doc", service.ErrDatasetAccessDenied},
		{"actor", "ffffffffffffffffffffffffffffffff", "doc", service.ErrDatasetAccessDenied},
		{"actor", listDatasetID, "other", service.ErrChunkNotFound},
		{"actor", listDatasetID, "deleted", service.ErrChunkNotFound},
	} {
		for _, id := range []string{"", "target"} {
			req := &service.ListChunksRequest{DatasetID: tc.dataset, DocID: tc.doc, ChunkID: id}
			if got, err := s.List(t.Context(), req, tc.actor); got != nil || !errors.Is(err, tc.want) {
				t.Fatal(tc, got, err)
			}
		}
		if got, err := s.Get(t.Context(), &service.GetChunkRequest{DatasetID: tc.dataset, DocumentID: tc.doc, ChunkID: "target"}, tc.actor); got != nil || !errors.Is(err, tc.want) {
			t.Fatal(tc, got, err)
		}
	}
	if len(store.searches) != 0 || len(store.ids) != 0 {
		t.Fatal("unauthorized request reached storage")
	}
}

func TestChunkListKeywordWindowAndWeightedText(t *testing.T) {
	svc, store := setupChunkList(t)
	row := listedRow("last")
	row["content"] = "unweighted"
	store.page = &types.SearchResult{Total: 8, Chunks: []map[string]any{row}}
	page, size := 2, 5
	req := &service.ListChunksRequest{DatasetID: listDatasetID, DocID: "doc", Page: &page, Size: &size, Keywords: "  padded query\t"}
	for _, kind := range []engine.EngineType{engine.EngineElasticsearch, engine.EngineInfinity} {
		store.kind = kind
		result, err := svc.List(t.Context(), req, "actor")
		if err != nil || result.Total != 8 || len(result.Chunks) != 1 {
			t.Fatalf("list %s: %+v %v", kind, result, err)
		}
		got := result.Chunks[0]
		if got["content"] != "body" || got["content_with_weight"] != nil || got["image_id"] != "img" || !reflect.DeepEqual(got["positions"], row["position_int"]) {
			t.Fatalf("projection %s: %+v", kind, got)
		}
		search := store.searches[len(store.searches)-1]
		if search.Offset != 5 || search.Limit != 5 || len(search.MatchExprs) != 1 || search.Filter["doc_id"] != "doc" || !reflect.DeepEqual(search.KbIDs, []string{listDatasetID}) {
			t.Fatalf("window: %+v", search)
		}
		match, ok := search.MatchExprs[0].(*types.MatchTextExpr)
		if !ok || match.MatchingText != "padded query" || match.TopN != 10 {
			t.Fatalf("match: %+v", search.MatchExprs)
		}
		if (match.ExtraOptions["filter_only"] == true) != (kind == engine.EngineInfinity) {
			t.Fatalf("unexpected list match mode for %s: %v", kind, match.ExtraOptions)
		}
		blank := *req
		blank.Keywords = " \t\n "
		if _, err := svc.List(t.Context(), &blank, "actor"); err != nil || len(store.searches[len(store.searches)-1].MatchExprs) != 0 {
			t.Fatal("whitespace query must retain normal pagination", err)
		}
	}
}

func TestChunkListSortsDocumentPositionsOnlyWithoutKeywords(t *testing.T) {
	for _, kind := range []engine.EngineType{engine.EngineElasticsearch, engine.EngineInfinity} {
		t.Run(string(kind), func(t *testing.T) {
			svc, store := setupChunkList(t)
			store.kind = kind
			store.page = &types.SearchResult{Total: 8, Chunks: []map[string]any{listedRow("last")}}
			order := []types.OrderByField{
				{Field: "chunk_order_int", Type: types.SortAsc},
				{Field: "page_num_int", Type: types.SortAsc},
				{Field: "top_int", Type: types.SortAsc},
				{Field: "create_timestamp_flt", Type: types.SortDesc},
			}
			var keywordOrder *types.OrderByExpr
			if kind == engine.EngineInfinity {
				order = append(order, types.OrderByField{Field: "id", Type: types.SortAsc})
				keywordOrder = (&types.OrderByExpr{}).Asc("id")
			}
			size := 5
			for _, page := range []int{1, 2} {
				for _, query := range []string{"", " \t\n", "  title  "} {
					req := &service.ListChunksRequest{DatasetID: listDatasetID, DocID: "doc", Page: &page, Size: &size, Keywords: query}
					if _, err := svc.List(t.Context(), req, "actor"); err != nil {
						t.Fatal(err)
					}
					got := store.searches[len(store.searches)-1]
					if got.Limit != size || got.Offset != size*(page-1) {
						t.Fatalf("page %d, query %q: unexpected window %+v", page, query, got)
					}
					want := &types.OrderByExpr{Fields: order}
					if query == "  title  " {
						want = keywordOrder
						if len(got.MatchExprs) != 1 {
							t.Fatalf("missing keyword match: %+v", got)
						}
						match, ok := got.MatchExprs[0].(*types.MatchTextExpr)
						if !ok || match.MatchingText != "title" || match.TopN != page*size || (match.ExtraOptions["filter_only"] == true) != (kind == engine.EngineInfinity) {
							t.Fatalf("invalid keyword pagination: %+v", match)
						}
					} else if len(got.MatchExprs) != 0 {
						t.Fatalf("unexpected keyword match: %+v", got.MatchExprs)
					}
					if !reflect.DeepEqual(got.OrderBy, want) {
						t.Fatalf("page %d, query %q: got order %+v, want %+v", page, query, got.OrderBy, want)
					}
				}
			}
		})
	}
}

func TestChunkListDocumentStatus(t *testing.T) {
	svc, store := setupChunkList(t)
	store.page = &types.SearchResult{Total: 1, Chunks: []map[string]any{listedRow("row")}}
	if err := dao.DB.Exec("ALTER TABLE t_ai_documents ADD COLUMN run text").Error; err != nil {
		t.Fatal(err)
	}
	for raw, want := range map[string]string{"0": "UNSTART", "1": "RUNNING", "2": "CANCEL", "3": "DONE", "4": "FAIL", "future": "future"} {
		if err := dao.DB.Exec("UPDATE t_ai_documents SET run=? WHERE id='doc'", raw).Error; err != nil {
			t.Fatal(err)
		}
		got, err := svc.List(t.Context(), &service.ListChunksRequest{DatasetID: listDatasetID, DocID: "doc"}, "actor")
		if err != nil || got.Doc["run"] != want {
			t.Fatal(raw, want, got, err)
		}
	}
}
