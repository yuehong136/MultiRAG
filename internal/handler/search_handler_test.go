package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/service"
)

func TestSearchHandlerNamesAndMissingOwner(t *testing.T) {
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	previous := dao.DB
	dao.DB = db
	defer func() { dao.DB = previous }()
	if err := db.AutoMigrate(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	h := NewSearchHandler(service.NewSearchService(), nil)
	r := gin.New()
	r.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "owner"}) })
	r.POST("/searches", h.CreateSearch)
	r.PUT("/searches/:search_id", h.UpdateSearch)
	r.DELETE("/searches/:search_id", h.DeleteSearch)
	check := func(method, path, body string, status int, code common.ErrorCode, part string) {
		t.Helper()
		w := httptest.NewRecorder()
		r.ServeHTTP(w, httptest.NewRequest(method, path, strings.NewReader(body)))
		var resp struct {
			Code    common.ErrorCode
			Message string
			Data    any
		}
		if json.Unmarshal(w.Body.Bytes(), &resp) != nil || w.Code != status || resp.Code != code || strings.Contains(resp.Message, "t_ai_search") {
			t.Fatalf("%d %s", w.Code, w.Body.String())
		}
		if code == common.CodeAuthenticationError {
			if resp.Message != part || resp.Data != false {
				t.Fatalf("unexpected authorization response %s", w.Body.String())
			}
		} else if !strings.Contains(resp.Message, part) {
			t.Fatalf("%d %s", w.Code, w.Body.String())
		}
	}
	for _, body := range []string{"{}", `{"name":""}`, `{"name":"  "}`} {
		check(http.MethodPost, "/searches", body, 200, common.CodeDataError, "empty")
	}
	const update = `{"name":"new","search_config":{}}`
	check(http.MethodPut, "/searches/missing", update, 200, common.CodeAuthenticationError, "No authorization.")
	check(http.MethodDelete, "/searches/missing", "", 200, common.CodeAuthenticationError, "no authorization")
	if err := db.Migrator().DropTable(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	check(http.MethodPut, "/searches/missing", update, 500, common.CodeServerError, "Failed to update")
	check(http.MethodDelete, "/searches/missing", "", 500, common.CodeServerError, "Failed to delete")
}
