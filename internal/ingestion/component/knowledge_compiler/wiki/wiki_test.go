package wiki

import (
	"context"
	"strings"
	"testing"

	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

func TestReduceExtracts_MergesProvenance(t *testing.T) {
	reduced := reduceExtracts([]wikiExtract{
		{
			Entities: []wikiEntity{{Name: "Alpha", Type: "thing", SourceChunkIDs: []string{"c1"}}},
			Claims:   []wikiClaim{{Statement: "Alpha exists", Subject: "Alpha", SourceChunkIDs: []string{"c1"}}},
		},
		{
			Entities: []wikiEntity{{Name: "Alpha", Type: "thing", SourceChunkIDs: []string{"c2"}}},
			Claims:   []wikiClaim{{Statement: "Alpha exists", Subject: "Alpha", SourceChunkIDs: []string{"c2"}}},
		},
	})
	if len(reduced.Entities) != 1 {
		t.Fatalf("entities=%d, want 1", len(reduced.Entities))
	}
	if ids := reduced.Entities[0].SourceChunkIDs; len(ids) != 2 {
		t.Fatalf("entity provenance = %#v, want 2 chunk ids", ids)
	}
	if len(reduced.Claims) != 1 || strings.Join(reduced.Claims[0].SourceChunkIDs, ",") != "c1,c2" {
		t.Fatalf("expected one claim with both independent sources, got %#v", reduced.Claims)
	}
}

func TestPackWikiPlanBatches_SplitsLargeInput(t *testing.T) {
	reduced := wikiExtract{
		Entities: []wikiEntity{
			{Name: strings.Repeat("a", 1000)},
			{Name: strings.Repeat("b", 1000)},
			{Name: strings.Repeat("c", 1000)},
		},
	}
	batches := packWikiPlanBatches(reduced, 1)
	if len(batches) < 2 {
		t.Fatalf("expected multiple batches, got %d", len(batches))
	}
}

func TestBuildSourceContext_SelectsKnownChunks(t *testing.T) {
	ctx := buildSourceContext([]common.Chunk{
		{ID: "c1", Text: "alpha text"},
		{ID: "c2", Text: "beta text"},
		{ID: "c3", Text: "gamma text"},
	}, []string{"c2", "c3"})
	if strings.Contains(ctx, "alpha text") {
		t.Fatalf("source context leaked unselected chunk: %q", ctx)
	}
	if !strings.Contains(ctx, "beta text") || !strings.Contains(ctx, "gamma text") {
		t.Fatalf("source context missing selected chunks: %q", ctx)
	}
}

func TestNormalizeWikiPlanPages_FallbacksToEntitiesAndConcepts(t *testing.T) {
	plan := normalizeWikiPlan(wikiPlan{}, "doc-1", wikiExtract{
		Entities: []wikiEntity{{Name: "Alpha", Aliases: []string{"A"}}},
		Concepts: []wikiConcept{{Term: "Beta"}},
	})
	if len(plan.Pages) < 2 {
		t.Fatalf("normalizeWikiPlan generated %d pages, want at least 2", len(plan.Pages))
	}
	if plan.Pages[0].Slug == "" || plan.Pages[1].Slug == "" {
		t.Fatalf("fallback pages missing slugs: %#v", plan.Pages)
	}
}

type reconcileChatStub struct {
	resp string
}

func (s reconcileChatStub) Chat(_ context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	return &common.ChatResponse{Content: s.resp}, nil
}

type reconcileEmbedStub struct{}

func (reconcileEmbedStub) Encode(_ context.Context, texts []string) ([][]float32, error) {
	out := make([][]float32, len(texts))
	for i := range texts {
		out[i] = []float32{0.1, 0.2, 0.3}
	}
	return out, nil
}

func (reconcileEmbedStub) Dimensions() int { return 3 }

type wikiStoreStub struct {
	slugHit *common.WikiPageCandidate
	similar []common.WikiPageCandidate
}

func (s wikiStoreStub) FindSimilarPages(_ context.Context, _, _ string, _ []float32, _ int) ([]common.WikiPageCandidate, error) {
	return s.similar, nil
}

func (s wikiStoreStub) GetPageBySlug(_ context.Context, _, _, slug string) (*common.WikiPageCandidate, error) {
	if s.slugHit != nil && s.slugHit.Slug == slug {
		return s.slugHit, nil
	}
	return nil, nil
}

func TestReconcilePlanPage_MaybeUsesLLMDecision(t *testing.T) {
	p := &wikiPipeline{
		ctx:       context.Background(),
		tenantID:  "t1",
		datasetID: "kb1",
		llmID:     "llm1",
		deps: common.Deps{
			Chat:      reconcileChatStub{resp: `{"action":"UPDATE","slug":"entity/existing","reason":"same entity"}`},
			Embed:     reconcileEmbedStub{},
			WikiPages: wikiStoreStub{similar: []common.WikiPageCandidate{{Slug: "entity/existing", Title: "Existing", Score: 0.81}}},
		},
	}
	got, err := p.reconcilePlanPage(wikiPlanPage{
		Slug:        "entity/new-alpha",
		Title:       "Alpha",
		PageType:    "entity",
		Topic:       "Alpha",
		EntityNames: []string{"Alpha Prime"},
	}, []float32{0.1, 0.2, 0.3})
	if err != nil {
		t.Fatalf("reconcilePlanPage err = %v", err)
	}
	if got == nil || got.Slug != "entity/existing" {
		t.Fatalf("reconcilePlanPage = %#v, want entity/existing", got)
	}
}

func TestReconcilePlanPage_LowScoreSkipsLLM(t *testing.T) {
	p := &wikiPipeline{
		ctx:       context.Background(),
		tenantID:  "t1",
		datasetID: "kb1",
		llmID:     "llm1",
		deps: common.Deps{
			Chat:      reconcileChatStub{resp: `{"action":"UPDATE","slug":"entity/existing","reason":"same entity"}`},
			Embed:     reconcileEmbedStub{},
			WikiPages: wikiStoreStub{similar: []common.WikiPageCandidate{{Slug: "entity/existing", Title: "Existing", Score: 0.6}}},
		},
	}
	got, err := p.reconcilePlanPage(wikiPlanPage{
		Slug:        "entity/new-alpha",
		Title:       "Alpha",
		PageType:    "entity",
		Topic:       "Alpha",
		EntityNames: []string{"Alpha Prime"},
	}, []float32{0.1, 0.2, 0.3})
	if err != nil {
		t.Fatalf("reconcilePlanPage err = %v", err)
	}
	if got != nil {
		t.Fatalf("reconcilePlanPage = %#v, want nil", got)
	}
}

func TestMergeWikiPageContent_PreservesShortExistingPage(t *testing.T) {
	p := &wikiPipeline{
		ctx: context.Background(),
		deps: common.Deps{
			Chat: reconcileChatStub{resp: "# Alpha\n\nAlpha launched a new process in 2026.\n"},
		},
	}
	merged, err := p.mergeWikiPageContent(
		"# Alpha\n\nExisting fact.\n",
		"# Alpha\n\nAlpha launched a new process in 2026.\n",
		"entity/alpha",
	)
	if err != nil {
		t.Fatalf("mergeWikiPageContent err = %v", err)
	}
	if !strings.Contains(merged, "Existing fact.") {
		t.Fatalf("merged page dropped existing content: %q", merged)
	}
	if !strings.Contains(merged, "Alpha launched a new process in 2026.") {
		t.Fatalf("merged page dropped incoming content: %q", merged)
	}
}

func TestMapBatchLimitsEvidenceToItsOwnChunks(t *testing.T) {
	response := `{
        "entities":[{"name":"valid","source_chunk_ids":["forged","c1","c1"]},{"name":"other","source_chunk_id":"c2"}],
        "concepts":[{"term":"untrusted","source_chunk_id":"other-doc"}],
        "claims":[{"statement":"approved","source_chunk_id":"c1"},{"statement":"missing"}],
        "relations":[{"from":"valid","to":"other","source_chunk_id":"forged"}]
    }`
	chunks := []common.Chunk{{ID: "c1", Text: "one"}, {ID: "c2", Text: "two"}}
	p := wikiPipeline{ctx: t.Context(), deps: common.Deps{Chat: reconcileChatStub{resp: response}}, inputs: common.Inputs{Chunks: chunks}, docID: "source"}
	extract, err := p.mapBatch(chunks[:1])
	if err != nil {
		t.Fatal(err)
	}
	if len(extract.Entities) != 1 || extract.Entities[0].Name != "valid" || len(extract.Entities[0].SourceChunkIDs) != 1 || extract.Entities[0].SourceChunkIDs[0] != "c1" || len(extract.Claims) != 1 || extract.Claims[0].Statement != "approved" || len(extract.Relations) != 0 || len(extract.Concepts) != 0 {
		t.Fatalf("unverified provenance reached wiki evidence: %+v", extract)
	}
}

type wikiWriterCapture struct{ systems []string }

func (c *wikiWriterCapture) Chat(_ context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	c.systems = append(c.systems, req.SystemPrompt)
	return &common.ChatResponse{Content: "# Mars\n\nA planet."}, nil
}

func TestWikiWriterUsesSelectedBlueprint(t *testing.T) {
	capture := &wikiWriterCapture{}
	cfg := map[string]any{"instruction": map[string]any{"zh": "先交代背景\n\n再给结论", "en": "English directions"}, "example": "## 火星\n{template_instruction}", "global_rules": "only for extraction"}
	p := &wikiPipeline{
		ctx: t.Context(), deps: common.Deps{Chat: capture}, param: common.Param{Language: "zh"},
		inputs: common.Inputs{VariantSpecific: map[string]any{"parser_config": cfg}},
		plan:   wikiPlan{Pages: []wikiPlanPage{{Slug: "concept/mars", PageType: "concept", Title: "Mars", Action: "CREATE"}}},
	}
	pages, err := p.runRefine()
	if err != nil || len(pages) != 1 || len(capture.systems) != 1 {
		t.Fatalf("writer: %v pages=%d calls=%d", err, len(pages), len(capture.systems))
	}
	prompt := capture.systems[0]
	if !strings.Contains(prompt, "## 火星\n{template_instruction}") || strings.Count(prompt, "先交代背景\n\n再给结论") != 1 || strings.Contains(prompt, "English directions") || strings.Contains(prompt, "only for extraction") {
		t.Fatalf("wrong blueprint: %q", prompt)
	}
	delete(cfg, "example")
	if !strings.Contains(p.wikiRefineSystemPrompt(), wikiRefineWriterExample) || !strings.Contains(p.wikiRefineSystemPrompt(), "再给结论") {
		t.Fatal("instruction-only blueprint lost")
	}
	cfg["instruction"] = " "
	if p.wikiRefineSystemPrompt() != buildWikiRefineWriterSystem("", "") {
		t.Fatal("empty settings must use default writer")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	p.ctx = ctx
	if _, err := p.runRefine(); err != context.Canceled || len(capture.systems) != 1 {
		t.Fatal("cancelled run called writer", err)
	}
}
