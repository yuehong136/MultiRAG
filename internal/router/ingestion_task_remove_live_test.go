package router

import (
	docsvc "multirag/internal/service/document"

	"reflect"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/handler"
)

func TestRemoveIngestionTasksScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.IngestionTask{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := f.DB.Create(&entity.Knowledgebase{ID: "kb", Name: "owned", TenantID: f.owner, CreatedBy: f.owner, Status: &active, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	for _, row := range []struct{ id, actor, kb, status string }{
		{"created", f.owner, "kb", common.IngestionTaskCreated},
		{"completed", f.owner, "kb", common.IngestionTaskCompleted},
		{"failed", f.owner, "kb", common.IngestionTaskFailed},
		{"stopped", f.owner, "kb", common.IngestionTaskStopped},
		{"running", f.owner, "kb", common.IngestionTaskRunning},
		{"stopping", f.owner, "kb", common.IngestionTaskStopping},
		{"other", f.Prefix + "other", "kb", common.IngestionTaskCreated},
		{"unreadable", f.owner, "hidden", common.IngestionTaskCreated},
	} {
		if err := f.DB.Create(&entity.IngestionTask{ID: row.id, UserID: row.actor, DatasetID: row.kb, Status: row.status, DocumentID: "doc-" + row.id}).Error; err != nil {
			t.Fatal(err)
		}
	}
	snapshot := func() string {
		t.Helper()
		var result string
		if err := f.Read.QueryRow("SELECT jsonb_agg(to_jsonb(t) ORDER BY id)::text FROM ingestion_task t").Scan(&result); err != nil {
			t.Fatal(err)
		}
		return result
	}
	f.router.documentHandler = handler.NewDocumentHandler(docsvc.NewDocumentService())
	call := f.serve(t)
	const path = "datasets/ingestion/tasks"
	before := snapshot()
	for _, invalid := range []string{"completed", "failed", "missing", "unreadable", "other"} {
		call("PUT", path, f.jwt, `{"tasks":["created","`+invalid+`"]}`, false)
	}
	for _, actor := range []string{"", f.foreign} {
		call("PUT", path, actor, `{"tasks":["created"]}`, false)
	}
	call("PUT", path, f.key, `{"tasks":["created","created"]}`, false)
	if snapshot() != before {
		t.Fatal("rejected cancellation changed tasks")
	}
	for _, actor := range []string{f.key, f.jwt} {
		rows := call("PUT", path, actor, `{"tasks":["running","created"]}`, true)
		want := []any{map[string]any{"id": "running", "status": "STOPPING"}, map[string]any{"id": "created", "status": "STOPPED"}}
		if !reflect.DeepEqual(rows, want) {
			t.Fatalf("unexpected cancellation receipt %v", rows)
		}
		var stored string
		if err := f.Read.QueryRow("SELECT string_agg(status,',' ORDER BY id) FROM ingestion_task WHERE id IN ('running','created')").Scan(&stored); err != nil || stored != "STOPPED,STOPPING" {
			t.Fatal(stored, err)
		}
	}
	before = snapshot()
	for _, actor := range []string{"", f.foreign} {
		call("DELETE", path, actor, `{"tasks":["created"]}`, false)
	}
	for _, invalid := range []string{`{}`, `{"tasks":[]}`, `{"tasks":[" "]}`, `{"tasks":["created","created"]}`, `{"tasks":["created"],"delete_all":true}`, `{"tasks":["created"],"tasks":["completed"]}`} {
		call("DELETE", path, f.jwt, invalid, false)
	}
	for _, invalid := range []string{"running", "stopping", "missing", "unreadable", "other"} {
		call("DELETE", path, f.key, `{"tasks":["created","`+invalid+`"]}`, false)
	}
	if snapshot() != before {
		t.Fatal("rejected request mutated stored tasks")
	}
	for actor, ids := range map[string][2]string{f.jwt: {"failed", "created"}, f.key: {"stopped", "completed"}} {
		body := `{"tasks":["` + ids[0] + `","` + ids[1] + `"]}`
		rows := call("DELETE", path, actor, body, true)
		want := []any{map[string]any{"task_id": ids[0], "remove": "success"}, map[string]any{"task_id": ids[1], "remove": "success"}}
		if !reflect.DeepEqual(rows, want) {
			t.Fatalf("unexpected receipt %v", rows)
		}
		call("DELETE", path, actor, body, false)
	}
	var remaining string
	if err := f.Read.QueryRow("SELECT string_agg(id,',' ORDER BY id) FROM ingestion_task").Scan(&remaining); err != nil || remaining != "other,running,stopping,unreadable" {
		t.Fatal(remaining, err)
	}
}
