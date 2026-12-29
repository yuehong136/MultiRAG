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

// The worker resolves the dataset settings under its own lease. Queuing a
// snapshot of those controls would let a stale request override later edits.
func TestRaptorIndexBindsDatasetAndSources(t *testing.T) {
	f := newDatasetHTTPTest(t)
	queue := initDatasetQueue(t).GetClient()
	ctx := t.Context()
	const stream = "te.0.common"
	if n, err := queue.Exists(ctx, stream).Result(); err != nil || n != 0 {
		t.Fatal("requires an empty scratch queue", n, err)
	}
	defer func() {
		if err := queue.Del(ctx, stream).Err(); err != nil {
			t.Error(err)
		}
	}()
	id := func() string { return strings.ReplaceAll(uuid.NewString(), "-", "") }
	active, done := "1", string(entity.TaskStatusDone)
	doc, other, foreign, sibling := id(), id(), id(), id()
	f.add(t,
		&entity.User{ID: other, Email: other + "@example.invalid", AccessToken: &other, Status: &active},
		&entity.Tenant{ID: other, Status: &active},
		&entity.UserTenant{ID: other, UserID: other, TenantID: other, Status: &active, Role: "owner"},
		&entity.APIToken{TenantID: other, Token: other},
		&entity.Knowledgebase{ID: foreign, TenantID: other, CreatedBy: other, Name: "Foreign", Status: &active},
		&entity.Document{ID: sibling, KbID: foreign, CreatedBy: other, ParserID: "naive", Type: "txt", ParserConfig: entity.JSONMap{}, Status: &active, Run: &done},
		&entity.Document{ID: doc, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Type: "txt", ParserConfig: entity.JSONMap{}, Status: &active, Run: &done},
	)
	opts := entity.JSONMap{"raptor": map[string]any{"use_raptor": true, "scope": "dataset", "clustering_threshold": 0, "clustering_ratio": 1, "max_token": 1024}}
	if err := f.db.Model(&entity.Knowledgebase{}).Where("id=?", f.kb).Update("parser_config", opts).Error; err != nil {
		t.Fatal(err)
	}
	path := f.kb + "/index?type=raptor"
	f.request(t, http.MethodPost, path, "", other, http.StatusOK, false)
	if n, err := queue.XLen(ctx, stream).Result(); err != nil || n != 0 {
		t.Fatal("foreign request enqueued work", n, err)
	}
	result := f.request(t, http.MethodPost, path, "", f.owner, http.StatusOK, true)["data"].(map[string]any)
	marker := "dataset-published:" + result["task_id"].(string)
	defer func() {
		if n, err := queue.Del(ctx, marker).Result(); err != nil || n != 1 {
			t.Error("missing publication marker", n, err)
		}
	}()
	entries, err := queue.XRange(ctx, stream, "-", "+").Result()
	if err != nil || len(entries) != 1 {
		t.Fatal(entries, err)
	}
	var payload map[string]any
	if err = json.Unmarshal([]byte(entries[0].Values["message"].(string)), &payload); err != nil {
		t.Fatal(err)
	}
	docs := payload["doc_ids"].([]any)
	if payload["id"] != result["task_id"] || payload["task_type"] != "raptor" || payload["dataset_commit_id"] != f.kb || payload["doc_id"] != "graph_raptor_x" || len(docs) != 1 || docs[0] != doc {
		t.Fatal("wrong dataset envelope", payload)
	}
	for _, field := range []string{"parser_config", "raptor", "threshold", "tree_builder", "clustering_method"} {
		if _, ok := payload[field]; ok {
			t.Fatalf("unexpected queued option %s", field)
		}
	}
	var key, source, kind, raw string
	err = f.reader.QueryRow("SELECT t.id,t.doc_id,t.task_type,k.parser_config::text FROM t_ai_knowledgebases k JOIN t_ai_tasks t ON t.id=k.raptor_task_id WHERE k.id=$1 AND k.tenant_id=$2", f.kb, f.owner).Scan(&key, &source, &kind, &raw)
	if err != nil || key != result["task_id"] || source != doc || kind != "raptor" {
		t.Fatal("incorrect binding", key, source, kind, err)
	}
	var read map[string]map[string]any
	if err = json.Unmarshal([]byte(raw), &read); err != nil {
		t.Fatal(err)
	}
	settings := read["raptor"]
	if settings["scope"] != "dataset" || settings["clustering_threshold"] != float64(0) || settings["clustering_ratio"] != float64(1) || settings["max_token"] != float64(1024) {
		t.Fatal("settings changed during submission", read)
	}
}
