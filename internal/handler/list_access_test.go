package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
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
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Chat{}, &entity.Search{}, &entity.Memory{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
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
	provider, instance := f.Prefix+"provider", f.Prefix+"instance"
	chatID, embID := strings.Repeat("a", 32), strings.Repeat("b", 32)
	add(&entity.TenantModelProvider{ID: provider, TenantID: actor, ProviderName: "Example"})
	add(&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "private"})
	add(&entity.TenantModel{ID: chatID, ProviderID: provider, InstanceID: instance, ModelName: "research@q4", ModelType: int(entity.ModelTypeChat)})
	add(&entity.TenantModel{ID: embID, ProviderID: provider, InstanceID: instance, ModelName: "embed", ModelType: int(entity.ModelTypeEmbedding)})
	avatar := "/images/team"
	for _, name := range []string{"personal", "team", "invite", "revoked", "other", "disabled"} {
		owner := f.Prefix + name
		nickname := "  "
		var icon *string
		if owner == team {
			nickname = "  Team member  "
			icon = &avatar
		}
		add(&entity.User{ID: owner, Email: owner + "@example.test", Nickname: nickname, Avatar: icon, Status: &active})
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
			add(&entity.Memory{ID: owner + perm, TenantID: owner, Name: name, Permissions: perm, TenantLLMID: &chatID, TenantEmbdID: &embID, LLMID: " saved chat ", EmbdID: "saved embedding"})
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
		type listing struct {
			ID, Nickname string
			Avatar       *string `json:"tenant_avatar"`
		}
		var resp struct {
			Code int
			Data struct {
				service.ListMemoryResponse
				service.ListChatsResponse
				Searches []listing `json:"search_apps"`
			}
		}
		if out.Code != http.StatusOK || json.Unmarshal(out.Body.Bytes(), &resp) != nil || resp.Code != 0 || resp.Data.Total+resp.Data.TotalCount != want {
			t.Fatalf("%s: status %d %s", endpoint, out.Code, out.Body.String())
		}
		found := map[string]bool{}
		checkOwner := func(id, name string, icon *string) {
			t.Helper()
			if id == team {
				if name != "Team member" || icon == nil || *icon != avatar {
					t.Fatalf("missing team owner in %s", out.Body.String())
				}
			} else if name != id || icon != nil {
				t.Fatalf("invalid owner fallback in %s", out.Body.String())
			}
		}
		spaces := map[string]string{}
		for _, memory := range resp.Data.MemoryList {
			found[memory["id"].(string)] = true
			owner := memory["tenant_id"].(string)
			llm, emb := "saved chat", "saved embedding"
			if owner == actor {
				llm, emb = "research@q4@private@Example", "embed@private@Example"
			}
			space, _ := memory["embedding_space"].(string)
			if len(space) != 64 || memory["llm_id"] != llm || memory["embd_id"] != emb || memory["tenant_llm_id"] != nil || memory["tenant_embd_id"] != nil {
				t.Fatalf("invalid model projection: %v", memory)
			}
			if prev := spaces[owner]; prev != "" && prev != space {
				t.Fatalf("unstable binding: %v", memory)
			}
			spaces[owner] = space
		}
		if len(spaces) == 2 && spaces[actor] == spaces[team] {
			t.Fatal("different tenant bindings share an embedding space")
		}
		for _, chat := range resp.Data.Chats {
			checkOwner(chat.ID, chat.Nickname, chat.TenantAvatar)
			found[chat.ID] = true
		}
		for _, search := range resp.Data.Searches {
			found[search.ID] = true
			checkOwner(search.ID, search.Nickname, search.Avatar)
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
	check("/chats?owner_ids=", 0)
	check("/chats?owner_id="+team, 1, team)
	check("/chats?owner_ids="+team+","+actor+"&owner_ids="+team, 2, actor, team)
	check("/chats?owner_ids="+team+","+f.Prefix+"other", 1, team)
	check("/chats?owner_ids="+f.Prefix+"disabled", 0)
	check("/chats?owner_ids="+f.Prefix+"invite", 0)
	check("/chats?owner_ids="+actor+"&keywords=Team", 0)
	check("/chats?owner_ids="+team+"&page_size=1&page=2", 1)
	var original entity.Memory
	if err := f.DB.First(&original, "id=?", actor+"me").Error; err != nil || original.LLMID != " saved chat " || original.EmbdID != "saved embedding" {
		t.Fatalf("changed stored reference: %v %v", original, err)
	}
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
