//go:build integration

package knowledgecompile

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/component/knowledge_compiler/wiki"
	"multirag/internal/testsupport/scratch"
)

type wikiIndexProbe struct{ merger }

func (wikiIndexProbe) Chat(_ context.Context, req kc.ChatRequest) (*kc.ChatResponse, error) {
	if req.JSONMode {
		if !strings.Contains(req.UserPrompt, "Extract all knowledge") || strings.Contains(req.UserPrompt, "forbidden") {
			return nil, errors.New("unexpected extraction scope")
		}
		return &kc.ChatResponse{Content: `{"concepts":[{"term":"Mars","source_chunk_id":"0"}]}`}, nil
	}
	if !strings.Contains(req.UserPrompt, "Article 0") || strings.Contains(req.UserPrompt, "Article 1") {
		return nil, errors.New("wrong source context")
	}
	return &kc.ChatResponse{Content: "# Mars\n\nRed planet."}, nil
}

func TestWikiSourceSelectionScratch(t *testing.T) {
	f := scratch.New(t)
	key, index, admin := scratchCompilationIndex(t, f)
	ctx := t.Context()
	db := f.DB
	if err := db.AutoMigrate(&entity.Knowledgebase{}, &entity.Tenant{}, &entity.Document{}, &entity.UserCanvas{}, &entity.CompilationTemplateGroup{}); err != nil {
		t.Fatal(err)
	}
	done, active, pending, off, pipeline := "3", "1", "0", "0", "pipe"
	lang := "English"
	tenant := &entity.Tenant{ID: key.TenantID, LLMID: "tenant-chat", EmbdID: "tenant-embed"}
	kb := &entity.Knowledgebase{ID: key.DatasetID, TenantID: key.TenantID, Name: "Wiki", Language: &lang, EmbdID: "embed"}
	group := func(id, child, owner string, config map[string]any) *entity.CompilationTemplateGroup {
		return &entity.CompilationTemplateGroup{ID: id, TenantID: owner, Scope: "dataset", Name: id, Templates: entity.JSONSlice{map[string]any{"id": child, "kind": "wiki", "name": child, "config": config}}}
	}
	doc := func(id string, config entity.JSONMap, status, run *string, flow *string) *entity.Document {
		return &entity.Document{ID: id, KbID: key.DatasetID, ParserConfig: config, Status: status, Run: run, PipelineID: flow}
	}
	params := map[string]any{"compilation_template_id": "second", "llm_id": "node-model"}
	flow := &entity.UserCanvas{ID: pipeline, UserID: key.TenantID, CanvasCategory: "dataflow_canvas", Permission: "me", DSL: entity.JSONMap{
		"components": map[string]any{"node": map[string]any{"obj": map[string]any{"component_name": "Compiler", "params": params}}},
	}}
	config := func(groups ...string) entity.JSONMap {
		return entity.JSONMap{"compilation_template_group_id": groups, "llm_id": "document-model"}
	}
	for _, row := range []any{tenant, kb, flow,
		group("wiki", "first", key.TenantID, map[string]any{"llm_id": "explicit"}),
		group("articles", "second", key.TenantID, map[string]any{}),
		group("topics", "third", key.TenantID, map[string]any{"mode": "topic"}),
		group("private", "foreign", "other", map[string]any{}),
		doc("a", config("private", "wiki", "articles"), &active, &done, &pipeline),
		doc("b", entity.JSONMap{"llm_id": "document-model"}, &active, &done, &pipeline),
		doc("c", config("private"), &active, &done, nil),
		doc("d", config("topics"), &off, &done, nil),
		doc("e", config("topics"), &active, &pending, nil),
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	read := func(user string, lock bool) ([]WikiBinding, string) {
		t.Helper()
		var result []WikiBinding
		var stamp string
		err := db.Transaction(func(tx *gorm.DB) error {
			var err error
			result, stamp, err = WikiBindings(ctx, tx, kb, user, lock)
			return err
		})
		if err != nil || stamp == "" {
			t.Fatal("bindings", err)
		}
		return result, stamp
	}
	member, memberStamp := read("member", false)
	if len(member) != 1 || member[0].DocID != "a" || member[0].TemplateID != "first" || member[0].LLMID != "explicit" || member[0].Mode != "entity" {
		t.Fatalf("wrong selection %#v", member)
	}
	owner, _ := read(key.TenantID, true)
	if len(owner) != 2 || owner[1].TemplateID != "second" || owner[1].LLMID != "node-model" {
		t.Fatalf("wrong pipeline %#v", owner)
	}
	if err := db.Model(flow).Update("permission", "team").Error; err != nil {
		t.Fatal(err)
	}
	shared, stamp := read("member", true)
	again, againStamp := read("member", false)
	if !reflect.DeepEqual(shared, owner) || !reflect.DeepEqual(shared, again) || stamp == memberStamp || stamp != againStamp {
		t.Fatal("visibility snapshot mismatch")
	}
	update := func(id string, changes map[string]any) {
		t.Helper()
		if err := db.Model(&entity.Document{}).Where("id=?", id).Updates(changes).Error; err != nil {
			t.Fatal(err)
		}
	}
	update("b", map[string]any{"parser_config": entity.JSONMap{"node": map[string]any{"builtin_compiler_id": "wiki", "llm_id": "other"}}})
	chosen, next := read("member", false)
	if len(chosen) != 2 || chosen[1].TemplateID != "wiki" || chosen[1].LLMID != "other" || next == stamp {
		t.Fatal("node override not selected", chosen)
	}
	update("b", map[string]any{"parser_config": entity.JSONMap{"node": map[string]any{"compilation_template_group_ids": []string{"wiki"}}}})
	if rejected, _ := read("member", false); len(rejected) != 1 {
		t.Fatal("retired selector granted access")
	}
	update("b", map[string]any{"parser_config": config("topics")})
	if items, _, err := WikiBindings(ctx, db, kb, "member", false); err == nil || len(items) > 0 || !strings.Contains(err.Error(), "same mode") {
		t.Fatal("mixed mode", items, err)
	}
	update("b", map[string]any{"status": "0"})
	activeBindings, last := read("member", false)
	update("a", map[string]any{"content_hash": "changed"})
	if _, stamp := read("member", true); stamp == last {
		t.Fatal("stale source permitted")
	}
	if _, _, err := WikiBindings(ctx, db, &entity.Knowledgebase{ID: key.DatasetID, TenantID: "other"}, "member", false); err == nil {
		t.Fatal("foreign dataset accepted")
	}
	if len(activeBindings) != 1 {
		t.Fatal("disabled sources were retained")
	}
	rows := make([]map[string]any, 0, 264)
	for i := 0; i < 263; i++ {
		row := map[string]any{"id": fmt.Sprint(i), "kb_id": key.DatasetID, "doc_id": "a", "content_with_weight": fmt.Sprintf("Article %d", i), "chunk_order_int": i, "available_int": 1, "q_2_vec": []float64{1, 0}}
		if i >= 257 {
			row["content_with_weight"] = "forbidden"
			switch i {
			case 257:
				row["doc_id"] = "b"
			case 258:
				row["available_int"] = 0
			case 259:
				row["compile_kwd"] = "wiki_page"
			case 260:
				row["toc_kwd"] = "Y"
			case 261:
				row["raptor_kwd"] = "summary"
			case 262:
				row["knowledge_graph_kwd"] = "edge"
			}
		}
		rows = append(rows, row)
	}
	if failed, err := index.InsertChunks(ctx, rows, "multirag_"+key.TenantID, key.DatasetID); err != nil || len(failed) > 0 {
		t.Fatal("insert", failed, err)
	}
	if err := admin("POST", "/_refresh"); err != nil {
		t.Fatal(err)
	}
	w := consumer{scheduler: scheduler{db: db}, writer: writer{index, engine.EngineElasticsearch}, resolve: func(ctx context.Context, _ *gorm.DB, tenant, llm, embed string) (kc.Deps, error) {
		scope, bound := kc.ScopeFromContext(ctx)
		if !bound || scope.Variant != kc.VariantWiki || scope.DocID != "a" || !slices.Equal(scope.TemplateIDs, []string{"first"}) || tenant != key.TenantID || llm != "explicit" || embed != "embed" {
			return kc.Deps{}, errInvalidProduct
		}
		return kc.Deps{TenantID: tenant, DatasetID: key.DatasetID, Chat: wikiIndexProbe{}, Embed: merger{}}, nil
	}}
	sources, err := w.wikiSources(ctx, kb, tenant, activeBindings)
	if err != nil || len(sources) != 1 || len(sources[0].Inputs.Chunks) != 257 || sources[0].Param.Language != lang {
		t.Fatal("wrong source window", err, len(sources))
	}
	for i, ch := range sources[0].Inputs.Chunks {
		if ch.ID != fmt.Sprint(i) {
			t.Fatalf("out of order at %d: %s", i, ch.ID)
		}
	}
	result, err := wiki.RunIncremental(ctx, sources, "", nil)
	if err != nil || len(result.Products) != 2 {
		t.Fatal("compile", err, len(result.Products))
	}
	encoded, err := datasetRows(key, result.Products, nil)
	if err != nil {
		t.Fatal(err)
	}
	materialized, err := manifest(key, encoded)
	if err != nil || len(materialized) != 2 || materialized[1]["parent_kwd"] != materialized[0]["id"] || !reflect.DeepEqual(list(materialized[0]["source_doc_ids"]), []string{"a"}) {
		t.Fatal("manifest", err, materialized)
	}
	if err := w.put(ctx, kb, materialized); err != nil {
		t.Fatal(err)
	}
	if err := admin("POST", "/_refresh"); err != nil {
		t.Fatal(err)
	}
	live, err := index.Search(ctx, &types.SearchRequest{IndexNames: []string{w.base(kb)}, KbIDs: []string{key.DatasetID}, Filter: map[string]any{"compile_kwd": "wiki_page", "doc_id": key.DatasetID}, Limit: 5})
	if err != nil || live == nil || live.Total != 2 {
		t.Fatal("index readback", err, live)
	}
	for _, article := range live.Chunks {
		if article["kb_id"] != key.DatasetID || !slices.Equal(list(article["source_chunk_ids"]), []string{"0"}) || !slices.Equal(list(article["compilation_template_ids"]), []string{"first"}) || article["q_2_vec"] == nil {
			t.Fatalf("indexed article lost provenance %#v", article)
		}
	}
	update("a", map[string]any{"status": "0"})
	if empty, _ := read("member", false); len(empty) != 0 {
		t.Fatal("last source not revoked")
	}
}
