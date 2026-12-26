package handler_test

import (
	docsvc "multirag/internal/service/document"

	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"

	"multirag/internal/testsupport/scratch"
)

func TestLegacyDocumentAccessScratch(t *testing.T) {
	f := scratch.New(t)
	old := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = old })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	create := func(row any) {
		t.Helper()
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	active := "1"
	create(&entity.Tenant{ID: "owner", Status: &active})
	for _, actor := range []string{"owner", "joined", "other", "disabled"} {
		create(&entity.User{ID: actor, Email: actor + "@example.invalid", Nickname: actor, Status: &active, IsActive: true})
		if actor == "other" {
			continue
		}
		role := "normal"
		if actor == "owner" {
			role = "owner"
		}
		create(&entity.UserTenant{ID: actor, TenantID: "owner", UserID: actor, Role: role, Status: &active})
	}
	if err := f.DB.Model(&entity.User{}).Where("id=?", "disabled").Update("is_active", false).Error; err != nil {
		t.Fatal(err)
	}
	original := "original"
	for _, id := range []string{"team", "me"} {
		create(&entity.Knowledgebase{ID: id, Name: id, CreatedBy: "owner", TenantID: "owner", Permission: id, Status: &active, ParserConfig: entity.JSONMap{}})
		create(&entity.Document{ID: id, KbID: id, CreatedBy: "owner", Name: &original, Status: &active, ChunkNum: 5, ParserConfig: entity.JSONMap{}})
	}
	h := handler.NewDocumentHandler(docsvc.NewDocumentService(nil))
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if actor := c.GetHeader("X-Actor"); actor != "" {
			c.Set("user", &entity.User{ID: actor})
		}
	})
	app.GET("/documents", h.ListDocuments)
	app.GET("/documents/:id", h.GetDocumentByID)
	app.PUT("/documents/:id", h.UpdateDocument)
	app.POST("/set_meta", h.SetMeta)
	call := func(actor, method, path, body string) (int, map[string]any) {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Actor", actor)
		rec := httptest.NewRecorder()
		app.ServeHTTP(rec, req)
		var payload map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
			t.Fatal(err)
		}
		return rec.Code, payload
	}
	checkRow := func(want string, chunks int) {
		t.Helper()
		var got string
		var count int
		if err := f.Read.QueryRow("SELECT name,chunk_num FROM usr_ai.t_ai_documents WHERE id='team'").Scan(&got, &count); err != nil || got != want || count != chunks {
			t.Fatal(err, got, count)
		}
	}
	body := `{"name":"updated","chunk_num":0,"created_by":"owner"}`
	for actor, total := range map[string]int{"owner": 2, "joined": 1, "other": 0, "disabled": 0} {
		_, payload := call(actor, "GET", "/documents", "")
		if data, ok := payload["data"].(map[string]any); !ok || data["total"] != float64(total) || len(data["items"].([]any)) != total {
			t.Fatal(actor, payload)
		}
		for _, id := range []string{"me", "team"} {
			status, _ := call(actor, "GET", "/documents/"+id, "")
			if (status == 200) != (actor == "owner" || actor == "joined" && id == "team") {
				t.Fatal(actor, status, id)
			}
		}
	}
	for _, actor := range []string{"", "joined", "other", "disabled"} {
		_, payload := call(actor, "PUT", "/documents/team", body)
		code := common.CodeForbidden
		if actor == "" {
			code = common.CodeUnauthorized
		}
		if payload["code"] != float64(code) {
			t.Fatal(actor, payload)
		}
		checkRow("original", 5)
	}
	_, payload := call("other", "POST", "/set_meta", `{"doc_id":"team","meta":"{}"}`)
	if payload["code"] != float64(common.CodeForbidden) {
		t.Fatal(payload)
	}
	_, payload = call("owner", "PUT", "/documents/team", body)
	if payload["message"] != "updated successfully" {
		t.Fatal(payload)
	}
	checkRow("updated", 0)
}
