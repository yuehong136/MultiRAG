package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"reflect"
	"slices"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/engine"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

type testStore struct {
	engine.DocEngine
	rows                   map[string]map[string]any
	failInsert, failDelete bool
	calls                  int
}

func (s *testStore) InsertChunks(ctx context.Context, rows []map[string]any, base, dataset string) ([]string, error) {
	s.calls++
	for _, r := range rows {
		if r["doc_id"] != dataset || r["kb_id"] != dataset || base != "multirag_t" || r["scope_kwd"] != "dataset" {
			return nil, errors.New("wrong insert scope")
		}
		id := text(r, "id")
		s.rows[id] = r
		if s.failInsert {
			s.failInsert = false
			return []string{id}, nil
		}
	}
	return nil, ctx.Err()
}

func (s *testStore) DeleteChunks(ctx context.Context, filter map[string]any, base, dataset string) (int64, error) {
	s.calls++
	ids := list(filter["id"])
	if filter["doc_id"] != dataset || dataset != "kb" || base != "multirag_t" || len(ids) == 0 {
		return 0, errors.New("broad deletion")
	}
	for _, id := range ids {
		_, wasPresent := s.rows[id]
		delete(s.rows, id)
		if s.failDelete && wasPresent {
			s.failDelete = false
			return 0, errors.New("lost delete acknowledgement")
		}
	}
	return int64(len(ids)), ctx.Err()
}

type merger struct{ failure error }

func (m merger) Chat(ctx context.Context, req kc.ChatRequest) (*kc.ChatResponse, error) {
	if m.failure != nil {
		return nil, m.failure
	}
	if req.LLMID != "chat" {
		return nil, errors.New("wrong model")
	}
	return &kc.ChatResponse{Content: `{"duplicated":true,"merged":{"name":"Earth","description":"A planet."}}`}, ctx.Err()
}
func (m merger) Dimensions() int { return 2 }
func (m merger) Encode(ctx context.Context, text []string) ([][]float32, error) {
	out := make([][]float32, len(text))
	for i := range out {
		out[i] = []float32{0, 1}
	}
	return out, ctx.Err()
}

func fixture(t *testing.T) (consumer, scope, *testStore) {
	t.Helper()
	db := compileDB(t)
	if err := db.AutoMigrate(&entity.CompilationVersion{}); err != nil {
		t.Fatal(err)
	}
	key := scope{"t", "kb"}
	for _, r := range []any{
		&entity.Tenant{ID: "t", LLMID: "chat", EmbdID: "embed"},
		&entity.Knowledgebase{ID: "kb", Name: "business", TenantID: "t", EmbdID: "embed"},
		&entity.Document{ID: "first", KbID: "kb", ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "second", KbID: "kb", ParserConfig: entity.JSONMap{}},
	} {
		if err := db.Create(r).Error; err != nil {
			t.Fatal(err)
		}
	}
	store := &testStore{rows: map[string]map[string]any{}}
	c := consumer{scheduler: scheduler{db: db, ttl: time.Minute}, writer: writer{store, engine.EngineElasticsearch},
		resolve: func(ctx context.Context, _ *gorm.DB, tenant, llm, embedding string) (kc.Deps, error) {
			s, ok := kc.ScopeFromContext(ctx)
			if !ok || tenant != "t" || s.DatasetID != "kb" || llm != "chat" || embedding != "embed" {
				return kc.Deps{}, errInvalidProduct
			}
			return kc.Deps{TenantID: tenant, DatasetID: s.DatasetID, Chat: merger{}, Embed: merger{}}, ctx.Err()
		},
	}
	return c, key, store
}

func requireJob(t *testing.T, c consumer, key scope, revision, applied int64) entity.KnowledgeCompileJob {
	t.Helper()
	var job entity.KnowledgeCompileJob
	if err := key.bind(c.db).Take(&job).Error; err != nil || job.Revision != revision || job.Applied != applied || job.ClaimToken != "" {
		t.Fatal("queue state", err, job.Revision, job.Applied)
	}
	return job
}

func TestCompilationPublicationRecovery(t *testing.T) {
	c, key, store := fixture(t)
	ctx := t.Context()
	v1 := sample(key, "first", "same", "a")
	e := stageRows(t, c.db, key, "first", "one", v1)
	if err := c.process(ctx, key, nil); err != nil {
		t.Fatal(err)
	}
	original := maps.Clone(store.rows)
	one := requireJob(t, c, key, 1, 1)
	if len(store.rows) != 1 || e.Seq != 1 || one.PendingRevision != 0 {
		t.Fatal("initial publication")
	}
	for i := range 2 {
		revision := int64(i + 2)
		attempt := []string{"two", "three"}[i]
		stageRows(t, c.db, key, "first", attempt, sample(key, "first", "updated", "a"), sample(key, "first", "same", "b"))
		store.failInsert, store.failDelete = i == 0, i == 1
		if err := c.process(ctx, key, nil); err == nil {
			t.Fatal("partial index result marked successful")
		}
		failed := requireJob(t, c, key, revision, 1)
		if store.failInsert || store.failDelete || !reflect.DeepEqual(original, store.rows) || failed.Published != one.Published || failed.PendingRevision != revision {
			t.Fatal("lost committed rows after failed swap", i, failed.PendingRevision, store.failInsert, store.failDelete, store.calls, len(store.rows))
		}
	}
	// Emulate a crash after the new index writes but before the SQL commit.
	crashed := requireJob(t, c, key, 3, 1)
	added, err := manifest(key, crashed.Pending)
	if err != nil {
		t.Fatal(err)
	}
	clear(store.rows)
	for _, r := range added {
		store.rows[text(r, "id")] = r
	}
	stageRows(t, c.db, key, "first", "four", v1)
	if err := c.process(ctx, key, nil); err != nil || !reflect.DeepEqual(original, store.rows) {
		t.Fatal("crash repair", err)
	}
	requireJob(t, c, key, 4, 4)
	stageRows(t, c.db, key, "first", "five", sample(key, "first", "shared", "a"), sample(key, "first", "shared", "b"))
	stageRows(t, c.db, key, "second", "six", sample(key, "second", "shared", "a"))
	if err := c.process(ctx, key, nil); err != nil || len(store.rows) != 2 {
		t.Fatal("cross-template merge", err, len(store.rows))
	}
	for _, r := range store.rows {
		ids := list(r["source_doc_ids"])
		if !slices.Equal(ids, list(r["doc_ids_kwd"])) || r["q_2_vec"] == nil {
			t.Fatal("incomplete provenance or embedding")
		}
		if list(r["compilation_template_ids"])[0] == "a" && (!slices.Equal(ids, []string{"first", "second"}) || len(list(r["source_chunk_ids"])) != 2) {
			t.Fatal("lost shared contributors")
		}
	}
	stageRows(t, c.db, key, "first", "")
	if err := c.process(ctx, key, nil); err != nil || len(store.rows) != 1 {
		t.Fatal("mixed contributor deletion", err)
	}
	for _, r := range store.rows {
		if !slices.Equal(list(r["source_doc_ids"]), []string{"second"}) {
			t.Fatal("deleted source still visible")
		}
	}
	stageRows(t, c.db, key, "second", "")
	if err := c.process(ctx, key, nil); err != nil || len(store.rows) != 0 {
		t.Fatal("last withdrawal", err)
	}
	requireJob(t, c, key, 8, 8)
}

func TestCompilationResolvesModelsOnlyToJudgeDistinctCandidates(t *testing.T) {
	c, key, store := fixture(t)
	ctx := t.Context()
	var calls int
	unavailable := errors.New("no tenant chat default")
	c.resolve = func(context.Context, *gorm.DB, string, string, string) (kc.Deps, error) {
		calls++
		return kc.Deps{}, unavailable
	}
	// The document pass may have used its own explicitly configured model.
	// A tenant without a default can still publish completed products.
	stageRows(t, c.db, key, "first", "one", sample(key, "first", "shared", "a"))
	if err := c.process(ctx, key, nil); err != nil || calls != 0 || len(store.rows) != 1 {
		t.Fatal("single product unexpectedly needed a judge", err, calls)
	}
	stageRows(t, c.db, key, "second", "two", sample(key, "second", "shared", "a"), sample(key, "second", "other", "b"))
	if err := c.process(ctx, key, nil); err != nil || calls != 0 || len(store.rows) != 2 {
		t.Fatal("exact matches or separate templates needed a judge", err, calls)
	}
	before := maps.Clone(store.rows)
	stageRows(t, c.db, key, "second", "three", sample(key, "second", "similar", "a"))
	if err := c.process(ctx, key, nil); !errors.Is(err, unavailable) || calls != 1 || !reflect.DeepEqual(store.rows, before) {
		t.Fatal("semantic merge bypassed unavailable judge", err, calls)
	}
	requireJob(t, c, key, 3, 2)
}

func TestCompilationSemanticMergeHonorsScope(t *testing.T) {
	c, key, store := fixture(t)
	ctx := t.Context()
	for _, doc := range []string{"first", "second"} {
		r := sample(key, doc, `{"name":"`+doc+`","description":"planet"}`, "concepts")
		r["kc_kind"], r["kc_name"] = "entity", doc
		stageRows(t, c.db, key, doc, "attempt", r)
	}
	if err := c.process(ctx, key, nil); err != nil || len(store.rows) != 1 {
		t.Fatal("semantic merge failed", err, len(store.rows))
	}
	for _, row := range store.rows {
		if len(list(row["source_doc_ids"])) != 2 || row["name_kwd"] != "earth" || !reflect.DeepEqual(row["q_2_vec"], []any{float64(0), float64(1)}) {
			t.Fatal(row)
		}
	}
	before := maps.Clone(store.rows)
	updated := sample(key, "first", `{"name":"changed","description":"planet"}`, "concepts")
	updated["kc_kind"], updated["kc_name"] = "entity", "changed"
	stageRows(t, c.db, key, "first", "new", updated)
	c.resolve = nil
	if err := c.process(ctx, key, nil); err == nil || !reflect.DeepEqual(before, store.rows) {
		t.Fatal("missing model published")
	}
	stageRows(t, c.db, key, "first", "retry", sample(key, "first", "retry", "x"))
	if err := c.db.Model(&entity.Knowledgebase{}).Where("id=?", "kb").Update("tenant_id", "other").Error; err != nil {
		t.Fatal(err)
	}
	if err := c.process(ctx, key, nil); err == nil || !reflect.DeepEqual(before, store.rows) {
		t.Fatal("changed ownership published")
	}
	if _, err := manifest(scope{"other", "kb"}, requireJob(t, c, key, 4, 2).Published); err == nil {
		t.Fatal("cross-tenant read")
	}
}

func TestWikiHistoryAndParentLinks(t *testing.T) {
	c, key, store := fixture(t)
	wiki := sample(key, "first", "# Earth", "pages")
	wiki["compile_kwd"], wiki["compilation_template_kind_kwd"], wiki["kc_kind"] = "wiki_page", "wiki", "page"
	wiki["kc_title"], wiki["kc_slug"] = "Earth", "planet"
	child := maps.Clone(wiki)
	child["content_with_weight"], child["kc_kind"], child["parent_kwd"], child["id"] = "Surface", "section", wiki["id"], "child"
	stageRows(t, c.db, key, "first", "v1", child, wiki)
	ctx := t.Context()
	if err := c.process(ctx, key, nil); err != nil || len(store.rows) != 2 {
		t.Fatal(err, len(store.rows))
	}
	for _, row := range store.rows {
		if row["kc_kind"] == "section" && store.rows[text(row, "parent_kwd")]["kc_kind"] != "page" {
			t.Fatal("dangling parent")
		}
	}
	var version entity.CompilationVersion
	if err := c.db.Take(&version).Error; err != nil || version.FileID != WikiFileID("t", "kb", "concept", "planet") || version.Snapshot["content_after"] != "# Earth" || version.Snapshot["slug"] != "concept/planet" {
		t.Fatal(err, version)
	}
	scope := kc.Scope{TenantID: "t", DatasetID: "kb", DocID: "first", TemplateIDs: []string{"pages"}}
	history := NewHistory(c.db, scope)
	page, err := history.GetPageBySlug(ctx, "t", "kb", "planet")
	if err != nil || page == nil || page.Title != "Earth" || page.ContentMD != "# Earth" {
		t.Fatal("page", err, page)
	}
	if pages, err := history.FindSimilarPages(ctx, "t", "kb", []float32{1, 1}, 2); err != nil || len(pages) != 1 || pages[0].ID != page.ID {
		t.Fatal(pages, err)
	}
	if hits, err := history.TopKHistory(ctx, "t", "kb", "wiki", []float32{1, 1}, 2, .9); err != nil || len(hits) != 0 {
		t.Fatal("own retry deduplicated against itself")
	}
	if _, err := history.GetPageBySlug(ctx, "t", "other", "planet"); err == nil {
		t.Fatal("cross dataset")
	}
	scope.TemplateIDs = []string{"other"}
	if p, err := NewHistory(c.db, scope).GetPageBySlug(ctx, "t", "kb", "planet"); err != nil || p != nil {
		t.Fatal("cross template")
	}
	update := maps.Clone(wiki)
	update["id"], update["doc_id"], update["source_doc_ids"], update["content_with_weight"] = "new", "second", []string{"second"}, "# Earth updated"
	stageRows(t, c.db, key, "second", "v2", update)
	if err := c.process(ctx, key, nil); err != nil || len(store.rows) != 1 {
		t.Fatal("stale section", err, len(store.rows))
	}
	if page, err = history.GetPageBySlug(ctx, "t", "kb", "planet"); err != nil || page == nil || page.ContentMD != "# Earth updated" {
		t.Fatal(page, err)
	}
}

func TestCompilationProductPreservesTemplateKind(t *testing.T) {
	key := scope{"t", "kb"}
	for kind, want := range map[string]kc.Variant{"tree": kc.VariantTree, "knowledge_graph": kc.VariantStructure, "session_graph": kc.VariantStructure, "session_essence": kc.VariantStructure, "page_index": kc.VariantStructure, "timeline": kc.VariantStructure, "list": kc.VariantStructure, "set": kc.VariantStructure, "mind_map": kc.VariantMindmap, "wiki": kc.VariantWiki} {
		row := sample(key, "first", "content", "a")
		row["kb_id"], row["compilation_template_kind_kwd"] = "kb", kind
		got, err := product(key, "first", row)
		if err != nil || got.Variant != want || got.TemplateKind != kind || !slices.Equal(list(got.Meta["compilation_template_ids"]), []string{"a"}) {
			t.Fatal(kind, got, err)
		}
	}
}

func TestCompilationProductValidation(t *testing.T) {
	key := scope{"t", "kb"}
	clean := sample(key, "first", "content", "a")
	clean["kb_id"] = "kb"
	for _, bad := range []map[string]any{{"q_2_vec": []float64{1}}, {"q_3_vec": []int{1, 2, 3}}, {"q_2_vec": []any{1, nil}}, {"tenant_id": "other"}, {"doc_id": "other"}, {"compilation_template_ids": []any{1}}, {"content_with_weight": " "}} {
		m := maps.Clone(clean)
		maps.Copy(m, bad)
		data, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		var row map[string]any
		if err = json.Unmarshal(data, &row); err != nil {
			t.Fatal(err)
		}
		if _, err = product(key, "first", row); err == nil {
			t.Fatal("malformed product accepted", bad)
		}
	}
	if err := datasetIDs(key, []kc.Product{{ID: "a", ParentID: "b"}, {ID: "b", ParentID: "a"}}); err == nil {
		t.Fatal("cyclic parents")
	}
	if _, err := manifest(key, "null"); err == nil {
		t.Fatal("malformed manifest")
	}
}
