package admin

import (
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"sync/atomic"
	"testing"

	"multirag/internal/dao"
	"multirag/internal/service"
	"multirag/internal/skills"
	"multirag/internal/testsupport"
)

func afterFFCheckNumericModelRequests(t *testing.T, tenantID string, embedID int64) {
	t.Helper()
	const key = "numeric-wire-fixture"
	requests := map[string]struct{ model, response string }{
		"/numeric/chat/completions": {"gpt-5.4-mini", `{"choices":[{"message":{"content":"1. Follow up"}}]}`},
		"/numeric/embeddings":       {"text-embedding-3-small", `{"data":[{"index":0,"embedding":[0.25,0.5]}]}`},
		"/literal/embeddings":       {"custom@revision", `{"data":[{"index":0,"embedding":[0.25,0.5]}]}`},
		"/numeric/rerank":           {"custom-reranker", `{"results":[{"index":0,"relevance_score":0.75}]}`},
	}
	var calls atomic.Int32
	endpoint := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		want, ok := requests[r.URL.Path]
		var body struct{ Model string }
		if !ok || r.Method != http.MethodPost || r.Header.Get("Authorization") != "Bearer "+key || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != want.model {
			t.Errorf("unexpected numeric model request %s %s model=%q", r.Method, r.URL.Path, body.Model)
			http.Error(w, "unexpected model request", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, want.response)
	}))

	originalDB := dao.DB
	tx := originalDB.WithContext(t.Context()).Begin()
	if tx.Error != nil {
		t.Fatal(tx.Error)
	}
	dao.DB = tx
	defer func() {
		dao.DB = originalDB
		if err := tx.Rollback().Error; err != nil {
			t.Error("restore numeric model request fixture", err)
		}
	}()
	run := func(query string, args ...any) {
		t.Helper()
		if err := tx.Exec(query, args...).Error; err != nil {
			t.Fatal(err)
		}
	}
	// Route only the numeric rows to the receiver. The modern instances retain
	// their separate configured credentials and endpoints.
	run("UPDATE t_ai_tenant_llms SET api_base=?, api_key=? WHERE tenant_id=? AND mdl_type IN ('chat','embedding')", endpoint.URL+"/numeric", key, tenantID)
	searchbot := service.NewSearchbotService(service.NewModelProviderService())
	questions, err := searchbot.GenerateRelatedQuestions(t.Context(), tenantID, "question", "")
	if err != nil || !slices.Equal(questions, []string{"Follow up"}) {
		t.Fatalf("searchbot numeric chat: %v, %v", questions, err)
	}
	assets := &skills.LegacyModels{DB: tx, Providers: dao.GetModelProviderManager()}
	checkSkills := func() {
		t.Helper()
		core, err := service.NewSkillModelProvider().GetEmbeddingModel(t.Context(), tenantID, strconv.FormatInt(embedID, 10))
		if err != nil {
			t.Fatal(err)
		}
		coreVectors, err := core.Embed(t.Context(), []string{"skills"}, true)
		if err != nil || len(coreVectors) != 1 || !slices.Equal(coreVectors[0].Embedding, []float64{0.25, 0.5}) {
			t.Fatalf("skill core numeric embedding: %v, %v", coreVectors, err)
		}
		vectors, err := assets.Embed(t.Context(), tenantID, embedID, []string{"skills"}, false)
		if err != nil || len(vectors) != 1 || !slices.Equal(vectors[0], []float64{0.25, 0.5}) {
			t.Fatalf("skill assets numeric embedding: %v, %v", vectors, err)
		}
	}
	checkSkills()
	run("UPDATE t_ai_tenant_llms SET llm_name='custom@revision',api_base=? WHERE id=? AND tenant_id=?", endpoint.URL+"/literal", embedID, tenantID)
	checkSkills()

	// Exercise a rerank binding using the same numeric and textual default
	// columns as registration. The vllm driver supports reranking in Skills.
	run("UPDATE t_ai_tenant_llms SET mdl_type='rerank',llm_factory='vllm',llm_name='custom-reranker@default-rerank',api_base=? WHERE id=? AND tenant_id=?", endpoint.URL+"/numeric", embedID, tenantID)
	run("UPDATE t_ai_tenants SET tenant_rerank_id=?,rerank_id='custom-reranker@default-rerank@vllm' WHERE id=?", strconv.FormatInt(embedID, 10), tenantID)
	originalTransport := http.DefaultTransport
	http.DefaultTransport = endpoint.Client().Transport
	defer func() { http.DefaultTransport = originalTransport }()
	scores, err := assets.Rerank(t.Context(), tenantID, embedID, "query", []string{"skill"})
	if err != nil || !slices.Equal(scores, []float64{0.75}) || calls.Load() != 6 {
		t.Fatalf("skill assets numeric rerank: %v, %v, receiver calls=%d", scores, err, calls.Load())
	}
}
