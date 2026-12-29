package handler

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"multirag/internal/dao"
)

func TestCompilationGroupsScratch(t *testing.T) {
	f, r := templateScratch(t)
	const base = "/compilation-template-groups"
	request := func(who, method, path, body string, status int) any {
		t.Helper()
		return compilationResult(t, r, who, method, base+path, body, status)
	}
	const create = `{"name":"Literal %_","description":"test","templates":[{"id":"tree","name":"one","kind":"tree","config":{"raptor":{"clustering_threshold":0,"clustering_ratio":1}}},{"name":"two","kind":"mind_map","config":{}}]}`
	request("", "GET", "", "", 401)
	for _, bad := range []string{"?page=0", "?page=2&page=2", "?page_size=101", "?page_size=NaN", "?page=9999999999999999999999", "?desc=yes", "?keywords=a&keywords=b", "?scope=invalid"} {
		request("tenant", "GET", bad, "", 422)
	}
	for _, bad := range []string{`{"templates":null}`, `{"scope":"dataset"}`, `{"name":"x","name":"x"}`, `{"name":"x","templates":[{"id":"foreign","name":"a","kind":"list","config":{}}]}`, `{"name":"x","templates":[{"name":"a","kind":"list","config":{"llm_id":"0123456789abcdef0123456789abcdef"}}]}`} {
		request("other", "POST", "", bad, 422)
	}
	results := make(chan int, 2)
	for range 2 {
		go func() { results <- compilationRequest(r, "tenant", "POST", base, create).Code }()
	}
	codes := []int{<-results, <-results}
	slices.Sort(codes)
	if !slices.Equal(codes, []int{200, 409}) {
		t.Fatal("duplicate names", codes)
	}
	group := request("tenant", "GET", "", "", 200).(map[string]any)["groups"].([]any)[0].(map[string]any)
	id := group["id"].(string)
	item := "/" + id
	first := group["templates"].([]any)[0].(map[string]any)
	if first["id"] == "tree" || group["scope"] != "file" || first["config"].(map[string]any)["llm_id"] != templateModelID {
		t.Fatal("created identity/default")
	}
	var stored string
	if err := f.Read.QueryRow("SELECT templates->0->>'id' FROM t_ai_compilation_template_groups WHERE tenant_id='tenant'").Scan(&stored); err != nil || stored != first["id"] {
		t.Fatal("uncommitted template", err)
	}
	for _, verb := range []string{"GET", "DELETE", "PUT"} {
		request("other", verb, item, `{}`, 404)
	}
	request("tenant", "PUT", item, create, 422)
	request("tenant", "PUT", item, `{"templates":[{"id":"missing","name":"x","kind":"tree","config":{}}]}`, 422)
	body := fmt.Sprintf(`{"templates":[{"id":"%s","name":"edited","kind":"tree","config":{"llm_id":"%s"}},{"name":"new","kind":"page_index","config":{}}]}`, stored, templateModelID)
	updated := request("tenant", "PUT", item, body, 200).(map[string]any)
	children := updated["templates"].([]any)
	if children[0].(map[string]any)["id"] != stored || children[1].(map[string]any)["id"] == group["templates"].([]any)[1].(map[string]any)["id"] {
		t.Fatal("template identities not preserved")
	}
	rows, err := dao.CompilationTemplates(t.Context(), f.DB, "tenant", id, "")
	if err != nil || len(rows) != 2 || rows[0]["name"] != "edited" {
		t.Fatal("compiler selector", err)
	}
	request("tenant", "POST", "", strings.Replace(create, "Literal %_", "Literal 45", 1), 200)
	filtered := request("tenant", "GET", "?scope=file&keywords=%25_", "", 200).(map[string]any)
	if filtered["total"] != float64(1) || filtered["groups"].([]any)[0].(map[string]any)["id"] != id {
		t.Fatal("wildcard escaped incorrectly")
	}
	exec := func(stmt string, args ...any) {
		t.Helper()
		if err := f.DB.Exec(stmt, args...).Error; err != nil {
			t.Fatal(err)
		}
	}
	exec("UPDATE t_ai_compilation_template_groups SET create_time=1")
	var pages []string
	for _, page := range []string{"1", "2"} {
		list := request("tenant", "GET", "?page_size=1&page="+page, "", 200).(map[string]any)
		if list["total"] != float64(2) {
			t.Fatal("wrong total")
		}
		pages = append(pages, list["groups"].([]any)[0].(map[string]any)["id"].(string))
	}
	if pages[0] == pages[1] || !slices.IsSorted(pages) {
		t.Fatal("unstable page order")
	}
	exec("INSERT INTO t_ai_knowledgebases VALUES ('kb','tenant','1',jsonb_build_object('compilation_template_group_id',?::text))", id)
	request("tenant", "DELETE", item, "", 409)
	exec("UPDATE t_ai_knowledgebases SET parser_config='{}'")
	exec("INSERT INTO t_ai_documents VALUES ('doc','kb','1',jsonb_build_object('compilation_template_group_id',jsonb_build_array(?::text)))", id)
	request("tenant", "DELETE", item, "", 409)
	request("tenant", "GET", item, "", 200)
	exec("UPDATE t_ai_documents SET parser_config='{}'")
	request("tenant", "DELETE", item, "", 200)
	request("tenant", "GET", item, "", 404)
	var count int
	if err := f.Read.QueryRow("SELECT COUNT(*) FROM t_ai_compilation_template_groups WHERE id=$1", id).Scan(&count); err != nil || count != 0 {
		t.Fatal("deleted group remains", err)
	}
}

func TestWikiModeScratch(t *testing.T) {
	f, r := templateScratch(t)
	const base = "/compilation-template-groups"
	group := compilationResult(t, r, "tenant", "POST", base, `{"name":"Science","templates":[{"id":"wiki","name":"Mars","kind":"wiki","config":{}}]}`, 200).(map[string]any)
	id := group["id"].(string)
	child := group["templates"].([]any)[0].(map[string]any)
	if child["config"].(map[string]any)["mode"] != "entity" {
		t.Fatal("missing default")
	}
	update := func(cfg string, status int) {
		t.Helper()
		body := fmt.Sprintf(`{"templates":[{"id":"%s","name":"Mars","kind":"wiki","config":{%s}}]}`, child["id"], cfg)
		compilationResult(t, r, "tenant", "PUT", base+"/"+id, body, status)
	}
	verify := func(want string) {
		t.Helper()
		row := compilationResult(t, r, "tenant", "GET", base+"/"+id, "", 200).(map[string]any)
		if row["templates"].([]any)[0].(map[string]any)["config"].(map[string]any)["mode"] != want {
			t.Fatal("incorrect mode")
		}
		var got string
		if err := f.Read.QueryRow("SELECT templates->0->'config'->>'mode' FROM t_ai_compilation_template_groups WHERE id=$1", id).Scan(&got); err != nil || got != want {
			t.Fatal("stored mode", got, err)
		}
	}
	for _, value := range []string{`"mode":null`, `"mode":"   "`, `"mode":"ENTITY"`} {
		update(value, 200)
		verify("entity")
	}
	update(`"mode":" TOPIC "`, 200)
	verify("topic")
	for _, value := range []string{`"mode":[]`, `"mode":true`, `"mode":0`, `"mode":"plan"`, `"plan":true`, `"mode":"entity","plan":null`} {
		update(value, 422)
		body := fmt.Sprintf(`{"name":"invalid","templates":[{"name":"Mars","kind":"wiki","config":{%s}}]}`, value)
		compilationResult(t, r, "tenant", "POST", base, body, 422)
		verify("topic")
	}
}
