//go:build integration

package router

import (
	"encoding/json"
	"errors"
	"gorm.io/gorm"
	"multirag/internal/common"
	"net/http"
	"strings"
	"testing"

	"github.com/google/uuid"
	"multirag/internal/entity"
)

func TestParseRestoresElasticsearchAfterSQLCommitFailure(t *testing.T) {
	f := newDatasetESFixture(t)
	q := initDatasetQueue(t).GetClient()
	active := "1"
	done := "3"
	name := "old.txt"
	id := strings.ReplaceAll(uuid.NewString(), "-", "")
	f.add(t, &entity.Document{ID: id, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Type: "txt", Name: &name, Location: &name, Run: &done, Status: &active, ParserConfig: entity.JSONMap{}, ChunkNum: 1, TokenNum: 3})
	if err := f.db.Model(&entity.Knowledgebase{}).Where("id=?", f.kb).Updates(map[string]any{"chunk_num": 1, "token_num": 3}).Error; err != nil {
		t.Fatal(err)
	}
	old := strings.ReplaceAll(uuid.NewString(), "-", "")
	f.add(t, &entity.Task{ID: old, DocID: id, Progress: 1})
	data := `{"id":"original","available_int":0,"q_2_vec":[0.25,0.75],"doc_id":"` + id + `","kb_id":"` + f.kb + `"}`
	f.call(t, "PUT", "/_doc/legacy-physical-id?refresh=true", data, 201)
	f.call(t, "PUT", "/_doc/sibling?refresh=true", `{"id":"other","doc_id":"`+id+`","kb_id":"other-kb"}`, 201)
	path := f.kb + "/chunks"
	body := `{"document_ids":["` + id + `"]}`
	func() {
		undo := f.failDatasetCommit(t)
		defer undo()
		f.request(t, "POST", path, body, f.owner, 200, false)
	}()
	restored := f.call(t, "GET", "/_source/legacy-physical-id", "", 200)
	if restored["id"] != "original" || restored["available_int"] != float64(0) || restored["q_2_vec"].([]any)[1] != 0.75 {
		t.Fatal(restored)
	}
	var run string
	var chunks, tokens, count int
	readSQL := func() {
		t.Helper()
		if err := f.reader.QueryRow("select d.run,k.chunk_num,k.token_num,(select count(*) from t_ai_tasks where id=$2) from t_ai_documents d join t_ai_knowledgebases k on k.id=d.kb_id where d.id=$1", id, old).Scan(&run, &chunks, &tokens, &count); err != nil {
			t.Fatal(err)
		}
	}
	readSQL()
	if run != done || chunks != 1 || tokens != 3 || count != 1 {
		t.Fatal(run, chunks, tokens, count)
	}
	f.request(t, "POST", path, body, f.owner, 200, true)
	f.call(t, "GET", "/_doc/legacy-physical-id", "", http.StatusNotFound)
	if f.call(t, "GET", "/_source/sibling", "", 200)["id"] != "other" {
		t.Fatal("sibling changed")
	}
	readSQL()
	if run != string(entity.TaskStatusRunning) || chunks != 0 || tokens != 0 || count != 0 {
		t.Fatal(run, chunks, tokens, count)
	}
	msgs, err := q.XRange(t.Context(), "te.0.common", "-", "+").Result()
	if err != nil || len(msgs) != 2 {
		t.Fatal(len(msgs), err)
	}
	for i, msg := range msgs {
		var payload map[string]any
		if err := json.Unmarshal([]byte(msg.Values["message"].(string)), &payload); err != nil {
			t.Fatal(err)
		}
		var present int
		if err := f.reader.QueryRow("select count(*) from t_ai_tasks where id=$1", payload["id"]).Scan(&present); err != nil || present != i {
			t.Fatal(present, err)
		}
		t.Logf("published task=%s, SQL rows=%d original=%s", payload["id"], present, id)
	}
}

func TestParseDocumentSelectionAcrossDatabasePages(t *testing.T) {
	f := newDatasetHTTPTest(t, parseEmptyIndex{})
	q := initDatasetQueue(t).GetClient()
	active := "1"
	name := "source.txt"
	docs := make([]entity.Document, 257)
	ids := make([]string, len(docs))
	for i := range docs {
		ids[i] = strings.ReplaceAll(uuid.NewString(), "-", "")
		docs[i] = entity.Document{ID: ids[i], KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Name: &name, Location: &name, Type: "txt", Status: &active, ParserConfig: entity.JSONMap{}}
	}
	if err := f.db.CreateInBatches(docs, 128).Error; err != nil {
		t.Fatal(err)
	}
	submit := func(selection []string, success bool) {
		raw, err := json.Marshal(map[string]any{"document_ids": selection})
		if err != nil {
			t.Fatal(err)
		}
		f.request(t, "POST", f.kb+"/chunks", string(raw), f.owner, 200, success)
	}
	submit(append(append([]string(nil), ids...), strings.Repeat("z", 32)), false)
	if n, err := q.XLen(t.Context(), "te.0.common").Result(); err != nil || n != 0 {
		t.Fatal(n, err)
	}
	submit(ids, true)
	var tasks, documents int
	if err := f.reader.QueryRow("select count(*),count(distinct d.id) from t_ai_tasks t join t_ai_documents d on d.id=t.doc_id where d.kb_id=$1 and d.run=$2", f.kb, string(entity.TaskStatusRunning)).Scan(&tasks, &documents); err != nil || tasks != 257 || documents != 257 {
		t.Fatal(tasks, documents, err)
	}
	if n, err := q.XLen(t.Context(), "te.0.common").Result(); err != nil || n != 257 {
		t.Fatal(n, err)
	}
	t.Logf("dataset %s: %d submitted, %d distinct documents, 257 stream records", f.kb, tasks, documents)
}

func TestParseSQLAndFileLookupFailures(t *testing.T) {
	f := newDatasetHTTPTest(t, parseEmptyIndex{})
	redis := initDatasetQueue(t).GetClient()
	id := strings.ReplaceAll(uuid.NewString(), "-", "")
	old := strings.ReplaceAll(uuid.NewString(), "-", "")
	status, finished, name := "1", "3", "history.txt"
	f.add(t, &entity.Document{ID: id, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Type: "txt", Status: &status, Run: &finished, ParserConfig: entity.JSONMap{}, Location: &name}, &entity.Task{ID: old, DocID: id, Progress: 1})
	deny := func(t *testing.T) {
		t.Helper()
		data := f.request(t, "POST", f.kb+"/chunks", `{"document_ids":["`+id+`"]}`, f.owner, 200, false)
		if data["code"] != float64(common.CodeServerError) {
			t.Fatal(data)
		}
		var run string
		var count int
		if err := f.reader.QueryRow("select run,(select count(*) from t_ai_tasks where id=$2) from t_ai_documents where id=$1", id, old).Scan(&run, &count); err != nil || run != finished || count != 1 {
			t.Fatal(run, count, err)
		}
		if n, err := redis.XLen(t.Context(), "te.0.common").Result(); err != nil || n != 0 {
			t.Fatal(n, err)
		}
	}
	for _, trial := range []struct{ stage, table string }{{"query", "t_ai_documents"}, {"delete", "t_ai_tasks"}, {"update", "t_ai_documents"}} {
		t.Run(trial.stage, func(t *testing.T) {
			cb := f.db.Callback()
			reg, unreg := cb.Query().Before("gorm:query").Register, cb.Query().Remove
			switch trial.stage {
			case "delete":
				reg, unreg = cb.Delete().Before("gorm:delete").Register, cb.Delete().Remove
			case "update":
				reg, unreg = cb.Update().Before("gorm:update").Register, cb.Update().Remove
			}
			label := "k_parse_" + trial.stage
			if err := reg(label, func(tx *gorm.DB) {
				if tx.Statement.Table == trial.table {
					tx.AddError(errors.New("isolated SQL fault"))
				}
			}); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				if err := unreg(label); err != nil {
					t.Error(err)
				}
			})
			deny(t)
		})
	}
	if err := f.db.Model(&entity.Document{}).Where("id=?", id).Update("location", "").Error; err != nil {
		t.Fatal(err)
	}
	deny(t)
}
func TestParseElasticsearchDeletionFailure(t *testing.T) {
	f := newDatasetESFixture(t)
	q := initDatasetQueue(t).GetClient()
	id := strings.ReplaceAll(uuid.NewString(), "-", "")
	status, finished, name := "1", "3", "old.txt"
	f.add(t, &entity.Document{ID: id, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Type: "txt", Status: &status, Run: &finished, ParserConfig: entity.JSONMap{}, Location: &name})
	f.call(t, "PUT", "/_doc/original?refresh=true", `{"id":"original","kb_id":"`+f.kb+`","doc_id":"`+id+`"}`, 201)
	f.call(t, "PUT", "/_settings", `{"index.blocks.write":true}`, 200)
	defer f.call(t, "PUT", "/_settings", `{"index.blocks.write":false}`, 200)
	data := f.request(t, "POST", f.kb+"/chunks", `{"document_ids":["`+id+`"]}`, f.owner, 200, false)
	if data["code"] != float64(common.CodeServerError) {
		t.Fatal(data)
	}
	if f.call(t, "GET", "/_source/original", "", 200)["id"] != "original" {
		t.Fatal("chunk changed")
	}
	var run string
	var count int
	if err := f.reader.QueryRow("select run,(select count(*) from t_ai_tasks where doc_id=$1) from t_ai_documents where id=$1", id).Scan(&run, &count); err != nil || run != finished || count != 0 {
		t.Fatal(run, count, err)
	}
	if n, err := q.XLen(t.Context(), "te.0.common").Result(); err != nil || n != 1 {
		t.Fatal(n, err)
	}
}
