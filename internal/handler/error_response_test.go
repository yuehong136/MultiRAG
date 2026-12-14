package handler

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"multirag/internal/common"
)

func TestJSONInternalErrorRedactsResponseAndLog(t *testing.T) {
	core, logs := observer.New(zap.WarnLevel)
	previous := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = previous })
	raw := "controlled backend failure host=private-db password=private-marker"
	w := httptest.NewRecorder()
	_, router := gin.CreateTestContext(w)
	router.GET("/api/v1/files/:id", func(c *gin.Context) { jsonInternalError(c, errors.New(raw)) })
	router.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/api/v1/files/private-id?token=query-private", nil))
	var body struct {
		Code    common.ErrorCode
		Message string
		Data    any
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if w.Code != http.StatusOK || body.Code != common.CodeServerError || body.Message != common.CodeServerError.Message() || body.Data != nil || strings.Contains(w.Body.String(), "private") {
		t.Fatalf("unexpected internal error response: %d %s", w.Code, w.Body)
	}
	entries := logs.All()
	if len(entries) != 1 {
		t.Fatal("internal error was not logged exactly once")
	}
	// The log names the error's type and the route template, never the error text, path values or query.
	fields := entries[0].ContextMap()
	if len(fields) != 3 || fields["error_type"] != "*errors.errorString" || fields["method"] != http.MethodGet || fields["path"] != "/api/v1/files/:id" || strings.Contains(fmt.Sprint(fields), "private") {
		t.Fatalf("unexpected internal error log fields: %v", fields)
	}
}
