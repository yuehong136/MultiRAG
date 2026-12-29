package handler

import (
	"encoding/json"
	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/testsupport/scratch"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/entity"
	"multirag/internal/service"
)

func TestBulkDeleteChatsHandlerRejectsAmbiguousSelections(t *testing.T) {
	h := NewChatHandler(service.NewChatService(), nil)
	for _, body := range []string{`{"dialog_ids":["a"]}`, `{"delete_all":1}`, `{"delete_all":"true"}`, `{"delete_all":true,"ids":[]}`, `{"delete_all":true,"ids":null}`, `{"chat_id":"a","ids":[]}`, `{"delete_all":false,"delete_all":true}`, `{"delete_all":true}{}`, `{"DELETE_ALL":true}`} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest(http.MethodDelete, "/api/v1/chats", strings.NewReader(body))
		c.Set("user", &entity.User{ID: "owner"})
		h.BulkDeleteChats(c)
		var response struct{ Code int }
		if err := json.Unmarshal(w.Body.Bytes(), &response); err != nil || w.Code != 400 || response.Code != 400 {
			t.Fatalf("body %q: %d %s", body, w.Code, w.Body.String())
		}
	}
}

func setupChatHandlerTestDB(t *testing.T) *gorm.DB {
	t.Helper()

	db := scratch.New(t).DB
	if err := db.AutoMigrate(&entity.Chat{}, &entity.Tenant{}, &entity.UserTenant{}); err != nil {
		t.Fatalf("failed to migrate test schema: %v", err)
	}

	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })

	status := string(entity.StatusValid)
	if err := db.Create(&entity.Tenant{
		ID:        "user-1",
		LLMID:     "model-a",
		EmbdID:    "embd-a",
		ASRID:     "asr-a",
		Img2TxtID: "img2txt-a",
		RerankID:  "rerank-a",
		ParserIDs: "naive",
		Status:    &status,
	}).Error; err != nil {
		t.Fatalf("failed to create tenant: %v", err)
	}

	return db
}

func createChatHandlerTestChat(t *testing.T, db *gorm.DB, id, tenantID string) {
	t.Helper()

	name := "chat-" + id
	status := string(entity.StatusValid)
	chat := &entity.Chat{
		ID:           id,
		TenantID:     tenantID,
		Name:         &name,
		LLMID:        "model-a",
		LLMSetting:   entity.JSONMap{},
		PromptType:   "simple",
		PromptConfig: entity.JSONMap{"system": "sys"},
		KBIDs:        entity.JSONSlice{},
		Status:       &status,
	}
	if err := db.Create(chat).Error; err != nil {
		t.Fatalf("failed to create chat: %v", err)
	}
}

func TestPatchChatHandlerSuccess(t *testing.T) {
	db := setupChatHandlerTestDB(t)
	createChatHandlerTestChat(t, db, "chat-1", "user-1")

	h := NewChatHandler(service.NewChatService(), service.NewUserService())
	c, w := setupRESTChatContextWithUser("PATCH", "/api/v1/chats/chat-1", `{"name":" updated chat ","tenant_llm_id":"other","tenant_rerank_id":"other"}`)
	c.Params = []gin.Param{{Key: "chat_id", Value: "chat-1"}}

	h.PatchChat(c)
	var row entity.Chat
	if err := db.First(&row, "id = ?", "chat-1").Error; err != nil {
		t.Fatal(err)
	}
	if row.LLMID != "model-a" || row.TenantLLMID != nil || row.TenantRerankID != nil {
		t.Fatal("client set internal model binding")
	}

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}

	var resp map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}
	if resp["code"] != float64(common.CodeSuccess) {
		t.Fatalf("expected success code, got %v", resp["code"])
	}
	data, ok := resp["data"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected object data, got %+v", resp["data"])
	}
	if data["name"] != "updated chat" {
		t.Fatalf("expected trimmed name in response, got %+v", data["name"])
	}
	if _, ok := data["kb_ids"]; ok {
		t.Fatalf("response must not expose kb_ids: %+v", data)
	}
	if _, ok := data["dataset_ids"]; !ok {
		t.Fatalf("response should expose dataset_ids: %+v", data)
	}
}

func TestUpdateChatHandlerRejectsNonOwner(t *testing.T) {
	db := setupChatHandlerTestDB(t)
	createChatHandlerTestChat(t, db, "chat-1", "tenant-2")

	h := NewChatHandler(service.NewChatService(), service.NewUserService())
	c, w := setupRESTChatContextWithUser("PUT", "/api/v1/chats/chat-1", `{"name":"updated"}`)
	c.Params = []gin.Param{{Key: "chat_id", Value: "chat-1"}}

	h.UpdateChat(c)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}

	var resp map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}
	if resp["code"] != float64(common.CodeAuthenticationError) {
		t.Fatalf("expected auth error code, got %v", resp["code"])
	}
	if resp["data"] != false {
		t.Fatalf("expected data=false, got %v", resp["data"])
	}
	if resp["message"] != "no authorization" {
		t.Fatalf("unexpected message: %v", resp["message"])
	}
}

func setupRESTChatContextWithUser(method, path, body string) (*gin.Context, *httptest.ResponseRecorder) {
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequest(method, path, strings.NewReader(body))
	c.Set("user", &entity.User{ID: "user-1"})
	return c, w
}

func TestChatRESTDeniesNonOwners(t *testing.T) {
	db := setupChatHandlerTestDB(t)
	createChatHandlerTestChat(t, db, "chat-1", "tenant-2")
	h := NewChatHandler(service.NewChatService(), service.NewUserService())
	for method, call := range map[string]func(*gin.Context){"GET": h.GetChat, "DELETE": h.DeleteChat, "PATCH": h.PatchChat, "PUT": h.UpdateChat} {
		c, w := setupRESTChatContextWithUser(method, "/api/v1/chats/chat-1", `{"name":"stolen"}`)
		c.Params = gin.Params{{Key: "chat_id", Value: "chat-1"}}
		call(c)
		var body map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusOK || body["code"] != float64(common.CodeAuthenticationError) || body["data"] != false || body["message"] != "no authorization" {
			t.Fatalf("method=%s status=%d result=%v err=%v", method, w.Code, body, err)
		}
	}
}
