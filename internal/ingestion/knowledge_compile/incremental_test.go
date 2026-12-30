package knowledgecompile

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"reflect"
	"slices"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/engine"
	esengine "multirag/internal/engine/elasticsearch"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/testsupport/scratch"

	"multirag/internal/engine/types"
)

func (s *testStore) Search(ctx context.Context, r *types.SearchRequest) (*types.SearchResult, error) {
	if !slices.Equal(r.IndexNames, []string{"multirag_t"}) || !slices.Equal(r.KbIDs, []string{"kb"}) || r.Filter["doc_id"] != "kb" || r.Filter["scope_kwd"] != "dataset" || r.Filter["available_int"] != 1 || r.Filter["compile_kwd"] == "" || len(r.MatchExprs) != 1 || r.Limit != 8 {
		return nil, errors.New("unscoped candidate read")
	}
	dense, ok := r.MatchExprs[0].(*types.MatchDenseExpr)
	if !ok || dense.VectorColumnName != "q_2_vec" || len(dense.EmbeddingData) != 2 || dense.DistanceType != "cosine" || dense.TopN != 8 {
		return nil, errors.New("invalid candidate search")
	}
	result := &types.SearchResult{}
	for _, id := range list(r.Filter["id"]) {
		if _, ok := s.rows[id]; ok {
			result.Chunks = append(result.Chunks, map[string]any{"id": id})
		}
	}
	return result, ctx.Err()
}

type rejectedSearch struct{ *testStore }

func (s rejectedSearch) Search(context.Context, *types.SearchRequest) (*types.SearchResult, error) {
	return &types.SearchResult{Chunks: []map[string]any{{"id": "unpublished"}}}, nil
}

func TestCompilationRejectsUnpublishedNeighbours(t *testing.T) {
	w, k, s := fixture(t)
	ctx := t.Context()
	stageRows(t, w.db, k, "first", "1", sample(k, "first", "alpha", "a"))
	if err := w.process(ctx, k, nil); err != nil {
		t.Fatal(err)
	}
	prev := requireJob(t, w, k, 1, 1)
	stageRows(t, w.db, k, "second", "2", sample(k, "second", "beta", "a"))
	w.store = rejectedSearch{s}
	if err := w.process(ctx, k, nil); !errors.Is(err, errInvalidProduct) {
		t.Fatal("unexpected candidate accepted", err)
	}
	if got := requireJob(t, w, k, 2, 1); got.Published != prev.Published || len(s.rows) != 1 || got.PendingRevision != 0 {
		t.Fatal("bad candidate changed publication")
	}
}

// Observe the real engine boundary as well as independent PostgreSQL and ES
// reads. Retained IDs must not be rewritten even with identical contents.
type observedStore struct {
	engine.DocEngine
	written []string
	lookups int
}

func (s *observedStore) InsertChunks(ctx context.Context, rows []map[string]any, base, dataset string) ([]string, error) {
	for _, row := range rows {
		s.written = append(s.written, text(row, "id"))
	}
	return s.DocEngine.InsertChunks(ctx, rows, base, dataset)
}
func (s *observedStore) Search(ctx context.Context, r *types.SearchRequest) (*types.SearchResult, error) {
	s.lookups++
	return s.DocEngine.Search(ctx, r)
}

func scratchCompilationIndex(t *testing.T, f *scratch.Services) (scope, engine.DocEngine, func(string, string) error) {
	t.Helper()
	cfg := f.Config.Elasticsearch
	host, err := url.Parse(cfg.Hosts)
	if err != nil || host.Scheme != "http" || host.Hostname() != "127.0.0.1" || host.Port() == "" || host.Path != "" || host.User != nil || host.RawQuery != "" || host.Fragment != "" {
		t.Fatal("isolated loopback Elasticsearch required")
	}
	ctx := t.Context()
	client, err := esengine.NewEngine(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := client.Close(); err != nil {
			t.Error(err)
		}
	})
	key := scope{f.Prefix, "kb"}
	base := "multirag_" + key.TenantID
	if exists, err := client.ChunkStoreExists(ctx, base, key.DatasetID); err != nil || exists {
		t.Fatal("index must be unused", err)
	}
	f.Journal.Event("planned-elasticsearch", map[string]any{"index": base})
	if err := client.CreateChunkStore(ctx, base, key.DatasetID, 2, "naive"); err != nil {
		t.Fatal(err)
	}
	admin := func(method, path string) error {
		h := http.Client{Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
		req, err := http.NewRequest(method, cfg.Hosts+"/"+base+path, nil)
		if err != nil {
			return err
		}
		res, err := h.Do(req)
		if err != nil {
			return err
		}
		defer res.Body.Close()
		if res.StatusCode != http.StatusOK {
			return errors.New(res.Status)
		}
		return nil
	}
	t.Cleanup(func() {
		if err := admin("DELETE", ""); err != nil {
			t.Error(err)
			return
		}
		if exists, err := client.ChunkStoreExists(context.Background(), base, key.DatasetID); err != nil || exists {
			t.Error("index remains", err)
			return
		}
		f.Journal.Event("removed-elasticsearch", map[string]any{"index": base})
	})
	return key, client, admin
}

func TestIncrementalPublicationScratch(t *testing.T) {
	f := scratch.New(t)
	key, client, admin := scratchCompilationIndex(t, f)
	base := "multirag_" + key.TenantID
	ctx := t.Context()
	db := f.DB
	if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}); err != nil {
		t.Fatal(err)
	}
	exec := func(query string, values ...any) {
		t.Helper()
		if err := db.Exec(query, values...).Error; err != nil {
			t.Fatal(err)
		}
	}
	exec("CREATE TABLE t_ai_documents (id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, status TEXT NOT NULL)")
	exec("INSERT INTO t_ai_documents VALUES ('first','kb','1'),('second','kb','1'),('stable','kb','1')")
	exec("CREATE TABLE t_ai_knowledgebases (id TEXT PRIMARY KEY,tenant_id TEXT,status TEXT,name TEXT,embd_id TEXT,tenant_embd_id TEXT)")
	exec("INSERT INTO t_ai_knowledgebases VALUES ('kb',?,'1','paper','embed',NULL)", key.TenantID)
	exec("CREATE TABLE t_ai_tenants (id TEXT PRIMARY KEY,status TEXT,llm_id TEXT,tenant_llm_id TEXT,embd_id TEXT,tenant_embd_id TEXT)")
	exec("INSERT INTO t_ai_tenants VALUES (?,'1','chat',NULL,'embed',NULL)", key.TenantID)
	store := &observedStore{DocEngine: client}
	judged := 0
	c := consumer{scheduler: scheduler{db: db, ttl: time.Minute}, writer: writer{store, engine.EngineElasticsearch}, resolve: func(context.Context, *gorm.DB, string, string, string) (kc.Deps, error) {
		judged++
		return kc.Deps{TenantID: key.TenantID, DatasetID: key.DatasetID, Chat: merger{}, Embed: merger{}}, nil
	}}
	add := func(doc string) {
		item := sample(key, doc, `{"name":"`+doc+`","description":"planet"}`, "concepts")
		item["kc_kind"], item["kc_name"] = "entity", doc
		if doc == "stable" {
			item["q_2_vec"] = []float64{1, -1}
		}
		stageRows(t, db, key, doc, "revision-"+doc, item)
	}
	readDoc := func() string {
		t.Helper()
		var data string
		if err := f.Read.QueryRow("SELECT xmin::text||':'||revision||':'||products::text FROM knowledge_compile_docs WHERE doc_id='stable'").Scan(&data); err != nil {
			t.Fatal(err)
		}
		return data
	}
	run := func(want int, owners ...string) map[string]any {
		t.Helper()
		store.written = nil
		if err := c.process(ctx, key, nil); err != nil {
			t.Fatal(err)
		}
		if err := admin("POST", "/_refresh"); err != nil {
			t.Fatal(err)
		}
		var raw string
		if err := f.Read.QueryRow("SELECT published FROM knowledge_compile_jobs WHERE revision=applied AND pending_revision=0").Scan(&raw); err != nil {
			t.Fatal(err)
		}
		rows, err := manifest(key, raw)
		if err != nil || len(rows) != want {
			t.Fatal("unexpected committed size", len(rows), err)
		}
		live, err := client.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{key.DatasetID}, Limit: 10, SelectFields: []string{"id", "q_2_vec", "doc_id", "scope_kwd"}})
		if err != nil || len(live.Chunks) != want {
			t.Fatal("unexpected index size", err)
		}
		var stable map[string]any
		for _, row := range rows {
			src := list(row["source_doc_ids"])
			if slices.Equal(src, []string{"stable"}) {
				stable = row
			} else if !slices.Equal(src, owners) {
				t.Fatal("wrong contribution", src)
			}
			if !slices.ContainsFunc(live.Chunks, func(hit map[string]any) bool {
				return hit["id"] == row["id"] && hit["doc_id"] == "kb" && hit["scope_kwd"] == "dataset" && reflect.DeepEqual(hit["q_2_vec"], row["q_2_vec"])
			}) {
				t.Fatal("index and committed vector differ", row["id"], live.Chunks)
			}
		}
		if stable == nil {
			t.Fatal("unaffected document disappeared")
		}
		return stable
	}
	add("stable")
	add("first")
	baseline := run(2, "first")
	source := readDoc()
	check := func(owners ...string) {
		t.Helper()
		after := run(2, owners...)
		if !reflect.DeepEqual(baseline, after) || source != readDoc() || slices.Contains(store.written, text(baseline, "id")) {
			t.Fatal("untouched source or vector rewritten")
		}
	}
	add("second")
	check("first", "second")
	if store.lookups != 1 || judged != 1 {
		t.Fatal("missing scoped KNN", store.lookups, judged)
	}
	stageRows(t, db, key, "second", "")
	check("first")
	if judged != 1 {
		t.Fatal("unnecessary judgment during withdrawal")
	}
	add("second")
	check("first", "second")
	if judged != 2 || store.lookups != 2 {
		t.Fatal("reinsertion failed to consult committed candidate")
	}
}
