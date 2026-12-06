//go:build integration

package router

import (
	"encoding/json"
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
