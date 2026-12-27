package router

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

const savedSummarySelector = "Qwen3-summary@test@OpenAI"

type searchRuntime struct {
	owner, dataset string
	calls          atomic.Int32
	failStream     atomic.Bool
}

func (p *searchRuntime) RetrievalTest(ctx context.Context, req *service.RetrievalTestRequest, actor string) (*service.RetrievalTestResponse, error) {
	if ctx.Err() != nil || actor != p.owner || len(req.DatasetIDs) != 1 || req.DatasetIDs[0] != p.dataset {
		return nil, service.ErrDatasetAccessDenied
	}
	p.calls.Add(1)
	if req.Question == "map" {
		if req.TopK == nil || *req.TopK != 5 || req.VectorSimilarityWeight == nil || *req.VectorSimilarityWeight != 0 {
			return nil, errors.New("missing saved settings")
		}
		return &service.RetrievalTestResponse{Chunks: []map[string]any{{"content_with_weight": "evidence"}}}, nil
	}
	return &service.RetrievalTestResponse{}, nil
}
func (p *searchRuntime) FetchChunkVectors(context.Context, *service.ChunkVectorRequest, string) (*service.ChunkVectorResult, error) {
	return nil, errors.New("unexpected vector lookup")
}
func (p *searchRuntime) GenerateRelatedQuestions(ctx context.Context, userID, question, searchID string) ([]string, error) {
	if ctx.Err() == nil && userID == p.owner && question == "what" && searchID == "target" {
		return []string{"first", "tenth"}, nil
	}
	return nil, errors.New("unexpected related questions")
}
func (p *searchRuntime) StreamMindMap(ctx context.Context, owner string, selector any, messages []models.Message, send func(string) error) error {
	deadline, ok := ctx.Deadline()
	if !ok || time.Until(deadline) > 10*time.Minute || ctx.Err() != nil || owner != p.owner || selector != savedSummarySelector {
		return errors.New("incorrect model context")
	}
	if len(messages) != 2 || messages[0].Role != "system" || messages[1].Role != "user" || messages[1].Content != "Output:" {
		return errors.New("incorrect message roles")
	}
	prompt, _ := messages[0].Content.(string)
	if !strings.Contains(prompt, "evidence") {
		return errors.New("missing retrieval evidence")
	}
	for _, delta := range []string{"<thi", "nk>\n# Hidden\n</think>\n```markdown\n# Title\n## Br", "anch\n- Leaf\n  - **Detail**\n```"} {
		if err := send(delta); err != nil {
			return err
		}
	}
	if p.failStream.Load() {
		return errors.New("stream failed after partial output")
	}
	return nil
}

func TestSavedSearchCompletionAndMindMapHTTP(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	live := "1"
	id, kb := utility.GenerateUUID(), utility.GenerateUUID()
	// PrepareCompletion verifies the selected datasets against the real DB
	// before invoking the controlled retriever.
	if err := f.DB.Create(&entity.Knowledgebase{ID: kb, TenantID: f.owner, CreatedBy: f.owner, Name: "owned", EmbdID: "none", Status: &live, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	var generated atomic.Int32
	vendor := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		count := generated.Add(1)
		var body map[string]any
		if r.URL.Path != "/v1/chat/completions" || r.Method != "POST" || r.Header.Get("Authorization") != "Bearer fixture" || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("invalid summary request")
			http.Error(w, "invalid summary request", http.StatusBadRequest)
			return
		}
		temperature := 0.0
		if count == 3 {
			temperature = 0.1
		}
		if body["model"] != "Qwen3-summary" || body["stream"] != true || body["enable_thinking"] != false || body["temperature"] != temperature {
			t.Errorf("summary %d model=%v stream=%v thinking=%v temperature=%v", count, body["model"], body["stream"], body["enable_thinking"], body["temperature"])
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
	}))
	catalog, err := models.NewProviderManager(filepath.Join(utility.GetProjectRoot(), "configs", "models"))
	if err != nil || catalog.FindProvider("OpenAI") == nil {
		t.Fatalf("load provider catalog: %v", err)
	}
	baseURL := vendor.URL + "/v1"
	catalog.FindProvider("OpenAI").URL = map[string]string{"default": baseURL}
	extra, err := service.EncodeProviderInstanceExtra("default", baseURL)
	if err != nil {
		t.Fatal(err)
	}
	provider, instance, model := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	const defaults = `{"max_tokens":4096,"thinking":true}`
	for _, record := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "test", APIKey: "fixture", Status: "active", Extra: extra},
		&entity.TenantModel{ID: model, ProviderID: provider, InstanceID: instance, ModelName: "Qwen3-summary", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: defaults},
	} {
		if err := f.DB.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.DB.Model(&entity.Tenant{}).Where("id = ?", f.owner).Update("llm_id", savedSummarySelector).Error; err != nil {
		t.Fatal(err)
	}
	row := &entity.Search{ID: id, CreatedBy: f.owner, TenantID: f.owner, Name: "saved", Status: &live, SearchConfig: entity.JSONMap{"kb_ids": []string{kb}, "chat_id": savedSummarySelector, "llm_setting": map[string]any{"temperature": 0, "thinking": true}, "top_k": 5, "vector_similarity_weight": 0}}
	if err := f.DB.Create(row).Error; err != nil {
		t.Fatal(err)
	}
	probe := &searchRuntime{owner: f.owner, dataset: kb}
	svc := service.NewSearchService()
	f.router.searchHandler = handler.NewSearchHandler(svc, service.NewUserService())
	f.router.searchHandler.SetCompletionDependencies(service.NewAskService(probe, service.NewModelProviderServiceWithCatalog(catalog, nil)))
	f.router.chatHandler.SetMindMapDependencies(svc, probe, probe)
	f.router.SetSearchbotHandler(handler.NewSearchbotHandler(probe, probe))
	app := gin.New()
	f.router.Setup(app)
	srv := testsupport.NewHTTP(t, app)
	send := func(path, token, body string) string {
		t.Helper()
		request, err := http.NewRequestWithContext(t.Context(), "POST", srv.URL+"/api/v1/"+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		if token != "" {
			request.Header.Set("Authorization", "Bearer "+token)
		}
		request.Header.Set("Content-Type", "application/json")
		resp, err := srv.Client().Do(request)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		return string(raw)
	}
	denied := func(result string) {
		t.Helper()
		var envelope struct {
			Code *int `json:"code"`
		}
		if json.Unmarshal([]byte(result), &envelope) != nil || envelope.Code == nil || *envelope.Code == 0 {
			t.Fatalf("denial required, got %s", result)
		}
	}
	for path, token := range map[string]string{"chat/recommendation": f.jwt, "searchbots/related_questions": f.beta} {
		const req = `{"question":"what","search_id":"target"}`
		denied(send(path, "", req))
		denied(send(path, token, `{"question":" "}`))
		if result := send(path, token, req); !strings.Contains(result, `"data":["first","tenth"]`) {
			t.Fatalf("%s: %s", path, result)
		}
	}
	base := "searches/" + id + "/completions"
	body := `{"question":"q","kb_ids":["ignored"]}`
	for _, token := range []string{"", f.foreign, f.beta} {
		denied(send(base, token, body))
	}
	denied(send(base, f.jwt, `{"question":" "}`))
	denied(send(base, f.jwt, `{"question":"x","question":"q"}`))
	maps := `{"question":"map","search_id":"` + id + `","kb_ids":["` + kb + `"]}`
	for _, path := range []string{"chat/mindmap", "searchbots/mindmap"} {
		denied(send(path, f.foreign, maps))
		denied(send(path, "", maps))
		denied(send(path, f.jwt, strings.Replace(maps, kb, "not-readable", 1)))
	}
	if probe.calls.Load() != 0 || generated.Load() != 0 {
		t.Fatal("denied request reached search")
	}
	for _, path := range []string{base, strings.TrimSuffix(base, "s")} {
		result := send(path, f.key, body)
		if !strings.Contains(result, `"answer":"answer"`) || !strings.Contains(result, `"final":true`) || strings.Count(result, `"data":true`) != 1 {
			t.Fatalf("expected SSE completion, got %s", result)
		}
	}
	for path, token := range map[string]string{"chat/mindmap": f.jwt, "searchbots/mindmap": f.beta} {
		result := send(path, token, maps)
		if !strings.Contains(result, `"id":"Title","children":[{"id":"Branch","children":[{"id":"Leaf","children":[{"id":"Detail"`) {
			t.Fatalf("unexpected mind map %s", result)
		}
	}
	if probe.calls.Load() != 4 {
		t.Fatal("incorrect retrieval count")
	}
	probe.failStream.Store(true)
	for path, token := range map[string]string{"chat/mindmap": f.jwt, "searchbots/mindmap": f.beta} {
		result := send(path, token, maps)
		denied(result)
		if strings.Contains(result, "Title") || strings.Contains(result, "Hidden") {
			t.Fatal("returned an incomplete mind map")
		}
	}
	for _, conf := range []entity.JSONMap{{"kb_ids": []string{}}, {"kb_ids": nil}, {"kb_ids": []string{"foreign"}}} {
		if err := f.DB.Model(row).Update("search_config", conf).Error; err != nil {
			t.Fatal(err)
		}
		denied(send(base, f.jwt, `{"question":"fallback","kb_ids":["`+kb+`"]}`))
	}
	if err := f.DB.Model(row).Update("search_config", entity.JSONMap{}).Error; err != nil {
		t.Fatal(err)
	}
	if result := send(base, f.jwt, `{"question":"fallback","kb_ids":["`+kb+`"]}`); !strings.Contains(result, `"data":true`) {
		t.Fatalf("missing body fallback: %s", result)
	}
	var stored string
	if err := f.Read.QueryRow("SELECT extra FROM tenant_model WHERE id=$1", model).Scan(&stored); err != nil || stored != defaults || generated.Load() != 3 {
		t.Fatal("unexpected summary traffic or changed model defaults", generated.Load(), err)
	}
}
