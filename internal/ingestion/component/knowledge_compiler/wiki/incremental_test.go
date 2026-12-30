package wiki

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"unicode/utf8"

	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

type wikiProbe struct {
	mu                           sync.Mutex
	maps, plans, drafts, vectors int
	inputs                       []string
	fail                         string
	separate                     bool
}

func (m *wikiProbe) Chat(_ context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var body string
	switch req.SystemPrompt {
	case wikiMapSystem:
		m.maps++
		switch {
		case m.fail == "ungrounded":
			body = `{"concepts":[{"term":"Mars","source_chunk_id":"elsewhere"}]}`
		case m.fail == "map":
			return nil, errors.New("extract failed")
		case strings.Contains(req.UserPrompt, "Evidence A"):
			body = `{"concepts":[{"term":"Mars","source_chunk_id":"a"}],"topics":["Astronomy","Mars"]}`
		case strings.Contains(req.UserPrompt, "Evidence B"):
			body = `{"concepts":[{"term":"Pluto","source_chunk_id":"b"}],"topics":["Outer planets"]}`
		case strings.Contains(req.UserPrompt, "Evidence C"):
			body = `{"concepts":[{"term":"Mars","source_chunk_id":"c"}],"claims":[{"statement":"Unique fact.","subject":"Mars","source_chunk_id":"c"}]}`
		case strings.Contains(req.UserPrompt, "Evidence D"):
			body = `{"concepts":[{"term":"Mars","source_chunk_id":"d"},{"term":"Pluto","source_chunk_id":"d"}],"relations":[{"from":"Pluto","to":"Mars","type":"orbits","source_chunk_id":"d"}]}`
		default:
			return nil, errors.New("unexpected MAP")
		}
	case wikiPlanSystem:
		m.plans++
		switch m.fail {
		case "plan":
			body = `{"pages":[{"title":"Phantom","entity_names":["Unknown"]}]}`
		case "empty":
			body = `{"pages":[]}`
		case "membership":
			body = `{"pages":[{"title":"Mars","entity_names":true}]}`
		case "standalone":
			body = `{"pages":[{"title":"Pluto","page_type":"topic","entity_names":["Pluto"]}]}`
		case "partial":
			body = `{"pages":[{"title":"Red planet","page_type":"topic","entity_names":["Mars"]}]}`
		default:
			body = `{"pages":[{"title":"Worlds","page_type":"topic","entity_names":["Mars","Pluto","Unknown"]}]}`
		}
	default:
		m.drafts++
		m.inputs = append(m.inputs, req.UserPrompt)
		if m.fail == "writer" {
			body = "**ERROR** generation failed"
		} else {
			body = "# Article\n\nGenerated facts. [[concept/missing|Ignore me]]."
		}
	}
	return &common.ChatResponse{Content: body}, nil
}

func (m *wikiProbe) Dimensions() int { return 2 }
func (m *wikiProbe) Encode(_ context.Context, texts []string) ([][]float32, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail == "vectors" {
		return nil, errors.New("embedding failed")
	}
	m.vectors += len(texts)
	var vectors [][]float32
	for _, text := range texts {
		if text == "Pluto" && m.separate {
			vectors = append(vectors, []float32{0, 1})
			continue
		}
		vectors = append(vectors, []float32{1, 0})
	}
	return vectors, nil
}

func (m *wikiProbe) source(doc string, mode any) Source {
	id := strings.ToLower(doc)
	return Source{
		TemplateID: "template-" + id,
		Deps:       common.Deps{TenantID: "tenant", DatasetID: "dataset", Chat: m, Embed: m},
		Param:      common.Param{LLMID: "chat", EmbeddingModel: "embedding", Language: "en"},
		Inputs:     common.Inputs{DocID: doc, Chunks: []common.Chunk{{ID: id, Text: "Evidence " + doc}}, VariantSpecific: map[string]any{"parser_config": map[string]any{"mode": mode}}},
	}
}

func (m *wikiProbe) assert(t *testing.T, maps, plans, drafts, vectors int) {
	t.Helper()
	if m.maps != maps || m.plans != plans || m.drafts != drafts || m.vectors != vectors {
		t.Fatalf("calls MAP/PLAN/REFINE/EMBED=%d/%d/%d/%d want %d/%d/%d/%d", m.maps, m.plans, m.drafts, m.vectors, maps, plans, drafts, vectors)
	}
}

func published(result Result) []map[string]any {
	rows := slices.Clone(result.Retained)
	for _, product := range result.Products {
		row := map[string]any{"id": product.ID, "compile_kwd": "wiki_page", "tenant_id": product.TenantID, "kb_id": "dataset", "doc_id": product.DocID, "parent_kwd": product.ParentID, "content_with_weight": product.Content, "q_2_vec": product.Vector}
		for k, v := range product.Meta {
			row["kc_"+k] = v
		}
		rows = append(rows, row)
	}
	return rows
}

func compile(t *testing.T, prior Result, sources ...Source) Result {
	t.Helper()
	got, err := RunIncremental(t.Context(), sources, prior.State, published(prior))
	if err != nil {
		t.Fatal(err)
	}
	return got
}

func TestWikiIncrementalPreservesManualEditsAndRetractsOnlyLostEvidence(t *testing.T) {
	m := &wikiProbe{}
	a, b, c := m.source("A", nil), m.source("B", " entity "), m.source("C", "ENTITY")
	first := compile(t, Result{}, a)
	m.assert(t, 1, 0, 1, 2)
	if len(first.Products) != 2 || first.Products[0].Meta["topic"] != "Astronomy" || strings.Contains(first.Products[0].Content, "concept/missing") || first.Products[1].ParentID != first.Products[0].ID {
		t.Fatalf("first %#v", first.Products)
	}
	old := published(first)[0]
	old["kc_manual_edit"], old["content_with_weight"], old["q_2_vec"] = true, "Reviewed.", []float32{0, 1}
	manual := Result{State: first.State, Retained: []map[string]any{old}}
	same := compile(t, manual, a)
	m.assert(t, 1, 0, 1, 2)
	if same.State != first.State || !reflect.DeepEqual(same.Retained, manual.Retained) || len(same.Products) != 0 {
		t.Fatal("manual article changed")
	}
	added := compile(t, same, b, a)
	m.assert(t, 2, 0, 2, 4)
	if !reflect.DeepEqual(added.Retained, manual.Retained) || len(added.Products) != 2 || added.Products[0].Meta["slug"] != "pluto" {
		t.Fatal("unrelated addition altered reviewed article")
	}
	shared := compile(t, added, c, a, b)
	m.assert(t, 3, 0, 3, 6)
	if len(shared.Retained) != 2 || !strings.Contains(m.inputs[2], "Unique fact.") || strings.Contains(m.inputs[2], "Reviewed.") || strings.Contains(m.inputs[2], "Evidence B") {
		t.Fatal("writer saw unrelated or historic material")
	}
	if !reflect.DeepEqual(shared.Products[0].Meta["source_doc_ids"], []string{"A", "C"}) || !reflect.DeepEqual(shared.Products[0].Meta["compilation_template_ids"], []string{"template-a", "template-c"}) {
		t.Fatal("wrong provenance")
	}
	removed := compile(t, shared, b, a)
	m.assert(t, 3, 0, 4, 8)
	if strings.Contains(m.inputs[3], "Unique fact.") || strings.Contains(m.inputs[3], "Evidence C") || !strings.Contains(m.inputs[3], "Evidence A") {
		t.Fatal("source reintroduced")
	}
	a.Inputs.Chunks[0].Text = "Evidence A with changed content"
	changed := compile(t, removed, b, a)
	m.assert(t, 4, 0, 5, 10)
	if !strings.Contains(m.inputs[4], "changed content") {
		t.Fatal("same ID rewrite reused stale MAP")
	}
	a.config()["instruction"] = "new template"
	changed = compile(t, changed, a, b)
	a.Param.LLMID = "other"
	changed = compile(t, changed, a, b)
	a.Param.Language = "zh"
	changed = compile(t, changed, a, b)
	m.assert(t, 7, 0, 8, 16)
	one := compile(t, changed, b)
	if len(one.Retained) != 2 || one.Retained[0]["kc_slug"] != "pluto" {
		t.Fatal("orphaned article or deleted sibling")
	}
	empty := compile(t, one)
	if empty.State != "{}" || len(empty.Products)+len(empty.Retained) != 0 {
		t.Fatal("last source retained")
	}
	m.assert(t, 7, 0, 8, 16)
}

func TestWikiIncrementalTopicPlanningSwitchAndCoverage(t *testing.T) {
	model := &wikiProbe{}
	a, b := model.source("A", "entity"), model.source("B", nil)
	baseline := compile(t, Result{}, a, b)
	model.assert(t, 2, 0, 2, 4)
	a.config()["mode"], b.config()["mode"] = " Topic ", "topic"
	topic := compile(t, baseline, a, b)
	model.assert(t, 4, 1, 3, 8)
	if len(topic.Products) != 2 || len(topic.Retained) != 0 || topic.Products[0].Meta["page_type"] != "topic" || topic.Products[0].Meta["slug"] != "worlds" || !reflect.DeepEqual(topic.Products[0].Meta["entity_names"], []string{"Mars", "Pluto"}) {
		t.Fatal("ungrounded plan")
	}
	same := compile(t, topic, b, a)
	model.assert(t, 4, 1, 3, 8)
	if same.State != topic.State || len(same.Retained) != 2 {
		t.Fatal("warm topic performed work")
	}
	a.config()["mode"], b.config()["mode"] = "entity", "entity"
	restored := compile(t, same, b, a)
	model.assert(t, 6, 1, 5, 12)
	if len(restored.Products) != 4 || len(restored.Retained) != 0 {
		t.Fatal("mode switch left stale page")
	}
	model.fail = "partial"
	partial := compile(t, Result{}, model.source("A", "topic"), model.source("B", "topic"))
	if len(partial.Products) != 4 || partial.Products[0].Meta["slug"] != "red-planet" || partial.Products[2].Meta["slug"] != "pluto" {
		t.Fatal("omitted member lost")
	}
}

func TestWikiIncrementalRejectsInvalidSourcesBeforeCallingModels(t *testing.T) {
	m := &wikiProbe{}
	cases := [][]Source{
		{m.source("A", "entity"), m.source("B", "topic")},
		{m.source("A", true)}, {m.source("A", "unknown")}, {m.source("A", nil), m.source("A", nil)},
		{m.source("A", nil), m.source("B", nil)}, {m.source("A", nil)}, {m.source("A", nil), m.source("B", nil)},
	}
	cases = append(cases, []Source{m.source("A", nil)})
	cases[7][0].Inputs.Chunks = nil
	cases[4][1].Deps.TenantID = "foreign"
	cases[5][0].config()["plan"] = false
	cases[6][1].Inputs.Chunks[0].ID = "a"
	for i, inputs := range cases {
		if result, err := RunIncremental(t.Context(), inputs, "", nil); err == nil || result.State != "" {
			t.Fatalf("accepted invalid input %d", i)
		}
	}
	m.assert(t, 0, 0, 0, 0)
}

func TestWikiIncrementalErrorsNeverReturnPartialPublication(t *testing.T) {
	for _, fail := range []string{"map", "ungrounded", "plan", "empty", "membership", "writer", "vectors", "cancel", "state", "foreign"} {
		t.Run(fail, func(t *testing.T) {
			m := &wikiProbe{fail: fail}
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			if fail == "cancel" {
				cancel()
			}
			state := ""
			if fail == "state" {
				state = "{"
			}
			if fail == "foreign" {
				state = `{"TenantID":"other","DatasetID":"dataset"}`
			}
			result, err := RunIncremental(ctx, []Source{m.source("A", "topic")}, state, nil)
			if err == nil || !reflect.DeepEqual(result, Result{}) {
				t.Fatalf("unexpected %#v error %v", result, err)
			}
		})
	}
}

func TestWikiIncrementalRelationsAndAliasesUseRealCitations(t *testing.T) {
	m := &wikiProbe{}
	joined := compile(t, Result{}, m.source("A", nil), m.source("B", nil), m.source("D", nil))
	if len(joined.Products) != 6 {
		t.Fatal("each related article should have two sections")
	}
	for _, product := range joined.Products {
		if product.ParentID != "" {
			continue
		}
		other := "mars"
		if product.Meta["slug"] == "mars" {
			other = "pluto"
		}
		if !strings.Contains(product.Content, "artifact/dataset/concept/"+other) || !reflect.DeepEqual(product.Meta["outlinks"], []string{"concept/" + other}) {
			t.Fatalf("missing relation in %#v", product)
		}
	}
	detached := compile(t, joined, m.source("A", nil), m.source("B", nil))
	if len(detached.Products) != 4 {
		t.Fatal("relation endpoints were not refreshed")
	}
	for _, product := range detached.Products {
		if strings.Contains(product.Content, "artifact/") {
			t.Fatal("unavailable link survived")
		}
	}
	ex := reduceExtracts([]wikiExtract{{Entities: []wikiEntity{
		{Name: "Acme", Type: "org", SourceChunkIDs: []string{"a"}},
		{Name: "AC", Type: "org", SourceChunkIDs: []string{"b"}},
		{Name: "公司", Type: "org", Aliases: []string{"AC", "Acme"}, SourceChunkIDs: []string{"c"}},
		{Name: "公司", Type: "person", SourceChunkIDs: []string{"d"}},
	}, Concepts: []wikiConcept{{Term: "公司", SourceChunkIDs: []string{"e"}}}}})
	if len(ex.Entities) != 2 || len(candidates(ex)) != 3 || fmt.Sprint(ex.Entities[0].SourceChunkIDs) != "[b a c]" {
		t.Fatalf("alias merge %#v", ex)
	}
}

func TestWikiIncrementalTopicUsesContributingModels(t *testing.T) {
	left := &wikiProbe{separate: true, fail: "partial"}
	right := &wikiProbe{separate: true, fail: "standalone"}
	a, b := left.source("A", "topic"), right.source("B", "topic")
	b.Param.LLMID = "pluto-model"
	cold := compile(t, Result{}, a)
	left.assert(t, 1, 1, 1, 3)
	added := compile(t, cold, b, a)
	left.assert(t, 1, 1, 1, 6)
	right.assert(t, 1, 1, 1, 0)
	if !reflect.DeepEqual(added.Retained, published(cold)) || len(added.Products) != 2 || added.Products[0].Meta["slug"] != "pluto" {
		t.Fatal("the second planner rewrote an unrelated page")
	}
	removed := compile(t, added, b)
	left.assert(t, 1, 1, 1, 6)
	right.assert(t, 1, 1, 1, 0)
	if len(removed.Products) != 0 || len(removed.Retained) != 2 || removed.Retained[0]["kc_slug"] != "pluto" {
		t.Fatal("removing the former first model invalidated the unchanged community")
	}
}

func TestWikiIncrementalReviewRemovesLostTargetOnly(t *testing.T) {
	m := &wikiProbe{}
	a, b := m.source("A", nil), m.source("B", nil)
	cold := compile(t, Result{}, a, b)
	old := published(cold)[0]
	old["kc_content_md_raw"] = "Reviewed article. [[concept/pluto|Dwarf planet]]."
	old["kc_outlinks"] = []string{"concept/pluto"}
	old["kc_manual_edit"] = true
	manual := Result{State: cold.State, Retained: []map[string]any{old}}
	rebuilt := compile(t, manual, a)
	// The reviewed text has no Markdown heading. The editor already dropped
	// the old generated sections, so only the article should be embedded.
	m.assert(t, 2, 0, 2, 5)
	if len(rebuilt.Products) != 1 || rebuilt.Products[0].Meta["kind"] != "page" || len(parseWikiStrings(rebuilt.Products[0].Meta["outlinks"])) != 0 || rebuilt.Products[0].Meta["manual_edit"] != true || rebuilt.Products[0].Content != "Reviewed article. Dwarf planet." {
		t.Fatalf("manual edit %#v", rebuilt.Products)
	}
}

func TestWikiArticleIdentityIgnoresProvenanceAndWidth(t *testing.T) {
	extract := reduceExtracts([]wikiExtract{{Entities: []wikiEntity{
		{Name: "ＡＣ", Type: "org", SourceChunkIDs: []string{"a"}},
		{Name: "AC", Type: "org", SourceChunkIDs: []string{"b"}},
		{Name: "A.C.", Type: "org", SourceChunkIDs: []string{"c"}},
	}}})
	pages := candidates(extract)
	if len(pages) != 2 || pages[0].page.key() != "entity/org/ac" || !strings.HasPrefix(pages[1].page.key(), "entity/org/ac-") {
		t.Fatalf("bad canonical keys %#v", pages)
	}
	for i := range extract.Entities {
		extract.Entities[i].SourceChunkIDs = []string{"new"}
	}
	if candidates(extract)[1].page.key() != pages[1].page.key() {
		t.Fatal("changing source renamed the page")
	}
	if summary := firstParagraph("•1" + strings.Repeat("中文", 250)); len(summary) > 300 || !utf8.ValidString(summary) {
		t.Fatal("summary split a rune")
	}
}
