//go:build integration

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	einotool "github.com/cloudwego/eino/components/tool"

	"multirag/internal/agent/runtime"
	"multirag/internal/agent/tool"
	"multirag/internal/agenticrag"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/service/nlp"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
)

type observedSearch struct {
	engine.DocEngine
	mu          sync.Mutex
	expressions []string
}

func (e *observedSearch) Type() string { return string(engine.EngineElasticsearch) }
func (e *observedSearch) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	e.mu.Lock()
	for _, match := range req.MatchExprs {
		e.expressions = append(e.expressions, fmt.Sprintf("%T", match))
	}
	e.mu.Unlock()
	return e.DocEngine.Search(ctx, req)
}
func (e *observedSearch) read() string {
	e.mu.Lock()
	defer e.mu.Unlock()
	result := strings.Join(e.expressions, ",")
	e.expressions = nil
	return result
}
func TestAgenticSearchLive(t *testing.T) {
	endpoint := os.Getenv("METADATA_TEST_ES_URL")
	address, err := url.Parse(endpoint)
	if err != nil || address.Scheme != "http" || address.Hostname() != "127.0.0.1" || address.Port() == "" || address.User != nil || address.Path != "" || address.RawQuery != "" {
		t.Fatal("isolated Elasticsearch required")
	}
	f := scratch.New(t)
	t.Chdir("../..")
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
	must(nlp.InitQueryBuilderFromTokenizer(os.Getenv("RAG_DICT_PATH")))
	db := f.DB
	previous := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = previous })
	must(db.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.Tenant{}, &entity.User{}, &entity.UserTenant{}, &entity.TenantLLM{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.KnowledgeCompileJob{}, &entity.KnowledgeCompileDoc{}))
	owner := strings.ToLower(f.Prefix) + "rag"
	active := "1"
	var embeds, answers atomic.Int32
	var wikiHint atomic.Bool
	peer := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer local-only" {
			t.Error("unauthorized model")
			w.WriteHeader(403)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/v1/embeddings" {
			embeds.Add(1)
			var body struct{ Input []string }
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Input) == 0 {
				t.Error("invalid embed request", err)
				return
			}
			data := []map[string]any{}
			for i := range body.Input {
				data = append(data, map[string]any{"index": i, "embedding": []float32{1, 0, 0, 0}})
			}
			json.NewEncoder(w).Encode(map[string]any{"data": data, "object": "list"})
			return
		}
		var body struct {
			Messages []models.Message
			Stream   bool
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Messages) == 0 {
			t.Error("invalid chat", err)
			return
		}
		input := fmt.Sprint(body.Messages[0].Content)
		output := ""
		switch {
		case strings.Contains(input, "Classify this question"):
			output = `{"question_type":"factual","suggests_compilation":"mindmap"}`
			if wikiHint.Load() {
				output = `{"question_type":"factual","suggests_compilation":"wiki"}`
			}
		case strings.Contains(input, "Select relevant candidates"):
			output = `{"indices":[0]}`
		case strings.Contains(input, "Check every claim"):
			output = `{"supported":[0],"evidence":[0]}`
		default:
			if !strings.Contains(input, "Atlas manual passage") || strings.Contains(input, "generated summary") {
				t.Error("unexpected final context", input)
			}
			answers.Add(1)
			output = "Atlas confirmed. [ID:original]"
		}
		if body.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":{\"content\":%q}}]}\n\ndata: [DONE]\n\n", output)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"role": "assistant", "content": output}}}})
	}))
	extra, err := EncodeProviderInstanceExtra("default", peer.URL+"/v1")
	must(err)
	emb, chat := strings.Repeat("a", 32), strings.Repeat("b", 32)
	name := "Atlas.pdf"
	kb := &entity.Knowledgebase{ID: "kb", TenantID: owner, CreatedBy: owner, Name: "library", Permission: "team", Status: &active, ParserConfig: entity.JSONMap{}, TenantEmbdID: &emb}
	for _, v := range []any{
		&entity.User{ID: owner, Email: owner + "@research.invalid", Nickname: owner, Status: &active, IsActive: true, IsAuthenticated: true},
		&entity.Tenant{ID: owner, Status: &active}, &entity.UserTenant{ID: owner, UserID: owner, TenantID: owner, Role: "owner", Status: &active},
		&entity.TenantModelProvider{ID: "provider", TenantID: owner, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "conn", ProviderID: "provider", APIKey: "local-only", Status: "active", InstanceName: "default", Extra: extra},
		&entity.TenantModel{ID: emb, ProviderID: "provider", InstanceID: "conn", ModelName: "text-embedding-3-small", ModelType: int(entity.ModelTypeFromString("embedding")), Status: "active", Extra: `{"max_tokens":0}`},
		&entity.TenantModel{ID: chat, ProviderID: "provider", InstanceID: "conn", ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: `{"max_tokens":4096}`},
		kb, &entity.Document{ID: "doc", KbID: "kb", Name: &name, Status: &active, ParserConfig: entity.JSONMap{}},
	} {
		must(db.Create(v).Error)
	}
	store, err := elasticsearch.NewEngine(serverconfig.ElasticsearchConfig{Hosts: endpoint})
	must(err)
	t.Cleanup(func() { must(store.Close()) })
	base := "multirag_" + owner
	exists, err := store.ChunkStoreExists(ctx, base, "kb")
	if exists || err != nil {
		t.Fatal("index collision", err)
	}
	f.Journal.Event("reserve-research-index", map[string]any{"base": base})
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
		f.Journal.Event("research-index-absent", map[string]any{"base": base})
	})
	rows := []map[string]any{}
	for _, id := range []string{"original", "disabled", "compiled"} {
		row := map[string]any{"id": id, "kb_id": "kb", "doc_id": "doc", "docnm_kwd": name, "content_with_weight": "Atlas manual passage", "content_ltks": "atlas manual passage", "content_sm_ltks": "atlas manual passage", "available_int": 1, "q_4_vec": []float32{1, 0, 0, 0}, "position_int": [][]int{{1, 2, 3, 4, 5}}}
		if id == "disabled" {
			row["available_int"] = 0
		}
		if id == "compiled" {
			row["compile_kwd"] = "structure"
			row["content_with_weight"] = "Atlas generated summary"
		}
		rows = append(rows, row)
	}
	_, err = store.InsertChunks(ctx, rows, base, "kb")
	must(err)
	refresh, err := client.Post(endpoint+"/"+base+"/_refresh", "application/json", nil)
	must(err)
	must(refresh.Body.Close())
	if refresh.StatusCode != 200 {
		t.Fatal(refresh.StatusCode)
	}
	var products []map[string]any
	for _, kind := range []string{"mindmap", "knowledge_graph"} {
		variant := "structure"
		if kind == "mindmap" {
			variant = "mindmap"
		}
		products = append(products, map[string]any{"tenant_id": owner, "kb_id": "kb", "doc_id": "kb", "id": fmt.Sprintf("%064x", len(products)+1), "scope_kwd": "dataset", "available_int": 1, "kc_merged": 1, "compilation_template_kind_kwd": kind, "compile_kwd": variant, "compilation_template_ids": []string{"template"}, "source_doc_ids": []string{"doc"}, "source_chunk_ids": []string{"original", "disabled", "compiled", "missing"}, "kc_name": "Atlas", "content_with_weight": "generated summary"})
	}
	for i, kind := range []string{"wiki_page", "wiki_page_draft"} {
		products = append(products, map[string]any{
			"tenant_id": owner, "kb_id": "kb", "doc_id": "kb", "id": fmt.Sprintf("%064x", i+3), "scope_kwd": "dataset", "available_int": 1,
			"compile_kwd": kind, "kc_kind": "page", "kc_slug": "manual", "kc_title": "Guide", "kc_merged": 1, "content_with_weight": "Atlas generated summary",
			"source_doc_ids": []string{"doc"}, "source_chunk_ids": []string{"disabled", "compiled", "original"}, "q_4_vec": []float32{1, 0, 0, 0},
		})
	}
	data, err := json.Marshal(products)
	must(err)
	must(db.Create(&entity.KnowledgeCompileJob{TenantID: owner, DatasetID: "kb", Revision: 4, Applied: 4, Pending: "[]", Published: string(data)}).Error)
	observed := &observedSearch{DocEngine: store}
	previousService := tool.GetRetrievalService()
	t.Cleanup(func() { tool.SetRetrievalService(previousService) })
	tool.SetRetrievalService(NewCanvasRetrieval(observed))
	state := runtime.NewCanvasState("run", "session")
	state.SetSys("user_id", owner)
	state.SetSys("tenant_id", owner)
	canvas := runtime.WithState(runtime.WithComponentDB(ctx, db), state)
	for _, mode := range []string{agenticrag.Ontology, agenticrag.Mindmap, agenticrag.Sparse, agenticrag.Dense, agenticrag.Hybrid} {
		t.Run(mode, func(t *testing.T) {
			lookup, err := tool.BuildByName(mode, map[string]any{"dataset_ids": []any{"kb"}, "doc_ids": []any{"doc"}})
			if err != nil {
				t.Fatal(err)
			}
			raw := `{"query":"Atlas"}`
			structured := mode == agenticrag.Mindmap || mode == agenticrag.Ontology
			if structured {
				raw = `{"topic":"Atlas"}`
			}
			before := embeds.Load()
			result, err := lookup.(einotool.InvokableTool).InvokableRun(canvas, raw)
			expressions := observed.read()
			t.Log("expressions", expressions)
			if err != nil || !strings.Contains(result, "Atlas manual passage") || !strings.Contains(result, "original") || strings.Contains(result, "summary") || !strings.Contains(result, `"total":1`) {
				t.Fatal(result, err)
			}
			dense, text := strings.Contains(expressions, "MatchDense"), strings.Contains(expressions, "MatchText")
			if dense != (mode == agenticrag.Dense || mode == agenticrag.Hybrid) || text != (mode == agenticrag.Sparse || mode == agenticrag.Hybrid) || (embeds.Load() > before) != dense {
				t.Fatal("unexpected candidates", expressions, embeds.Load()-before)
			}
			if chunks := state.GetRetrievalChunks(); len(chunks) != 1 || chunks[0]["doc_id"] != "doc" {
				t.Fatal(chunks)
			}
		})
	}
	scope := agenticrag.Scope{KB: kb, Documents: []string{"doc"}}
	update := func(v map[string]any) {
		must(db.Model(&entity.KnowledgeCompileJob{}).Where("dataset_id=?", "kb").Updates(v).Error)
	}
	selectRow := func(context.Context, string, string) (string, error) {
		update(map[string]any{"revision": 5})
		return `{"indices":[0]}`, nil
	}
	if _, err = agenticrag.Navigate(ctx, db, observed, owner, scope, agenticrag.Ontology, "Atlas", 1, selectRow); !errors.Is(err, agenticrag.ErrAccess) {
		t.Fatal("revision change", err)
	}
	if found, err := agenticrag.Navigate(ctx, db, observed, owner, scope, agenticrag.Ontology, "Atlas", 1, nil); err != nil || len(found) != 0 {
		t.Fatal("unpublished outline", found, err)
	}
	wikiService := &ChatPipelineService{chunks: NewChunkServiceWithModels(nil, observed)}
	if passages, err := wikiService.researchWiki(ctx, owner, scope, "semantic", nil, 3); err != nil || len(passages) != 0 {
		t.Fatal("pending wiki", passages, err)
	}
	update(map[string]any{"applied": 5})
	before := embeds.Load()
	passages, err := wikiService.researchWiki(ctx, owner, scope, "semantic", []string{"manual"}, 3)
	if err != nil || len(passages) != 1 || passages[0].ID != "original" || passages[0].Revision != 5 || passages[0].Text != "Atlas manual passage" || embeds.Load() != before+1 {
		t.Fatal("wiki source", passages, err)
	}
	if _, err := agenticrag.ReadPublishedSources(ctx, db, observed, owner, scope, 4, []agenticrag.SourceReference{{Documents: []string{"doc"}, Chunks: []string{"original"}}}, 1); !errors.Is(err, agenticrag.ErrAccess) {
		t.Fatal("stale wiki revision", err)
	}
	catalog, err := models.NewProviderManager("configs/models")
	must(err)
	provider := NewModelProviderServiceWithCatalog(catalog, nil)
	service := &ChatPipelineService{modelProviderService: provider, chunks: NewChunkServiceWithModels(provider, observed)}
	dialog := &entity.Chat{ID: "chat", TenantID: owner, TenantLLMID: &chat, KBIDs: entity.JSONSlice{"kb"}, TopN: 8, TopK: 24, SimilarityThreshold: 0, VectorSimilarityWeight: .3, PromptConfig: entity.JSONMap{"system": "Read {knowledge}", "quote": true, "empty_response": "No results."}}
	messages := []map[string]any{{"role": "user", "content": "Atlas", "doc_ids": []string{"doc"}}}
	for _, depth := range []int{1, 2, 3, 4} {
		t.Run(fmt.Sprintf("chat-depth-%d", depth), func(t *testing.T) {
			before := answers.Load()
			var sender func(AnswerFrame) error
			var progress []string
			if depth == 4 {
				sender = func(frame AnswerFrame) error { progress = append(progress, frame.ReasoningContent); return nil }
			}
			result, err := service.AsyncChat(ctx, owner, dialog, messages, map[string]any{"reasoning": depth}, sender)
			if err != nil || !strings.Contains(result.Answer, "Atlas confirmed") || !strings.Contains(fmt.Sprint(result.Reference), "original") || answers.Load()-before != 1 {
				t.Fatal(result, err, answers.Load()-before)
			}
			if depth == 4 && !strings.Contains(strings.Join(progress, " "), "Composing") {
				t.Error(progress)
			}
		})
	}
	t.Run("published-wiki-chat", func(t *testing.T) {
		wikiHint.Store(true)
		defer wikiHint.Store(false)
		before := embeds.Load()
		result, err := service.AsyncChat(ctx, owner, dialog, messages, map[string]any{"reasoning": 4}, nil)
		if err != nil || !strings.Contains(result.Answer, "Atlas confirmed") || !strings.Contains(fmt.Sprint(result.Reference), "original") || embeds.Load() != before+1 {
			t.Fatal(result, err, embeds.Load()-before)
		}
	})
	revoke := func(context.Context, string, string) (string, error) {
		must(db.Model(&entity.Document{}).Where("id=?", "doc").Update("status", "0").Error)
		return `{"indices":[0]}`, nil
	}
	if _, err = agenticrag.Navigate(ctx, db, observed, owner, scope, agenticrag.Ontology, "Atlas", 1, revoke); !errors.Is(err, agenticrag.ErrAccess) {
		t.Fatal("revocation", err)
	}
}
