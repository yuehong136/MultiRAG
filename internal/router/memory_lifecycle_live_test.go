package router

import (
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
