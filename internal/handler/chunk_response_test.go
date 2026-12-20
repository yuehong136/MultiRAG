package handler

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/service"
)

func TestAddChunkWrappedValidationError(t *testing.T) {
	recorder := &chunkRecorder{addChunkFn: func(*service.AddChunkRequest, string) (*service.AddChunkResponse, error) {
		return nil, fmt.Errorf("private service context: %w", addChunkTestError{code: common.CodeDataError, msg: "invalid content"})
	}}
	r := gin.New()
	r.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "actor"}) })
	r.POST("/:dataset_id/:document_id/chunks", NewChunkHandler(recorder, nil).AddChunk)
	w := httptest.NewRecorder()
	r.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/kb/doc/chunks", strings.NewReader(`{"content":"bad"}`)))
	var result struct {
		Code    common.ErrorCode
		Message string
	}
	if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if w.Code != http.StatusOK || result.Code != common.CodeDataError || result.Message != "invalid content" {
		t.Fatalf("got HTTP %d and %s", w.Code, w.Body)
	}
}
