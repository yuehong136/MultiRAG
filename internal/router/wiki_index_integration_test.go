//go:build integration

package router

import (
	"database/sql"
	"encoding/json"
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

func TestWikiTopicArticlesHTTPAndSQL(t *testing.T) {
	f := newDatasetHTTPTest(t)
	if err := f.db.AutoMigrate(&entity.KnowledgeCompileJob{}); err != nil {
		t.Fatal(err)
	}
	id := func() string { return strings.ReplaceAll(uuid.NewString(), "-", "") }
	active, done := "1", string(entity.TaskStatusDone)
	mars, pluto, intruder := id(), id(), id()
	doc := func(key string) *entity.Document {
		return &entity.Document{ID: key, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Status: &active, Run: &done, ParserConfig: entity.JSONMap{}}
	}
	f.add(t, doc(mars), doc(pluto), &entity.User{ID: intruder, Email: intruder + "@example.invalid", AccessToken: &intruder, Status: &active},
		&entity.Tenant{ID: intruder, Status: &active}, &entity.UserTenant{ID: id(), TenantID: intruder, UserID: intruder, Role: "owner", Status: &active}, &entity.APIToken{TenantID: intruder, Token: intruder})
	page := func(kind, slug, title, folder string, sources, links []string) map[string]any {
		return map[string]any{
			"tenant_id": f.owner, "kb_id": f.kb, "doc_id": f.kb, "id": id() + id(), "scope_kwd": "dataset", "available_int": 1, "compile_kwd": "wiki_page", "kc_kind": "page",
			"kc_page_type": kind, "kc_slug": slug, "kc_title": title, "kc_topic": folder, "kc_outlinks": links, "source_doc_ids": sources, "source_chunk_ids": []string{"chunk-" + slug},
			"content_with_weight": title + " article.",
		}
	}
	published, err := json.Marshal([]map[string]any{
		page("topic", "worlds", "Worlds", "Solar", []string{mars, pluto}, []string{"concept/mars"}),
		page("concept", "mars", "Mars", "Orbit", []string{mars}, []string{"topic/worlds"}),
		page("topic", "hidden", "Hidden", "Hidden", []string{id()}, nil),
	})
	if err != nil {
		t.Fatal(err)
	}
	f.add(t, &entity.KnowledgeCompileJob{TenantID: f.owner, DatasetID: f.kb, Revision: 1, Applied: 1, Published: string(published), Pending: "[]"})
	base := f.kb + "/artifacts"
	get := func(suffix string) map[string]any {
		t.Helper()
		return f.request(t, http.MethodGet, base+suffix, "", f.owner, http.StatusOK, true)["data"].(map[string]any)
	}
	check := func(page string, total int, title string) {
		t.Helper()
		reply := get("/topics?page_size=1&page=" + page)
		if reply["total"] != float64(total) {
			t.Fatal("wrong count", reply)
		}
		items := reply["items"].([]any)
		if title == "" {
			if len(items) > 0 {
				t.Fatal("expected empty page", reply)
			}
			return
		}
		if len(items) != 1 || items[0].(map[string]any)["page_count"] != float64(1) || items[0].(map[string]any)["title"] != title {
			t.Fatal("wrong page", reply)
		}
	}
	f.request(t, http.MethodGet, base+"/topics", "", intruder, http.StatusNotFound, false)
	check("1", 2, "Orbit")
	check("2", 2, "Worlds")
	check("3", 2, "")
	graph := get("/graph")
	if len(graph["entities"].([]any)) != 2 || len(graph["relations"].([]any)) != 2 {
		t.Fatal(graph)
	}
	if detail := get("/topic/worlds"); detail["content_md_rendered"] != "Worlds article." || len(detail["source_doc_ids"].([]any)) != 2 {
		t.Fatal(detail)
	}
	if err := f.db.Model(&entity.Document{}).Where("id=?", pluto).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	check("1", 1, "Orbit")
	check("2", 1, "")
	f.request(t, http.MethodGet, base+"/topic/worlds", "", f.owner, http.StatusNotFound, false)
	if graph = get("/graph"); len(graph["relations"].([]any)) != 0 || len(graph["entities"].([]any)) != 0 {
		t.Fatal("retired links survived", graph)
	}
}
