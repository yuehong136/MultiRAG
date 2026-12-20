package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/service"
	"multirag/internal/testsupport/scratch"
)

// Exercise the HTTP consumers against the same membership snapshot.
func TestTeamListVisibility(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Chat{}, &entity.Search{}, &entity.Memory{}); err != nil {
		t.Fatal(err)
	}
	active, inactive := "1", "0"
	actor := f.Prefix + "personal"
	team := f.Prefix + "team"
	add := func(row any) {
		t.Helper()
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"personal", "team", "invite", "revoked", "other", "disabled"} {
		owner := f.Prefix + name
		add(&entity.User{ID: owner, Email: owner + "@example.test", Nickname: owner, Status: &active})
		status := &active
		if name == "disabled" {
			status = &inactive
		}
		add(&entity.Tenant{ID: owner, Status: status})
		if name != "other" {
			status = &active
			role := "normal"
			switch name {
			case "personal":
				role = "owner"
			case "invite":
				role = "invite"
			case "revoked":
				status = &inactive
			}
			add(&entity.UserTenant{ID: owner, TenantID: owner, UserID: actor, Role: role, Status: status})
		}
		for _, perm := range []string{"me", "team"} {
			add(&entity.Memory{ID: owner + perm, TenantID: owner, Name: name, Permissions: perm})
		}
		add(&entity.Search{ID: owner, TenantID: owner, Name: name, Status: &active, CreatedBy: owner, SearchConfig: entity.JSONMap{}})
		add(&entity.Chat{ID: owner, TenantID: owner, Name: &name, Status: &active, LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{}, KBIDs: entity.JSONSlice{}})
	}
	router := gin.New()
	router.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: actor}) })
	router.GET("/memories", NewMemoryHandler(service.NewMemoryService()).ListMemories)
	router.GET("/searches", NewSearchHandler(service.NewSearchService(), nil).ListSearches)
	router.GET("/chats", NewChatHandler(service.NewChatService(), nil).ListChats)
	check := func(endpoint string, want int64, ids ...string) {
		t.Helper()
		out := httptest.NewRecorder()
		router.ServeHTTP(out, httptest.NewRequest(http.MethodGet, endpoint, nil))
		var resp struct {
			Code int
			Data struct {
				service.ListMemoryResponse
				service.ListChatsResponse
				Searches []struct{ ID string } `json:"search_apps"`
			}
		}
		if out.Code != http.StatusOK || json.Unmarshal(out.Body.Bytes(), &resp) != nil || resp.Code != 0 || resp.Data.Total+resp.Data.TotalCount != want {
			t.Fatalf("%s: status %d %s", endpoint, out.Code, out.Body.String())
		}
		found := map[string]bool{}
		for _, memory := range resp.Data.MemoryList {
			found[memory["id"].(string)] = true
		}
		for _, chat := range resp.Data.Chats {
			found[chat.ID] = true
		}
		for _, search := range resp.Data.Searches {
			found[search.ID] = true
		}
		if len(resp.Data.Searches)+len(resp.Data.MemoryList)+len(resp.Data.Chats) != len(ids) {
			t.Fatalf("%s: %v", endpoint, found)
		}
		for _, id := range ids {
			if !found[id] {
				t.Fatalf("%s: missing %s in %v", endpoint, id, found)
			}
		}
	}
	check("/memories", 3, actor+"me", actor+"team", team+"team")
	check("/memories?tenant_id="+team+","+f.Prefix+"other", 1, team+"team")
	check("/memories?tenant_id="+team+"&owner_ids="+actor, 0)
	check("/memories?owner_ids=", 0)
	check("/memories?owner_ids="+team+"&owner_ids="+f.Prefix+"other", 1, team+"team")
	check("/searches", 2, actor, team)
	check("/searches?orderby=name&desc=false&page=2&page_size=1", 2, team)
	check("/searches?owner_ids=", 0)
	check("/searches?owner_ids="+team+","+actor+"&owner_ids="+team, 2, actor, team)
	check("/searches?owner_id="+team, 1, team)
	check("/searches?owner_ids="+f.Prefix+"other", 0)
	check("/searches?owner_ids="+team+","+f.Prefix+"other", 1, team)
	check("/searches?owner_ids="+f.Prefix+"disabled", 0)
	check("/searches?owner_ids="+f.Prefix+"invite", 0)
	check("/chats", 2, actor, team)
	check("/chats?orderby=name&desc=false&page_size=1&page=2", 2, team)
	check("/chats?keywords=TeAm", 1, team)
	if err := f.DB.Model(&entity.UserTenant{}).Where("tenant_id=?", team).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	check("/memories?tenant_id="+team, 0)
	check("/chats", 1, actor)
	check("/searches?owner_id="+team, 0)
	if err := f.DB.Model(&entity.UserTenant{}).Where("tenant_id=?", actor).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	check("/chats", 0)
	check("/searches", 0)
}
