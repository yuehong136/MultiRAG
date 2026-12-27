package router

import (
	"context"
	"errors"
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
	config := func(actor, kind string, readable bool) {
		t.Helper()
		data := call("GET", "memories/"+ids[kind]+"/config", actor, "", readable)
		if !readable {
			if data != nil {
				t.Fatal("denied config leaked a payload")
			}
			return
		}
		row := data.(map[string]any)
		var name, nickname string
		err := f.Read.QueryRow("SELECT m.name,u.nickname FROM t_ai_memories m JOIN t_ai_users u ON u.id=m.tenant_id WHERE m.id=$1", ids[kind]).Scan(&name, &nickname)
		if err != nil || row["id"] != ids[kind] || row["tenant_id"] != f.owner || row["name"] != name || row["owner_name"] != nickname {
			t.Fatalf("memory config mismatch for %s: %v", kind, err)
		}
	}
	ids["missing"] = utility.GenerateUUID()
	config(f.jwt, "owned", true)
	config(f.key, "team", true)
	config(f.jwt, "missing", false)
	config(f.jwt, "managed", false)
	config(f.foreign, "team", false)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if row, err := service.NewMemoryService().GetMemoryConfig(ctx, f.owner, ids["owned"]); row != nil || !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled read: %v", err)
	}
	active := "1"
	if err := f.DB.Create(&entity.UserTenant{Status: &active, ID: utility.GenerateUUID(), UserID: f.Prefix + "other", TenantID: f.owner, Role: "normal"}).Error; err != nil {
		t.Fatal(err)
	}
	list(f.foreign, "?tenant_id="+f.owner, 1, 1)
	config(f.foreign, "team", true)
	config(f.foreign, "owned", false)
	for _, state := range []struct{ status, role string }{{"1", "invite"}, {"0", "normal"}, {"1", "normal"}} {
		if err := f.DB.Exec("UPDATE t_ai_user_tenants SET status=?, role=? WHERE user_id=? AND tenant_id=?", state.status, state.role, f.Prefix+"other", f.owner).Error; err != nil {
			t.Fatal(err)
		}
		config(f.foreign, "team", state.status == "1" && state.role == "normal")
	}
	for _, status := range []string{"0", "1"} {
		if err := f.DB.Exec("UPDATE t_ai_tenants SET status=? WHERE id=?", status, f.owner).Error; err != nil {
			t.Fatal(err)
		}
		config(f.foreign, "team", status == "1")
	}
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
