//go:build integration

package task

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/ingestion/task/indexdoc"
	serverconfig "multirag/internal/server/config"
	docsvc "multirag/internal/service/document"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

func TestDataflowImageScratch(t *testing.T) {
	f := scratch.New(t)
	if err := f.Store.Put(t.Context(), f.Prefix, "kept", []byte("old")); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Exec("CREATE TABLE image_rows (id text PRIMARY KEY)").Error; err != nil {
		t.Fatal(err)
	}
	run := func(fail bool) error {
		chunks := []map[string]any{
			{"id": "kept", "text": "two", "img_id": f.Prefix + "-kept", "image": "invalid!", "positions": []float64{1, 1, 2, 3, 4}},
			{"id": "new", "text": "five", "image": "data:image/png;base64,dGVzdA==", "positions": []float64{4, 1, 2, 3, 4}, "_pdf_positions": []any{[]any{4, 1, 2, 3, 4}}},
		}
		images := make(chunkImages)
		for _, chunk := range chunks {
			if err := images.collect(chunk, f.Prefix); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := indexdoc.ProcessChunksForPipeline(chunks, "doc", f.Prefix, "sparse.pdf", time.Now()); err != nil {
			t.Fatal(err)
		}
		return images.upload(t.Context(), f.Store, f.Prefix, chunks, func() error {
			for i, page := range []int{2, 5} {
				_, raw := chunks[i]["image"]
				_, coords := chunks[i]["_pdf_positions"]
				if raw || coords || !reflect.DeepEqual(chunks[i]["page_num_int"], []int{page}) {
					t.Fatalf("invalid index input for page %d", page)
				}
			}
			f.ReadObject(t, f.Prefix, "new", []byte("test"))
			if fail {
				return f.DB.Exec("INSERT INTO image_rows VALUES (NULL)").Error
			}
			return f.DB.Exec("INSERT INTO image_rows VALUES (?)", chunks[1]["img_id"]).Error
		})
	}
	if err := run(true); err == nil {
		t.Fatal("expected database error")
	}
	if got := f.ObjectKeys(t); !reflect.DeepEqual(got, []string{f.Prefix + "/kept"}) {
		t.Fatal("rollback left keys", got)
	}
	f.ReadObject(t, f.Prefix, "kept", []byte("old"))
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM image_rows").Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
	if err := run(false); err != nil {
		t.Fatal(err)
	}
	var saved string
	if err := f.Read.QueryRow("SELECT id FROM image_rows").Scan(&saved); err != nil || saved != f.Prefix+"-new" {
		t.Fatal(saved, err)
	}
	f.ReadObject(t, f.Prefix, "new", []byte("test"))
	f.ReadObject(t, f.Prefix, "kept", []byte("old"))
}

// Exercise the transaction boundary reached by the executor after generating
// distinct IDs. Replacing the same rows must not increment either SQL counter.
func TestDataflowDistinctRowsScratch(t *testing.T) {
	f := scratch.New(t)
	u, err := url.Parse(f.Config.Elasticsearch.Hosts)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.Path != "" || u.User != nil {
		t.Fatal("requires disposable loopback Elasticsearch")
	}
	ctx := t.Context()
	idx, err := elasticsearch.NewEngine(f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	defer idx.Close()
	saved := dao.DB
	dao.DB = f.DB
	defer func() { dao.DB = saved }()
	if err := f.DB.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	actor, kb, doc, other := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	base, active, name := "multirag_"+actor, "1", "fixture"
	dataset := entity.Knowledgebase{ID: kb, TenantID: actor, Name: name, Status: &active}
	if err := f.DB.Create(&dataset).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{doc, other} {
		if err := f.DB.Create(&entity.Document{ID: id, KbID: kb, CreatedBy: actor, ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: "doc", Name: &name, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if ok, err := idx.ChunkStoreExists(ctx, base, kb); err != nil || ok {
		t.Fatal("index precondition", err)
	}
	f.Journal.Event("reserve-dataflow-index", map[string]any{"index": base})
	t.Cleanup(func() {
		client := http.Client{Transport: &http.Transport{}, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
		defer client.CloseIdleConnections()
		for _, m := range []string{http.MethodDelete, http.MethodHead} {
			req, err := http.NewRequestWithContext(context.Background(), m, u.String()+"/"+base, nil)
			if err != nil {
				t.Error(err)
				return
			}
			if f.Config.Elasticsearch.Username != "" {
				req.SetBasicAuth(f.Config.Elasticsearch.Username, f.Config.Elasticsearch.Password)
			}
			res, err := client.Do(req)
			if err != nil {
				t.Error(err)
				return
			}
			res.Body.Close()
			if res.StatusCode != 404 && !(m == http.MethodDelete && res.StatusCode == 200) {
				t.Error("index cleanup", res.StatusCode)
				return
			}
		}
		f.Journal.Event("dataflow-index-absent", map[string]any{"index": base})
	})
	svc := docsvc.NewDocumentService(idx)
	injected := errors.New("fail after indexing")
	write := func(id string, texts []string, tokens int64, fail bool) error {
		keys := map[string]bool{}
		rows := make([]map[string]any, 0, len(texts))
		for _, text := range texts {
			key := common.ChunkID(id, text)
			keys[key] = true
			rows = append(rows, map[string]any{"id": key, "kb_id": kb, "doc_id": id, "available_int": 1, "content_with_weight": text, "docnm_kwd": strconv.FormatInt(tokens, 10)})
		}
		return f.DB.Transaction(func(tx *gorm.DB) error {
			var d entity.Document
			if err := tx.Where("id=?", id).Take(&d).Error; err != nil {
				return err
			}
			return svc.PersistIngestion(ctx, &dataset, &d, 4, keys, func(total int, mark func()) error {
				if err := svc.ApplyDocumentCounts(t.Context(), tx, &d, int64(total), tokens, 1); err != nil {
					return err
				}
				mark()
				failed, err := idx.InsertChunks(ctx, rows, base, kb)
				if err != nil {
					return err
				}
				if len(failed) > 0 {
					return errors.New("index rejected rows")
				}
				if fail {
					return injected
				}
				return nil
			})
		})
	}
	check := func(t *testing.T, want int64) {
		t.Helper()
		var d, k, dt, kt int64
		if err := f.Read.QueryRow("SELECT d.chunk_num,k.chunk_num,d.token_num,k.token_num FROM t_ai_documents d JOIN t_ai_knowledgebases k ON d.kb_id=k.id WHERE d.id=$1", doc).Scan(&d, &k, &dt, &kt); err != nil || d != 3 || k != 4 || dt != want || kt != want+1 {
			t.Fatalf("SQL counts %d %d %d %d: %v", d, k, dt, kt, err)
		}
		page, err := idx.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{kb}, SelectFields: []string{"*"}, Limit: 10, IncludeUnavailable: true})
		if err != nil || page.Total != 4 || len(page.Chunks) != 4 {
			t.Fatal("stored rows mismatch", err)
		}
		seen := map[string]bool{}
		for _, row := range page.Chunks {
			id := row["id"].(string)
			seen[id] = true
			if row["doc_id"] == doc && row["docnm_kwd"] != strconv.FormatInt(want, 10) {
				t.Fatalf("wrong stored revision %T %v", row["docnm_kwd"], row["docnm_kwd"])
			}
		}
		for _, text := range []string{"x", "y", "z"} {
			if !seen[common.ChunkID(doc, text)] {
				t.Fatal("missing indexed chunk")
			}
		}
		if !seen[common.ChunkID(other, "x")] {
			t.Fatal("same content in a sibling document was lost")
		}
	}
	if err := write(other, []string{"x"}, 1, false); err != nil {
		t.Fatal(err)
	}
	for _, tokens := range []int64{17, 17, 18} {
		if err := write(doc, []string{"x", "y", "z"}, tokens, false); err != nil {
			t.Fatal(err)
		}
		check(t, tokens)
	}
	if err := write(doc, []string{"x", "new"}, 90, true); !errors.Is(err, injected) {
		t.Fatal(err)
	}
	check(t, 18)
	verifyDataflowBulkWrites(t, f, idx, &dataset, doc, check)
}

// Exercise the production engine choice with a second client reading the
// index. The fixture already contains x/y/z and a sibling document's x.
func verifyDataflowBulkWrites(t *testing.T, f *scratch.Services, reader *elasticsearch.Engine, kb *entity.Knowledgebase, doc string, check func(*testing.T, int64)) {
	t.Helper()
	if engine.Get() != nil {
		t.Fatal("expected a private document engine")
	}
	cfg := f.Config.Elasticsearch
	if err := engine.InitWithConfig(serverconfig.DocEngineConfig{Type: serverconfig.EngineElasticsearch, ES: &cfg}); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := engine.Close(); err != nil {
			t.Error(err)
		}
	}()
	svc := docsvc.NewDocumentService()
	base := "multirag_" + kb.TenantID
	client := http.Client{Transport: &http.Transport{}, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	defer client.CloseIdleConnections()
	refreshInterval := func(t *testing.T, value string) {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPut, cfg.Hosts+"/"+base+"/_settings", strings.NewReader(fmt.Sprintf(`{"index.refresh_interval":%q}`, value)))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if cfg.Username != "" {
			req.SetBasicAuth(cfg.Username, cfg.Password)
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
		if res.StatusCode != 200 {
			t.Fatal("setting private index interval", res.StatusCode)
		}
	}
	readRows := func(t *testing.T, want int) {
		t.Helper()
		page, err := reader.Search(t.Context(), &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{kb.ID}, SelectFields: []string{"*"}, Limit: 100, IncludeUnavailable: true})
		if err != nil {
			t.Fatal("read indexed rows", err)
		}
		if len(page.Chunks) != want {
			t.Fatalf("read %d rows, want %d", len(page.Chunks), want)
		}
	}
	newTask := func() *TaskContext {
		task := makeTaskCtx()
		task.Doc.ID, task.Doc.KbID = doc, kb.ID
		task.KB.ID, task.KB.TenantID, task.Tenant.ID = kb.ID, kb.TenantID, kb.TenantID
		task.IngestionTask.DocumentID, task.IngestionTask.DatasetID, task.IngestionTask.UserID = doc, kb.ID, kb.TenantID
		return task
	}
	t.Run("superseded attempt", func(t *testing.T) {
		task := newTask()
		task.IngestionTask.Status = common.IngestionTaskRunning
		task.IngestionTask.AttemptID = "current"
		if err := f.DB.AutoMigrate(&entity.IngestionTask{}); err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Create(task.IngestionTask).Error; err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Model(&entity.Document{}).Where("id=?", doc).Update("run", "1").Error; err != nil {
			t.Fatal(err)
		}
		task.IngestionTask.AttemptID = "superseded"
		executor := mustNewPipelineExecutor(t, task, "flow", 0, 0)
		payload := map[string]any{"chunks": []map[string]any{{"text": "old-attempt", "q_4_vec": []float64{1, 0, 0, 0}}}}
		if err := executor.processOutput(t.Context(), time.Now(), payload); !errors.Is(err, context.Canceled) {
			t.Fatalf("old attempt was not rejected: %v", err)
		}
		var status, attempt string
		if err := f.Read.QueryRow("SELECT status,attempt_id FROM ingestion_task WHERE id=$1", task.IngestionTask.ID).Scan(&status, &attempt); err != nil || status != common.IngestionTaskRunning || attempt != "current" {
			t.Fatal("current attempt changed", status, attempt, err)
		}
		check(t, 18)
	})
	lateFailure := errors.New("metadata rejected")
	for _, tc := range []struct {
		name                  string
		batches, visible      int
		cancel, partial, late bool
	}{
		{name: "cancel after one batch", batches: 1, visible: 35, cancel: true},
		{name: "invalid item in second batch", batches: 1, visible: 66, partial: true},
		{name: "later metadata failure", batches: 3, visible: 68, late: true},
		{name: "commit", batches: 3, visible: 68},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
			defer cancel()
			rows := make([]map[string]any, 65)
			keys := map[string]bool{}
			for i := range rows {
				text := fmt.Sprintf("bulk-%d", i)
				if i == 0 {
					text = "x"
				}
				id := common.ChunkID(doc, text)
				keys[id] = true
				rows[i] = map[string]any{"id": id, "doc_id": doc, "content_with_weight": text, "docnm_kwd": "90"}
			}
			if tc.partial {
				rows[34]["available_int"] = "invalid-integer"
			}
			task := newTask()
			progress := 0
			executor := mustNewPipelineExecutor(t, task, "flow", 0, 0).WithProgressFunc(func(p float64, _ string) {
				progress++
				if p >= 1 {
					t.Fatal("reported completion before commit")
				}
				readRows(t, 4)
				if tc.cancel {
					cancel()
				}
			})
			err := f.DB.Transaction(func(tx *gorm.DB) error {
				var current entity.Document
				if err := tx.Where("id=?", doc).Take(&current).Error; err != nil {
					return err
				}
				return svc.PersistIngestion(ctx, kb, &current, 4, keys, func(total int, mark func()) error {
					if total != 67 {
						t.Fatalf("wrong replacement count %d", total)
					}
					if err := svc.ApplyDocumentCounts(ctx, tx, &current, int64(total), 90, 1); err != nil {
						return err
					}
					// No automatic refresh may hide a missing explicit one. Restore
					// the normal interval before the history writer uses wait_for.
					refreshInterval(t, "-1")
					defer refreshInterval(t, "1s")
					mark()
					err := executor.insertChunks(ctx, rows)
					readRows(t, tc.visible)
					if err == nil && tc.late {
						return lateFailure
					}
					return err
				})
			})
			if progress != tc.batches {
				t.Fatalf("batch progress %d want %d: %v", progress, tc.batches, err)
			}
			switch {
			case tc.cancel:
				if !errors.Is(err, context.Canceled) {
					t.Fatal("expected cancellation", err)
				}
			case tc.partial:
				if err == nil || !strings.Contains(err.Error(), "bulk insert failed for 1 documents") {
					t.Fatal("expected a partial bulk failure", err)
				}
			case tc.late:
				if !errors.Is(err, lateFailure) {
					t.Fatal("expected metadata failure", err)
				}
			default:
				if err != nil {
					t.Fatal(err)
				}
				readRows(t, tc.visible)
				var chunks, tokens int
				if err := f.Read.QueryRow("SELECT chunk_num,token_num FROM t_ai_documents WHERE id=$1", doc).Scan(&chunks, &tokens); err != nil || chunks != 67 || tokens != 90 {
					t.Fatal("committed counts", chunks, tokens, err)
				}
				return
			}
			check(t, 18)
		})
	}
}
