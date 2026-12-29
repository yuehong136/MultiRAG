//go:build integration

package nlp_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/engine/elasticsearch"
	"multirag/internal/entity"
	"multirag/internal/ingestion/knowledge_compile"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/service/nav"
	"multirag/internal/service/nlp"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
)

type routingModels struct{ doc, query, groups int }

func (m *routingModels) Embed(ctx context.Context, kb *entity.Knowledgebase, text string, query bool) ([]float32, error) {
	if kb.ID != "kb" {
		return nil, errors.New("unbound dataset")
	}
	if query {
		m.query++
	} else {
		m.doc++
	}
	if strings.Contains(text, "sea") {
		return []float32{0, 1, 0, 0}, ctx.Err()
	}
	return []float32{1, 0, 0, 0}, ctx.Err()
}
func (m *routingModels) Summarize(ctx context.Context, tenant *entity.Tenant, texts []string) (string, string, error) {
	m.groups++
	return "topic " + strings.Fields(texts[0])[0], strings.Join(texts, "\n"), ctx.Err()
}

// Run only against an isolated loopback index owned by the registered fixture.
// Read independently after writes so an in-memory success cannot mask data loss.
func TestDatasetNavigationProjectionLive(t *testing.T) {
	endpoint := os.Getenv("METADATA_TEST_ES_URL")
	address, err := url.Parse(endpoint)
	if err != nil || address.Scheme != "http" || address.Hostname() != "127.0.0.1" || address.Port() == "" || address.User != nil || address.Path != "" || address.RawQuery != "" {
		t.Fatal("isolated Elasticsearch required")
	}
	f := scratch.New(t)
	t.Chdir("../../..")
	ctx := t.Context()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	if !tokenizer.IsInitialized() {
		must(tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 2}))
		t.Cleanup(tokenizer.Close)
	}
	db := f.DB
	must(db.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.Tenant{}, &entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}))
	owner := strings.ToLower(f.Prefix) + "nav"
	active := "1"
	must(db.Create(&entity.Tenant{ID: owner, Status: &active}).Error)
	must(db.Create(&entity.Knowledgebase{ID: "kb", TenantID: owner, Name: "library", Status: &active, ParserConfig: entity.JSONMap{}}).Error)
	store, err := elasticsearch.NewEngine(serverconfig.ElasticsearchConfig{Hosts: endpoint})
	must(err)
	t.Cleanup(func() { must(store.Close()) })
	base := "multirag_" + owner
	exists, err := store.ChunkStoreExists(ctx, base, "kb")
	if exists || err != nil {
		t.Fatal("index collision", err)
	}
	f.Journal.Event("reserve-navigation-index", map[string]any{"base": base})
	must(store.CreateChunkStore(ctx, base, "kb", 4, ""))
	client := http.Client{Timeout: 10 * time.Second}
	t.Cleanup(func() {
		defer client.CloseIdleConnections()
		req, err := http.NewRequest(http.MethodDelete, endpoint+"/"+base, nil)
		must(err)
		resp, err := client.Do(req)
		must(err)
		must(resp.Body.Close())
		if resp.StatusCode != 200 {
			t.Fatal("index cleanup", resp.StatusCode)
		}
		check, err := client.Head(endpoint + "/" + base)
		must(err)
		must(check.Body.Close())
		if check.StatusCode != 404 {
			t.Fatal("index survived")
		}
		f.Journal.Event("navigation-index-absent", map[string]any{"base": base})
	})
	verify := func(count int) {
		t.Helper()
		resp, err := client.Get(endpoint + "/" + base + "/_search?size=100")
		must(err)
		defer resp.Body.Close()
		var result struct {
			Hits struct {
				Hits []struct {
					Row map[string]any `json:"_source"`
				} `json:"hits"`
			} `json:"hits"`
		}
		must(json.NewDecoder(resp.Body).Decode(&result))
		seen := 0
		for _, hit := range result.Hits.Hits {
			if hit.Row["compile_kwd"] == "dataset_nav" {
				seen++
			}
			if kind, _ := hit.Row["compile_kwd"].(string); kind != "" && hit.Row["available_int"] != float64(0) {
				t.Fatalf("visible compiled row %v", hit.Row["id"])
			}
		}
		if seen != count {
			t.Fatal("independent navigation row count", seen, count)
		}
	}
	models := &routingModels{}
	service := nlp.NewNavService(db, store, models)
	previous := nav.GetNavService()
	nav.SetNavService(service)
	t.Cleanup(func() { nav.SetNavService(previous) })
	for i, doc := range []string{"apple", "pear", "sea"} {
		name := doc + ".txt"
		must(db.Create(&entity.Document{ID: doc, KbID: "kb", Name: &name, CreatedBy: owner, Status: &active, ParserConfig: entity.JSONMap{}}).Error)
		root := map[string]any{"id": "root" + doc, "doc_id": doc, "tenant_id": owner, "kb_id": "kb", "scope_kwd": "doc", "available_int": 0, "compile_kwd": "tree", "kc_kind": "root", "content_with_weight": doc + " report",
			"source_doc_ids": []string{doc}, "compilation_template_ids": []string{"tree"}, "compilation_template_kind_kwd": "tree", "q_4_vec": []float64{1, 0, 0, 0}}
		chapter := map[string]any{"id": "chapter" + doc, "doc_id": doc, "tenant_id": owner, "kb_id": "kb", "scope_kwd": "doc", "available_int": 0, "compile_kwd": "structure", "kc_kind": "entity",
			"content_with_weight": fmt.Sprintf(`{"name":"Section %d","description":"fruit %s"}`, i, doc),
			"source_doc_ids":      []string{doc}, "compilation_template_ids": []string{"pages"}, "compilation_template_kind_kwd": "page_index", "q_4_vec": []float64{0, 1, 0, 0}}
		products := []map[string]any{chapter, root}
		if doc == "sea" {
			products = products[:1]
		}
		must(db.Transaction(func(tx *gorm.DB) error {
			_, err := knowledgecompile.Stage(tx, owner, "kb", doc, "v1", products)
			return err
		}))
	}
	confirm := func() {
		t.Helper()
		must(db.Exec("UPDATE knowledge_compile_jobs SET applied=revision").Error)
		must(knowledgecompile.ReconcilePendingNavigation(ctx, db, 32))
		var applied, navApplied int64
		must(f.Read.QueryRow("SELECT applied,nav_applied FROM knowledge_compile_jobs").Scan(&applied, &navApplied))
		if applied != navApplied {
			t.Fatal("lost acknowledgement", applied, navApplied)
		}
	}
	confirm()
	verify(5)
	if models.groups != 2 || models.doc != 2 {
		t.Fatal("placement", models)
	}
	roots, total, err := service.ListClusters(ctx, owner, "kb", "", 0, 100)
	if err != nil || total != 2 || len(roots) != 2 {
		t.Fatal(roots, total, err)
	}
	forest, total, err := service.ListClusters(ctx, owner, "kb", " Section 0 ", 0, 100)
	if err != nil || total != 1 || len(forest) != 2 || forest[1].DocID != "apple" || forest[1].MatchKind != "chapter" || !slices.Equal(forest[1].MatchedChapters, []string{"section 0"}) {
		t.Fatal(forest, total, err)
	}
	children, total, err := service.ListChildren(ctx, owner, "kb", forest[0].Name, "", 0, 100)
	if err != nil || total != 2 || len(children) != 2 {
		t.Fatal(children, total, err)
	}
	if _, _, err := service.ListClusters(ctx, "foreign", "kb", "", 0, 100); err == nil {
		t.Fatal("cross-tenant read")
	}
	empty, err := service.Search(ctx, owner, "kb", "fruit", nil, []string{}, 8)
	if err != nil || len(empty) != 0 || models.query != 0 {
		t.Fatal(empty, err)
	}
	hits, err := service.Search(ctx, owner, "kb", "fruit", nil, []string{"pear"}, 8)
	if err != nil || models.query != 1 || len(hits) != 2 {
		t.Fatal(hits, err)
	}
	for _, h := range hits {
		if h.DocID != "pear" && (!slices.Equal(h.DocIDs, []string{"pear"}) || h.Name != "") {
			t.Fatal("unscoped hit", h)
		}
	}
	failed, err := store.InsertChunks(ctx, []map[string]any{
		{"id": "plain", "kb_id": "kb", "doc_id": "apple", "available_int": 0},
		{"id": "hidden", "kb_id": "kb", "doc_id": "apple", "compile_kwd": "tree", "available_int": 0},
	}, base, "kb")
	if err != nil || len(failed) != 0 {
		t.Fatal(err, failed)
	}
	for _, updates := range []map[string]any{{"available_int": 1}, {"available_int": 0}, {"available_int": 1, "docnm_kwd": "renamed.txt"}} {
		must(store.UpdateChunks(ctx, map[string]any{"doc_id": "apple"}, updates, base, "kb"))
		verify(5)
		count, err := store.DocumentChunkCount(ctx, base, "kb", "apple")
		if err != nil || count != 1 {
			t.Fatal(count, err)
		}
	}
	must(db.Transaction(func(tx *gorm.DB) error {
		_, err := knowledgecompile.Withdraw(tx, owner, "kb", []string{"apple"})
		return err
	}))
	if _, _, err := service.ListClusters(ctx, owner, "kb", "", 0, 100); err == nil {
		t.Fatal("stale tree returned")
	}
	confirm()
	verify(4)
	current, _, err := service.ListClusters(ctx, owner, "kb", "apple", 0, 100)
	if err != nil || len(current) != 0 {
		t.Fatal("withdrawn", current, err)
	}
	must(db.Transaction(func(tx *gorm.DB) error {
		_, err := knowledgecompile.Withdraw(tx, owner, "kb", []string{"sea", "pear"})
		return err
	}))
	confirm()
	verify(0)
}
