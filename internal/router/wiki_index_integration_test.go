//go:build integration

package router

import (
	"database/sql"
	"net/http"
	"strings"
	"testing"

	"github.com/google/uuid"

	"multirag/internal/entity"
)

// The scheduler has no worker in this test. A distinct SQL connection must
// observe a complete task and its durable work, or neither, after every request.
func TestWikiIndexHTTPAndSQL(t *testing.T) {
	f := newDatasetHTTPTest(t)
	if err := f.db.AutoMigrate(&entity.KnowledgeCompileJob{}, &entity.KnowledgeCompileDoc{}, &entity.CompilationTemplateGroup{}); err != nil {
		t.Fatal(err)
	}
	id := func() string { return strings.ReplaceAll(uuid.NewString(), "-", "") }
	path := f.kb + "/index?type=wiki"
	run := func() string {
		t.Helper()
		data := f.request(t, http.MethodPost, path, "", f.owner, http.StatusOK, true)["data"].(map[string]any)
		task, ok := data["task_id"].(string)
		if !ok || task == "" {
			t.Fatal("missing task binding", data)
		}
		return task
	}
	trace := func() map[string]any {
		t.Helper()
		return f.request(t, http.MethodGet, path, "", f.owner, http.StatusOK, true)["data"].(map[string]any)
	}
	binding := func() string {
		t.Helper()
		var pointer sql.NullString
		if err := f.reader.QueryRow("SELECT wiki_task_id FROM t_ai_knowledgebases WHERE id=$1", f.kb).Scan(&pointer); err != nil {
			t.Fatal(err)
		}
		return pointer.String
	}
	checkTask := func(expected string, progress float64) {
		t.Helper()
		var taskType, doc string
		var value float64
		err := f.reader.QueryRow("SELECT task_type,doc_id,progress FROM t_ai_tasks WHERE id=$1", expected).Scan(&taskType, &doc, &value)
		if err != nil || binding() != expected || taskType != "wiki" || doc != "graph_raptor_x" || value != progress {
			t.Fatal("inconsistent task", taskType, doc, value, err)
		}
		data := trace()
		if data["id"] != expected || data["task_type"] != "wiki" || data["progress"] != progress {
			t.Fatal("wrong public task", data)
		}
	}
	var initial int
	if err := f.reader.QueryRow("SELECT count(*) FROM t_ai_tasks WHERE task_type='wiki'").Scan(&initial); err != nil {
		t.Fatal(err)
	}
	for _, method := range []string{http.MethodPost, http.MethodGet, http.MethodDelete} {
		f.request(t, method, path, "", "", http.StatusUnauthorized, false)
	}
	if len(trace()) != 0 {
		t.Fatal("unexpected Wiki task")
	}
	f.request(t, http.MethodPost, path, "", f.owner, http.StatusOK, false)
	active, done := "1", string(entity.TaskStatusDone)
	add := func(mode string) string {
		t.Helper()
		group, document := id(), id()
		cfg := map[string]any{"llm_id": "test-chat"}
		if mode != "" {
			cfg["mode"] = mode
		}
		f.add(t, &entity.CompilationTemplateGroup{
			ID: group, Name: group, TenantID: f.owner, Scope: "dataset",
			Templates: entity.JSONSlice{map[string]any{"id": id(), "kind": "wiki", "name": "Pages", "config": cfg}},
		}, &entity.Document{
			ID: document, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Status: &active, Run: &done,
			ParserConfig: entity.JSONMap{"compilation_template_group_id": []string{group}},
		})
		return document
	}
	add("")
	invalid := add("unsupported")
	f.request(t, http.MethodPost, path, "", f.owner, http.StatusOK, false)
	if err := f.db.Model(&entity.Document{}).Where("id=?", invalid).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	conflict := add("topic")
	f.request(t, http.MethodPost, path, "", f.owner, http.StatusOK, false)
	var jobs, tasks int
	err := f.reader.QueryRow(`SELECT count(*),(SELECT count(*) FROM t_ai_tasks WHERE task_type='wiki')
        FROM knowledge_compile_jobs WHERE tenant_id=$1 AND dataset_id=$2`, f.owner, f.kb).Scan(&jobs, &tasks)
	if err != nil || jobs != 0 || tasks != initial || binding() != "" {
		t.Fatal("admitted invalid Wiki", jobs, tasks, err)
	}
	if err := f.db.Model(&entity.Document{}).Where("id=?", conflict).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	intruder := id()
	f.add(t, &entity.User{ID: intruder, Email: intruder + "@example.invalid", AccessToken: &intruder, Status: &active},
		&entity.Tenant{ID: intruder, Status: &active}, &entity.UserTenant{ID: id(), TenantID: intruder, UserID: intruder, Role: "owner", Status: &active},
		&entity.APIToken{TenantID: intruder, Token: intruder})
	f.request(t, http.MethodPost, path, "", intruder, http.StatusOK, false)
	if binding() != "" {
		t.Fatal("foreign request created a job")
	}
	task := run()
	checkTask(task, 0)
	var revision, applied int64
	err = f.reader.QueryRow("SELECT revision,applied FROM knowledge_compile_jobs WHERE tenant_id=$1 AND dataset_id=$2", f.owner, f.kb).Scan(&revision, &applied)
	if err != nil || revision <= applied {
		t.Fatal("no durable work", revision, applied, err)
	}
	f.request(t, http.MethodPost, path, "", f.owner, http.StatusOK, false)
	f.request(t, http.MethodGet, path, "", intruder, http.StatusOK, false)
	f.request(t, http.MethodDelete, path+"&task_id="+task, "", intruder, http.StatusOK, false)
	for _, query := range []string{"&task_id=" + id(), "&wipe=invalid", "&type=graph", "&task_id=" + task + "&task_id=" + task} {
		f.request(t, http.MethodDelete, path+query, "", f.owner, http.StatusOK, false)
	}
	checkTask(task, 0)
	f.request(t, http.MethodDelete, path+"&wipe=false&task_id="+task, "", f.owner, http.StatusOK, true)
	checkTask(task, -1)
	f.request(t, http.MethodDelete, path+"&wipe=true&task_id="+task, "", f.owner, http.StatusOK, true)
	if err := f.reader.QueryRow("SELECT count(*) FROM t_ai_tasks WHERE id=$1", task).Scan(&tasks); err != nil || tasks != 0 || len(trace()) != 0 || binding() != "" {
		t.Fatal("deleted task still visible", tasks, err)
	}
}
