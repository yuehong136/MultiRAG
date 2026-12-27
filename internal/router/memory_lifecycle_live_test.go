package router

import (
	"fmt"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/utility"
)

func TestMemoryLifecycleScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Memory{}); err != nil {
		t.Fatal(err)
	}
	f.router.memoryHandler = handler.NewMemoryHandler(service.NewMemoryService())
	call := f.serve(t)
	ids := map[string]string{}
	for _, name := range []string{"owned", "team", "managed", "fenced"} {
		id := utility.GenerateUUID()
		ids[name] = id
		permission := "me"
		if name == "team" {
			permission = "team"
		}
		if err := f.DB.Create(&entity.Memory{ID: id, TenantID: f.owner, Name: name, Permissions: permission}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for table, kind := range map[string]string{"t_ai_memory_managed_states": "managed", "t_ai_memory_writer_fences": "fenced"} {
		if err := f.DB.Exec("CREATE TABLE " + table + " (memory_id VARCHAR(32) PRIMARY KEY)").Error; err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Exec("INSERT INTO "+table+" (memory_id) VALUES (?)", ids[kind]).Error; err != nil {
			t.Fatal(err)
		}
	}
	checkRows := func(expected int) {
		t.Helper()
		var actual int
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_memories WHERE tenant_id=$1", f.owner).Scan(&actual); err != nil || actual != expected {
			t.Fatalf("readback count %d, want %d, err %v", actual, expected, err)
		}
	}
	list := func(actor, query string, total, items int) {
		t.Helper()
		data := call("GET", "memories"+query, actor, "", true).(map[string]any)
		if data["total_count"] != float64(total) || len(data["memory_list"].([]any)) != items {
			t.Fatalf("unexpected memory page %v", data)
		}
	}
	// The newest edit can belong to the oldest memory. Count and order
	// must be applied to the entire visible set before slicing pages.
	for kind, times := range map[string][2]any{
		"owned":   {int64(1700000000000), int64(1700000000000)},
		"team":    {int64(1700000000000), int64(1700000000100)},
		"fenced":  {nil, int64(1700000000200)},
		"managed": {int64(1700000000300), int64(1700000000300)},
	} {
		if err := f.DB.Exec("UPDATE t_ai_memories SET create_time=?, update_time=? WHERE id=?", times[0], times[1], ids[kind]).Error; err != nil {
			t.Fatal(err)
		}
	}
	order := func(want ...string) {
		t.Helper()
		for page, id := range want {
			query := fmt.Sprintf("memories?page_size=1&page=%d", page+1)
			data := call("GET", query, f.jwt, "", true).(map[string]any)
			rows := data["memory_list"].([]any)
			if data["total_count"] != float64(len(want)) || len(rows) != 1 || rows[0].(map[string]any)["id"] != id {
				t.Fatalf("page %d: want %s, got %v", page+1, id, data)
			}
		}
	}
	order(max(ids["owned"], ids["team"]), min(ids["owned"], ids["team"]), ids["fenced"])
	if err := f.DB.Exec("UPDATE t_ai_memories SET create_time=?, update_time=? WHERE id=?", 1699999999000, 1700000000400, ids["team"]).Error; err != nil {
		t.Fatal(err)
	}
	order(ids["owned"], ids["team"], ids["fenced"])
	list(f.jwt, "?page_size=2", 3, 2)
	list(f.key, "?keywords=owned", 1, 1)
	list(f.foreign, "", 0, 0)
	list(f.foreign, "?tenant_id="+f.owner, 0, 0)
	active := "1"
	if err := f.DB.Create(&entity.UserTenant{Status: &active, ID: utility.GenerateUUID(), UserID: f.Prefix + "other", TenantID: f.owner, Role: "normal"}).Error; err != nil {
		t.Fatal(err)
	}
	list(f.foreign, "?tenant_id="+f.owner, 1, 1)
	for _, actor := range []string{"", f.foreign} {
		call("DELETE", "memories/"+ids["owned"], actor, "", false)
		call("DELETE", "memories/"+ids["team"], actor, "", false)
	}
	for _, kind := range []string{"managed", "fenced"} {
		call("DELETE", "memories/"+ids[kind], f.jwt, "", false)
	}
	checkRows(4)
	if data := call("DELETE", "memories/"+ids["owned"], f.key, "", true); data != true {
		t.Fatalf("unconfirmed deletion %v", data)
	}
	call("DELETE", "memories/"+ids["owned"], f.jwt, "", false)
	checkRows(3)
	list(f.jwt, "?keywords=owned", 0, 0)
}
