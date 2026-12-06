//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package service

import (
	"context"
	"errors"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity/models"
)

func TestGetFloat(t *testing.T) {
	tests := []struct {
		name string
		m    map[string]interface{}
		key  string
		want float64
	}{
		{"present", map[string]interface{}{"score": 3.5}, "score", 3.5},
		{"missing", map[string]interface{}{}, "score", 0},
		{"wrong type", map[string]interface{}{"score": "3.5"}, "score", 0},
		{"nil value", map[string]interface{}{"score": nil}, "score", 0},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := getFloat(tt.m, tt.key); got != tt.want {
				t.Errorf("getFloat() = %v, want %v", got, tt.want)
			}
		})
	}
}

func TestGetStringDef(t *testing.T) {
	tests := []struct {
		name string
		m    map[string]interface{}
		key  string
		def  string
		want string
	}{
		{"present", map[string]interface{}{"name": "foo"}, "name", "default", "foo"},
		{"missing", map[string]interface{}{}, "name", "default", "default"},
		{"wrong type", map[string]interface{}{"name": 42}, "name", "default", "default"},
		{"empty string", map[string]interface{}{"name": ""}, "name", "default", ""},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := getStringDef(tt.m, tt.key, tt.def); got != tt.want {
				t.Errorf("getStringDef() = %v, want %v", got, tt.want)
			}
		})
	}
}

func TestGetSlice(t *testing.T) {
	tests := []struct {
		name string
		m    map[string]interface{}
		key  string
		want []interface{}
	}{
		{"present", map[string]interface{}{"items": []interface{}{1, 2, 3}}, "items", []interface{}{1, 2, 3}},
		{"missing", map[string]interface{}{}, "items", nil},
		{"wrong type", map[string]interface{}{"items": "not a slice"}, "items", nil},
		{"nil value", map[string]interface{}{"items": nil}, "items", nil},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := getSlice(tt.m, tt.key)
			if len(got) != len(tt.want) {
				t.Errorf("getSlice() len = %d, want %d", len(got), len(tt.want))
				return
			}
			for i := range got {
				if got[i] != tt.want[i] {
					t.Errorf("getSlice()[%d] = %v, want %v", i, got[i], tt.want[i])
				}
			}
		})
	}
}

func TestBoostSimilarity(t *testing.T) {
	cm := map[string]interface{}{"similarity": 1.0}
	boostSimilarity(cm, 0.5)
	if cm["similarity"] != 1.5 {
		t.Errorf("expected 1.5, got %v", cm["similarity"])
	}

	boostSimilarity(cm, 0.0)
	if cm["similarity"] != 1.5 {
		t.Errorf("expected 1.5 (unchanged), got %v", cm["similarity"])
	}
}

func TestTopDocFromChunks_Empty(t *testing.T) {
	docID, docMap := topDocFromChunks(nil)
	if docID != "" || docMap != nil {
		t.Errorf("expected empty, got docID=%q, map=%v", docID, docMap)
	}
}

func TestTopDocFromChunks_SingleDoc(t *testing.T) {
	chunks := []map[string]interface{}{
		map[string]interface{}{"doc_id": "doc1", "kb_id": "kb1", "similarity": 0.8},
		map[string]interface{}{"doc_id": "doc1", "kb_id": "kb1", "similarity": 0.6},
	}
	docID, docMap := topDocFromChunks(chunks)
	if docID != "doc1" {
		t.Errorf("expected doc1, got %q", docID)
	}
	if docMap["doc1"] != "kb1" {
		t.Errorf("expected kb1, got %q", docMap["doc1"])
	}
}

func TestTopDocFromChunks_MultiDoc(t *testing.T) {
	chunks := []map[string]interface{}{
		map[string]interface{}{"doc_id": "doc1", "kb_id": "kb1", "similarity": 0.3},
		map[string]interface{}{"doc_id": "doc2", "kb_id": "kb2", "similarity": 0.9},
		map[string]interface{}{"doc_id": "doc1", "kb_id": "kb1", "similarity": 0.4},
	}
	docID, docMap := topDocFromChunks(chunks)
	if docID != "doc2" {
		t.Errorf("expected doc2 (accumulated 0.9 > doc1's 0.7), got %q", docID)
	}
	if docMap["doc1"] != "kb1" {
		t.Errorf("expected kb1, got %q", docMap["doc1"])
	}
	if docMap["doc2"] != "kb2" {
		t.Errorf("expected kb2, got %q", docMap["doc2"])
	}
}

func TestTopDocFromChunks_NoDocID(t *testing.T) {
	chunks := []map[string]interface{}{
		map[string]interface{}{"similarity": 0.8},
	}
	docID, docMap := topDocFromChunks(chunks)
	if docID != "" || docMap != nil {
		t.Errorf("expected empty, got docID=%q, map=%v", docID, docMap)
	}
}

func TestParseTOCEntries_Empty(t *testing.T) {
	got := parseTOCEntries(nil)
	if len(got) != 0 {
		t.Errorf("expected 0 entries, got %d", len(got))
	}
}

func TestParseTOCEntries_SingleEntry(t *testing.T) {
	chunks := []map[string]interface{}{
		{"content_with_weight": `{"level": 1, "title": "Intro", "ids": ["c1"]}`},
	}
	got := parseTOCEntries(chunks)
	if len(got) != 1 {
		t.Fatalf("expected 1 entry, got %d", len(got))
	}
	if got[0].Level != 1 || got[0].Title != "Intro" || len(got[0].IDs) != 1 || got[0].IDs[0] != "c1" {
		t.Errorf("unexpected entry: %+v", got[0])
	}
}

func TestParseTOCEntries_MultiEntry(t *testing.T) {
	chunks := []map[string]interface{}{
		{"content_with_weight": `[
			{"level": 1, "title": "Intro", "ids": ["c1"]},
			{"level": 2, "title": "Details", "ids": ["c2", "c3"]}
		]`},
	}
	got := parseTOCEntries(chunks)
	if len(got) != 2 {
		t.Fatalf("expected 2 entries, got %d", len(got))
	}
	if got[0].Title != "Intro" || got[1].Title != "Details" {
		t.Errorf("unexpected titles: %q, %q", got[0].Title, got[1].Title)
	}
	if len(got[1].IDs) != 2 {
		t.Errorf("expected 2 IDs for Details, got %v", got[1].IDs)
	}
}

func TestParseTOCEntries_InvalidJSON(t *testing.T) {
	chunks := []map[string]interface{}{
		{"content_with_weight": `not json`},
	}
	got := parseTOCEntries(chunks)
	if len(got) != 0 {
		t.Errorf("expected 0 entries for invalid JSON, got %d", len(got))
	}
}

func TestParseTOCEntries_MissingField(t *testing.T) {
	chunks := []map[string]interface{}{
		{"other_field": "value"},
	}
	got := parseTOCEntries(chunks)
	if len(got) != 0 {
		t.Errorf("expected 0 entries for missing content_with_weight, got %d", len(got))
	}
}

func TestSortAndTrimChunks_Nil(t *testing.T) {
	got := sortAndTrimChunks(nil, 3)
	if got != nil {
		t.Errorf("expected nil, got %v", got)
	}
}

func TestSortAndTrimChunks_Trim(t *testing.T) {
	chunks := []map[string]interface{}{
		map[string]interface{}{"similarity": 0.3},
		map[string]interface{}{"similarity": 0.9},
		map[string]interface{}{"similarity": 0.6},
	}
	got := sortAndTrimChunks(chunks, 2)
	if len(got) != 2 {
		t.Fatalf("expected 2 chunks, got %d", len(got))
	}
	if got[0]["similarity"] != 0.9 {
		t.Errorf("expected first similarity 0.9, got %v", got[0])
	}
	if got[1]["similarity"] != 0.6 {
		t.Errorf("expected second similarity 0.6, got %v", got[1])
	}
}

func TestSortAndTrimChunks_AllKept(t *testing.T) {
	chunks := []map[string]interface{}{
		map[string]interface{}{"similarity": 0.3},
		map[string]interface{}{"similarity": 0.9},
	}
	got := sortAndTrimChunks(chunks, 5)
	if len(got) != 2 {
		t.Errorf("expected all 2 chunks kept, got %d", len(got))
	}
}

func TestIndexName(t *testing.T) {
	if got := indexName("tenant1"); got != "multirag_tenant1" {
		t.Errorf("expected 'multirag_tenant1', got %q", got)
	}
}

type tocTestStore struct {
	engine.DocEngine
	search func(*types.SearchRequest) (*types.SearchResult, error)
}

func (s *tocTestStore) Search(_ context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	return s.search(req)
}

func TestTOCEnhanceScopedChunksAndErrors(t *testing.T) {
	ctx := t.Context()
	const entries = `[{"level":"1","title":"Scope","ids":["c2"]},{"level":2,"title":"Notes","ids":["c1"]}]`
	const reply = `[{"level":1,"title":"Scope","score":5},{"level":2,"title":"Notes","score":3}]`
	driver := &searchbotTestDriver{chat: func(_ string, api *models.APIConfig, msgs []models.Message, cfg *models.ChatConfig) (*models.ChatResponse, error) {
		if api.Context != ctx || len(msgs) != 2 || cfg.Temperature == nil || *cfg.Temperature != 0 {
			t.Fatal("TOC scoring lost request context or configuration")
		}
		if prompt, ok := msgs[0].Content.(string); !ok || strings.Contains(prompt, "func asMap") {
			t.Fatal("invalid scoring instructions")
		}
		answer := reply
		return &models.ChatResponse{Answer: &answer}, nil
	}}
	name := "fixture"
	model := models.NewChatModel(driver, &name, nil)
	for _, failure := range []bool{false, true} {
		store := &tocTestStore{search: func(r *types.SearchRequest) (*types.SearchResult, error) {
			if !reflect.DeepEqual(r.IndexNames, []string{"multirag_t"}) || !reflect.DeepEqual(r.KbIDs, []string{"kb"}) || !reflect.DeepEqual(r.Filter["doc_id"], []string{"d"}) {
				t.Fatalf("unscoped request %#v", r)
			}
			if r.Filter["toc_kwd"] == "toc" {
				return &types.SearchResult{Chunks: []map[string]interface{}{{"content_with_weight": entries}}}, nil
			}
			if !reflect.DeepEqual(r.Filter["id"], []string{"c2"}) {
				t.Fatalf("unexpected fetch %#v", r.Filter)
			}
			if failure {
				return nil, errors.New("read failed")
			}
			return &types.SearchResult{Chunks: []map[string]interface{}{{"id": "c2", "doc_id": "d", "kb_id": "kb", "content_with_weight": "fetched"}}}, nil
		}}
		data := map[string]interface{}{"chunks": []map[string]interface{}{{"chunk_id": "c1", "doc_id": "d", "kb_id": "kb", "similarity": 0.1}}}
		n, err := NewTOCEnhancer(store, model, []string{"t"}, []string{"kb"}, "where", 2).Enhance(ctx, data)
		chunks := data["chunks"].([]map[string]interface{})
		if failure {
			if err == nil || n != 0 || len(chunks) != 1 || chunks[0]["similarity"] != 0.1 {
				t.Fatal(n, err, chunks)
			}
			continue
		}
		if err != nil || n != 1 || len(chunks) != 2 || chunks[0]["chunk_id"] != "c2" || chunks[1]["similarity"] != 0.7 {
			t.Fatal(n, err, chunks)
		}
	}
}

func TestChatMetadataConditionAndReferenceDataset(t *testing.T) {
	meta := common.MetaData{"kind": {"book": {"doc"}}}
	condition := func(field string) map[string]interface{} {
		return map[string]interface{}{"conditions": []interface{}{map[string]interface{}{"key": field, "operator": "==", "value": "book"}}}
	}
	if MetadataConditionToDocIDs(meta, condition("kind")) != "doc" || MetadataConditionToDocIDs(meta, condition("other")) != "-999" || MetadataConditionToDocIDs(meta, nil) != "" || MetadataConditionToDocIDs(meta, map[string]interface{}{"conditions": false}) != "-999" {
		t.Fatal("metadata selection broadened")
	}
	chunks := []map[string]interface{}{{"dataset_id": "kb", "doc_id": "doc", "id": "chunk"}, {"dataset_id": "kb", "id": "doc"}}
	if pairs := CollectDocIDsByKB(chunks); !reflect.DeepEqual(pairs, KBDocIDsMap{"kb": {"doc"}}) {
		t.Fatal(pairs)
	}
	attached := AttachDocMetaToChunks(chunks, DocMetaMap{"kb": {"doc": {"kind": "book"}}}, nil)
	if attached[0]["document_metadata"] == nil || attached[1]["document_metadata"] != nil {
		t.Fatal(attached)
	}
}

func TestTOCTiesAndInvalidScoresKeepReferenceIdentity(t *testing.T) {
	chunks := []map[string]interface{}{
		{"doc_id": "shared", "kb_id": "first", "similarity": 0.3}, {"doc_id": "shared", "kb_id": "second", "similarity": 0.4}, {"doc_id": "other", "kb_id": "first", "similarity": 0.6},
	}
	id, owners := topDocFromChunks(chunks)
	if id != "other" || owners["shared"] != "second" {
		t.Fatal(id, owners)
	}
	calls := 0
	driver := &searchbotTestDriver{chat: func(_ string, _ *models.APIConfig, _ []models.Message, _ *models.ChatConfig) (*models.ChatResponse, error) {
		calls++
		answer := `[{"level":1,"title":"unrelated","score":5}]`
		return &models.ChatResponse{Answer: &answer}, nil
	}}
	name := "fixture"
	enhancer := NewTOCEnhancer(nil, models.NewChatModel(driver, &name, nil), nil, nil, "q", 2)
	scores, err := enhancer.scoreEntries(t.Context(), []tocEntry{{Level: 1, Title: "Chapter", IDs: []string{"keep"}}}, 2)
	if err == nil || len(scores) != 0 || calls != 2 {
		t.Fatal("model scores changed reference identity", scores, err, calls)
	}
}
