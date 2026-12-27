package handler

import (
	"encoding/json"
	"errors"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
)

func TestSystemLogLevelHTTP(t *testing.T) {
	defer common.SetLogLevel(common.GetLogLevel())
	handler := &SystemHandler{}
	router := gin.New()
	router.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "owned-log-user"}) })
	router.GET("/level", handler.GetLogLevel)
	router.PUT("/level", handler.SetLogLevel)
	captured := common.Logger.With()
	for _, test := range []struct {
		body  string
		code  common.ErrorCode
		level string
	}{
		{`{"level":"debug"}`, 0, "debug"},
		{`{"level":"invalid"}`, common.CodeDataError, "debug"},
		{`{}`, common.CodeDataError, "debug"},
		{`{"level":"error","pkg_name":"peewee"}`, 0, "error"},
		{`{"level":" Warning "}`, 0, "warn"},
		{`{"level":"debug","level":"error"}`, common.CodeDataError, "warn"},
	} {
		response := httptest.NewRecorder()
		router.ServeHTTP(response, httptest.NewRequest(http.MethodPut, "/level", strings.NewReader(test.body)))
		var update struct {
			Code *common.ErrorCode
			Data map[string]any
		}
		if err := json.Unmarshal(response.Body.Bytes(), &update); err != nil || update.Code == nil || *update.Code != test.code || response.Code != http.StatusOK || common.GetLogLevel() != test.level {
			t.Fatalf("%s: %d %s", test.body, response.Code, response.Body.String())
		}
		if test.code == 0 && (len(update.Data) != 1 || update.Data["level"] == nil) {
			t.Fatal("setter must return only the global level")
		}
		response = httptest.NewRecorder()
		router.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "/level", nil))
		var result struct {
			Code int
			Data struct{ Level string }
		}
		if err := json.Unmarshal(response.Body.Bytes(), &result); err != nil {
			t.Fatal(err)
		}
		if result.Code != 0 || result.Data.Level != test.level {
			t.Fatalf("readback: %+v", result)
		}
		if captured.Core().Enabled(-1) != (test.level == "debug") {
			t.Fatal("captured logger did not update")
		}
	}
}

func TestLoginLookupErrorRedaction(t *testing.T) {
	core, logs := observer.New(zap.DebugLevel)
	prev := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = prev })
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequest(http.MethodPost, "/login", nil)
	op := startAuthOperation("login")
	op.respondFailure(c, common.CodeServerError, errors.New("private-query-argument"))
	op.finish(c)
	var result struct{ Code common.ErrorCode }
	if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || result.Code != common.CodeServerError || strings.Contains(w.Body.String(), "private-query-argument") {
		t.Fatal("database failure was not masked")
	}
	encoded, err := json.Marshal(logs.All())
	if err != nil || logs.Len() != 1 || strings.Contains(string(encoded), "private-query-argument") {
		t.Fatal("login audit contains sensitive data or is missing")
	}
}
