//go:build integration

package knowledgecompile

import (
	"context"
	"errors"
	"reflect"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/testsupport/scratch"
)

// Only the upstream model is controlled. The scheduler, embedding adapter,
// publication, version history and independent search reads use real stores.
type publicationChat struct {
	merger
	maps, plans, drafts atomic.Int32
	fail                atomic.Bool
}

func (m *publicationChat) Chat(ctx context.Context, r kc.ChatRequest) (*kc.ChatResponse, error) {
	if m.fail.Load() {
		return nil, errors.New("private upstream detail")
	}
	var result string
	switch {
	case r.JSONMode && strings.Contains(r.UserPrompt, "Extract all knowledge"):
		m.maps.Add(1)
		switch {
		case strings.Contains(r.UserPrompt, "[CHUNK_ID a]"):
			result = `{"concepts":[{"term":"Mars","source_chunk_id":"a"}]}`
		case strings.Contains(r.UserPrompt, "[CHUNK_ID b]"):
			result = `{"concepts":[{"term":"Pluto","source_chunk_id":"b"}]}`
		default:
			return nil, errors.New("unexpected evidence")
		}
	case r.JSONMode:
		m.plans.Add(1)
		result = `{"pages":[{"title":"Worlds","page_type":"topic","entity_names":["Mars","Pluto"]}]}`
	default:
		m.drafts.Add(1)
		switch {
		case strings.Contains(r.UserPrompt, "Worlds"):
			result = "# Worlds\n\nThe two worlds."
		case strings.Contains(r.UserPrompt, "Evidence B"):
			result = "# Pluto\n\nOuter planets."
		default:
			result = "# Mars\n\nRed planet."
		}
	}
	return &kc.ChatResponse{Content: result}, ctx.Err()
}

type publicationStore struct {
	engine.DocEngine
	failAfterInsert bool
}

func (s *publicationStore) InsertChunks(ctx context.Context, rows []map[string]any, base, dataset string) ([]string, error) {
	failed, err := s.DocEngine.InsertChunks(ctx, rows, base, dataset)
	if s.failAfterInsert && err == nil {
		s.failAfterInsert = false
		return nil, errors.New("lost index acknowledgement")
	}
	return failed, err
}

func TestWikiPublicationScratch(t *testing.T) {
	f := scratch.New(t)
	key, index, admin := scratchCompilationIndex(t, f)
	ctx, db := t.Context(), f.DB
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(db.AutoMigrate(&entity.Knowledgebase{}, &entity.Tenant{}, &entity.Document{}, &entity.UserTenant{}, &entity.Task{}, &entity.UserCanvas{}, &entity.CompilationTemplateGroup{}, &entity.KnowledgeCompileJob{}, &entity.KnowledgeCompileDoc{}, &entity.CompilationVersion{}))
	tenant := &entity.Tenant{ID: key.TenantID, LLMID: "chat", EmbdID: "embed"}
	kb := &entity.Knowledgebase{ID: key.DatasetID, TenantID: key.TenantID, Name: "Publication", EmbdID: "embed"}
	must(db.Create(tenant).Error)
	must(db.Create(kb).Error)
	templates := func(mode string) entity.JSONSlice {
		return entity.JSONSlice{map[string]any{"id": "article", "kind": "wiki", "name": "Article", "config": map[string]any{"mode": mode}}}
	}
	group := &entity.CompilationTemplateGroup{ID: "wiki", TenantID: key.TenantID, Name: "Encyclopedia", Scope: "dataset", Templates: templates("entity")}
	must(db.Create(group).Error)
	doc := func(id, chunk, value string) {
		t.Helper()
		active, done := "1", "3"
		must(db.Create(&entity.Document{ID: id, KbID: key.DatasetID, Status: &active, Run: &done, ParserConfig: entity.JSONMap{"compilation_template_group_id": []string{"wiki"}}}).Error)
		rows := []map[string]any{{"id": chunk, "doc_id": id, "kb_id": key.DatasetID, "content_with_weight": value, "available_int": 1, "chunk_order_int": 0, "q_2_vec": []float64{1, 0}}}
		rejected, err := index.InsertChunks(ctx, rows, "multirag_"+key.TenantID, key.DatasetID)
		must(err)
		if len(rejected) > 0 {
			t.Fatal(rejected)
		}
		must(admin("POST", "/_refresh"))
	}
	doc("first", "a", "Evidence A")
	model := &publicationChat{}
	store := &publicationStore{DocEngine: index}
	var beforeModel func() error
	w := consumer{scheduler: scheduler{db: db, ttl: time.Minute}, writer: writer{store, engine.EngineElasticsearch}, resolve: func(ctx context.Context, _ *gorm.DB, tenantID, llm, embed string) (kc.Deps, error) {
		scope, ok := kc.ScopeFromContext(ctx)
		if !ok || tenantID != key.TenantID || scope.DatasetID != key.DatasetID || scope.Variant != kc.VariantWiki || llm != "chat" || embed != "embed" {
			return kc.Deps{}, errInvalidProduct
		}
		if fn := beforeModel; fn != nil {
			beforeModel = nil
			if err := fn(); err != nil {
				return kc.Deps{}, err
			}
		}
		return kc.Deps{TenantID: tenantID, DatasetID: key.DatasetID, Chat: model, Embed: model}, nil
	}}
	readKB := func() *entity.Knowledgebase {
		t.Helper()
		var current entity.Knowledgebase
		must(db.Where("id=?", kb.ID).Take(&current).Error)
		return &current
	}
	queue := func(actor string) (string, error) {
		var id string
		err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
			var current entity.Knowledgebase
			if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=?", kb.ID).Take(&current).Error; err != nil {
				return err
			}
			var err error
			var event *Event
			id, event, err = QueueWiki(ctx, tx, &current, actor)
			if err == nil && (event == nil || !event.valid() || event.TenantID != key.TenantID || event.DatasetID != key.DatasetID) {
				return errInvalidProduct
			}
			return err
		})
		return id, err
	}
	start := func() string { t.Helper(); id, err := queue(key.TenantID); must(err); return id }
	trace := func(id string, progress float64) {
		t.Helper()
		current := readKB()
		task, err := TraceWiki(db, current)
		must(err)
		if task == nil || task.ID != id || task.Progress != progress || task.ProgressMsg == nil || strings.Contains(*task.ProgressMsg, "private") || progress == 1 && current.WikiTaskFinishAt == nil {
			t.Fatalf("trace %v %+v", progress, task)
		}
	}
	read := func() entity.KnowledgeCompileJob {
		t.Helper()
		var row entity.KnowledgeCompileJob
		must(key.bind(db).Take(&row).Error)
		return row
	}
	versions := func() int64 {
		t.Helper()
		var count int64
		must(db.Model(&entity.CompilationVersion{}).Where("tenant_id=? AND kb_id=?", key.TenantID, key.DatasetID).Count(&count).Error)
		return count
	}
	live := func() []string {
		t.Helper()
		must(admin("POST", "/_refresh"))
		entries, err := index.Search(ctx, &types.SearchRequest{IndexNames: []string{w.base(kb)}, KbIDs: []string{key.DatasetID}, Filter: map[string]any{"compile_kwd": "wiki_page", "doc_id": key.DatasetID}, Limit: 32})
		must(err)
		if entries == nil || int64(len(entries.Chunks)) != entries.Total {
			t.Fatal("incomplete ES readback")
		}
		var ids []string
		for _, r := range entries.Chunks {
			if r["q_2_vec"] == nil || r["kb_id"] != key.DatasetID || len(list(r["source_doc_ids"])) == 0 || !slices.Equal(list(r["compilation_template_ids"]), []string{"article"}) {
				t.Fatalf("lost provenance %#v", r)
			}
			ids = append(ids, text(r, "id"))
		}
		slices.Sort(ids)
		return ids
	}
	refresh := func(id string) {
		t.Helper()
		must(db.Transaction(func(tx *gorm.DB) error {
			e, err := RefreshDocument(tx, key.TenantID, key.DatasetID, id)
			if err == nil && e == nil {
				return errors.New("Wiki-only source did not wake job")
			}
			return err
		}))
		must(w.process(ctx, key, nil))
	}
	if _, err := queue("stranger"); !errors.Is(err, ErrWikiAccess) {
		t.Fatal("unauthorized", err)
	}
	initial := start()
	if _, err := queue(key.TenantID); !errors.Is(err, ErrWikiBusy) {
		t.Fatal("duplicate accepted", err)
	}
	trace(initial, 0)
	must(w.process(ctx, key, nil))
	trace(initial, 1)
	first := read()
	if first.Applied != first.Revision || first.PendingRevision != 0 || first.WikiState == "" || first.WikiState == "{}" || len(live()) != 2 || versions() != 1 || model.maps.Load() != 1 || model.plans.Load() != 0 {
		t.Fatal("missing first publication")
	}
	must(w.process(ctx, key, nil))
	if read().Published != first.Published || model.maps.Load() != 1 || versions() != 1 {
		t.Fatal("duplicate wake wrote again")
	}
	t.Log("bound task and single publication survived duplicate delivery")
	pub, err := ReadPublication(ctx, db, key.TenantID, key.DatasetID)
	must(err)
	var page string
	for _, row := range pub.Rows {
		if row["kc_kind"] == "page" {
			page = text(row, "id")
		}
	}
	saved, err := EditWikiPage(ctx, db, index, kb, pub, page, WikiEdit{Content: "# Mars\n\nHand edited.", Author: key.TenantID}, func(context.Context, string) ([]float32, error) { return []float32{0.8, 0.6}, nil }, func(*gorm.DB) error { return nil })
	must(err)
	if len(live()) != 1 || versions() != 2 || read().WikiState != first.WikiState {
		t.Fatal("manual version or state missing")
	}
	doc("second", "b", "Evidence B")
	refresh("second")
	ids := live()
	if len(ids) != 3 || !slices.Contains(ids, text(saved, "id")) || versions() != 3 || model.maps.Load() != 2 || !strings.Contains(read().Published, "Hand edited.") {
		t.Fatal("unrelated edit lost", ids, versions(), model.maps.Load())
	}
	// A normal contribution must neither replace incremental pages nor trigger MAP again.
	stageRows(t, db, key, "first", "ordinary", sample(key, "first", "Ordinary structure", "list"))
	must(w.process(ctx, key, nil))
	if !reflect.DeepEqual(live(), ids) || versions() != 3 || model.maps.Load() != 2 || !strings.Contains(read().Published, "Ordinary structure") {
		t.Fatal("mixed publication not retained")
	}
	t.Log("manual page and its version retained across unrelated Wiki and structure changes")
	before := read()
	unchanged := func() {
		t.Helper()
		now := read()
		if now.WikiState != before.WikiState || now.Published != before.Published || !reflect.DeepEqual(live(), ids) || versions() != 3 {
			t.Fatal("failure replaced committed content")
		}
	}
	must(db.Model(group).Update("templates", templates("topic")).Error)
	task := start()
	model.fail.Store(true)
	if err := w.process(ctx, key, nil); err == nil {
		t.Fatal("failed model accepted")
	}
	model.fail.Store(false)
	trace(task, -1)
	unchanged()
	task = start()
	beforeModel = func() error { return CancelWiki(ctx, db, index, kb, key.TenantID, task, false) }
	if err := w.process(ctx, key, nil); !errors.Is(err, errClaimLost) {
		t.Fatal("cancel did not fence writer", err)
	}
	trace(task, -1)
	unchanged()
	task = start()
	beforeModel = func() error {
		return db.Model(&entity.Document{}).Where("id=?", "first").Update("content_hash", "new generation").Error
	}
	if err := w.process(ctx, key, nil); !errors.Is(err, ErrPublicationChanged) {
		t.Fatal("stale generation committed", err)
	}
	trace(task, -1)
	unchanged()
	must(db.Create(&entity.UserTenant{ID: "member", TenantID: key.TenantID, UserID: "admin", Role: "admin", InvitedBy: key.TenantID}).Error)
	task, err = queue("admin")
	must(err)
	beforeModel = func() error {
		return db.Model(&entity.UserTenant{}).Where("id=?", "member").Update("status", "0").Error
	}
	if err := w.process(ctx, key, nil); !errors.Is(err, ErrWikiAccess) {
		t.Fatal("revoked administrator published", err)
	}
	trace(task, -1)
	unchanged()
	task = start()
	// Reject completion after the index swap and version writes. The SQL
	// transaction must roll back and the previous index IDs must be restored.
	must(db.Exec("ALTER TABLE t_ai_knowledgebases ADD CONSTRAINT reject_wiki_finish CHECK (wiki_task_finish_at IS NULL)").Error)
	if err := w.process(ctx, key, nil); err == nil || !strings.Contains(err.Error(), "reject_wiki_finish") {
		t.Fatal("expected SQL completion failure", err)
	}
	must(db.Exec("ALTER TABLE t_ai_knowledgebases DROP CONSTRAINT reject_wiki_finish").Error)
	trace(task, -1)
	unchanged()
	t.Log("revoked member, stale input and SQL rollback left manifest, versions, private state and physical rows unchanged")
	task = start()
	store.failAfterInsert = true
	if err := w.process(ctx, key, nil); err == nil || store.failAfterInsert {
		t.Fatal("missing failed insert", err)
	}
	trace(task, -1)
	unchanged()
	if read().PendingRevision == 0 {
		t.Fatal("lost recovery manifest")
	}
	t.Log("model failure, cancelled and stale requests and uncertain ES insert did not replace the published generation")
	task = start()
	must(w.process(ctx, key, nil))
	trace(task, 1)
	if len(live()) != 2 || versions() != 4 || read().PendingRevision != 0 || read().WikiState == before.WikiState || !strings.Contains(read().Published, "Worlds") || model.plans.Load() < 1 {
		t.Fatal("topic retry did not recover")
	}
	must(db.Model(&entity.Document{}).Where("kb_id=?", kb.ID).Update("status", "0").Error)
	refresh("second")
	if len(live()) != 0 || read().WikiState != "{}" {
		t.Fatal("last source not retired")
	}
	must(db.Model(&entity.Document{}).Where("kb_id=?", kb.ID).Update("status", "1").Error)
	refresh("first")
	if len(live()) != 2 {
		t.Fatal("reactivation did not recompile")
	}
	if err := CancelWiki(ctx, db, index, kb, key.TenantID, initial, true); !errors.Is(err, ErrPublicationChanged) {
		t.Fatal("old task cleared successor", err)
	}
	must(CancelWiki(ctx, db, index, kb, key.TenantID, task, true))
	done := read()
	if len(live()) != 0 || done.WikiState != "{}" || done.WikiTaskID != "" || !strings.Contains(done.Published, "Ordinary structure") {
		t.Fatal("wipe touched wrong product")
	}
	if got, err := TraceWiki(db, readKB()); err != nil || got != nil {
		t.Fatal("deleted task remained bound", got, err)
	}
	t.Log("topic mode, durable retry, source withdrawal, reactivation and exact-task wipe verified against PostgreSQL and Elasticsearch")
}
